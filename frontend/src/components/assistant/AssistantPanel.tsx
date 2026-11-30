import { Send, X } from "lucide-react";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { askAssistant } from "../../lib/api";
import { answerParts, DEMO_QUESTIONS, numbersUsed, type AssistantReply } from "../../lib/assistant";

type Exchange = { id: number; question: string } & (
  | { status: "asking" }
  | { status: "answered"; reply: AssistantReply }
  | { status: "failed"; message: string }
);

interface Props {
  open: boolean; // closed, it is only hidden, so the conversation is still there when it reopens
  onClose: () => void;
  onKm: (km: number) => void; // show that km on the map and the timeline
}

/** Ask the plan explainer (AI-05): a chat window in the page's bottom-right corner; a sheet above the
 * tab bar on phones. */
export function AssistantPanel({ open, onClose, onKm }: Props) {
  const [exchanges, setExchanges] = useState<Exchange[]>([]);
  const [draft, setDraft] = useState("");
  const log = useRef<HTMLDivElement>(null);
  const pending = useRef(new Set<AbortController>());
  const nextId = useRef(0);
  const titleId = useId();

  useEffect(() => () => pending.current.forEach((a) => a.abort()), []);
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [exchanges]);

  const asking = exchanges.some((e) => e.status === "asking");

  function ask(question: string) {
    const id = nextId.current++;
    const abort = new AbortController();
    pending.current.add(abort);
    setExchanges((all) => [...all, { id, question, status: "asking" }]);
    const settle = (update: Partial<Exchange>) =>
      setExchanges((all) => all.map((e) => (e.id === id ? ({ ...e, ...update } as Exchange) : e)));
    askAssistant(question, abort.signal)
      .then((reply) => settle({ status: "answered", reply }))
      .catch((error: Error) => abort.signal.aborted || settle({ status: "failed", message: error.message }))
      .finally(() => pending.current.delete(abort));
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    const question = draft.trim();
    if (!question || asking) return;
    setDraft("");
    ask(question);
  }

  return (
    <aside
      hidden={!open}
      aria-labelledby={titleId}
      className={`fixed inset-x-2 top-20 bottom-[calc(4rem+env(safe-area-inset-bottom))] z-40 ${open ? "flex" : "hidden"} flex-col overflow-hidden rounded-card border border-line bg-surface shadow-2xl md:inset-x-auto md:top-auto md:right-4 md:bottom-4 md:h-[min(560px,calc(100dvh-7rem))] md:w-[380px]`}
    >
      <div className="flex min-h-12 items-center border-b border-line pr-1 pl-4">
        <h2 id={titleId} className="font-display text-base font-semibold">
          Ask about the plan
        </h2>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close the assistant"
          className="ml-auto inline-flex size-11 items-center justify-center rounded-control text-ink-muted hover:bg-surface-muted hover:text-ink"
        >
          <X className="size-4" aria-hidden />
        </button>
      </div>

      <div ref={log} role="log" aria-live="polite" className="flex-1 space-y-4 overflow-y-auto p-4 text-sm">
        {exchanges.length === 0 && (
          <div>
            <p className="text-ink-muted">Ask why the plan does what it does, or what changes if the weather does.</p>
            <ul className="mt-3 flex flex-col items-start gap-2">
              {DEMO_QUESTIONS.map((q) => (
                <li key={q}>
                  <button
                    type="button"
                    onClick={() => ask(q)}
                    className="rounded-control border border-line px-3 py-2 text-left hover:bg-surface-muted"
                  >
                    {q}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {exchanges.map((e) => (
          <div key={e.id} className="space-y-2">
            <p className="ml-8 rounded-card bg-surface-muted px-3 py-2">{e.question}</p>
            {e.status === "asking" && <p className="text-ink-muted">Thinking…</p>}
            {e.status === "failed" && (
              <p role="alert" className="text-risk">
                The assistant isn't reachable ({e.message}).
              </p>
            )}
            {e.status === "answered" && <Answer reply={e.reply} onKm={onKm} />}
          </div>
        ))}
      </div>

      <form onSubmit={submit} className="flex gap-2 border-t border-line p-3">
        <label htmlFor={`${titleId}-q`} className="sr-only">
          Your question
        </label>
        <input
          id={`${titleId}-q`}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          maxLength={500}
          placeholder="Why slow down at km 1,200?"
          className="min-h-11 min-w-0 flex-1 rounded-control border border-line bg-surface px-3"
        />
        <button
          type="submit"
          disabled={!draft.trim() || asking}
          aria-label="Ask"
          className="inline-flex size-11 items-center justify-center rounded-control bg-brand text-on-brand disabled:opacity-50"
        >
          <Send className="size-4" aria-hidden />
        </button>
      </form>
    </aside>
  );
}

function KmLink({ km, text, onKm }: { km: number; text: string; onKm: (km: number) => void }) {
  return (
    <button
      type="button"
      onClick={() => onKm(km)}
      className="font-medium text-brand-ink underline decoration-dotted underline-offset-2 hover:decoration-solid"
    >
      {text}
    </button>
  );
}

function Answer({ reply, onKm }: { reply: AssistantReply; onKm: (km: number) => void }) {
  const used = numbersUsed(reply.tool_calls);
  return (
    <div className="space-y-2">
      <p className="mr-8 leading-relaxed">
        {answerParts(reply.answer).map((part, i) =>
          "km" in part ? <KmLink key={i} km={part.km} text={part.text} onKm={onKm} /> : <span key={i}>{part.text}</span>,
        )}
      </p>
      <p className="flex flex-wrap gap-1.5 text-[11px]">
        {reply.mode === "offline" && <Tag>Canned answer</Tag>}
        {reply.sample && <Tag>Sample data</Tag>}
        {!reply.grounded && <Tag warn>Not checked: withheld</Tag>}
      </p>
      {/* Offline notes are about the server (no key, a limit reached); only a withheld answer's note is shown. */}
      {reply.note && reply.mode === "live" && <p className="text-xs text-ink-muted">{reply.note}</p>}
      {used.length > 0 && (
        <details className="rounded-card border border-line px-3 py-2 text-xs">
          <summary className="cursor-pointer font-medium">Numbers used</summary>
          {used.map(({ title, numbers }, i) => (
            <div key={i} className="mt-2">
              <p className="font-medium">{title}</p>
              <dl className="mt-1 grid grid-cols-[1fr_auto] gap-x-3 gap-y-0.5">
                {numbers.map(({ label, value, km }) => (
                  <div key={label} className="contents">
                    <dt className="text-ink-muted">{label}</dt>
                    <dd className="text-right tabular-nums">
                      {km === undefined ? value : <KmLink km={km} text={String(value)} onKm={onKm} />}
                    </dd>
                  </div>
                ))}
              </dl>
            </div>
          ))}
        </details>
      )}
    </div>
  );
}

function Tag({ children, warn = false }: { children: string; warn?: boolean }) {
  return (
    <span className={`rounded-full border px-2 py-0.5 ${warn ? "border-risk text-risk" : "border-line text-ink-muted"}`}>
      {children}
    </span>
  );
}
