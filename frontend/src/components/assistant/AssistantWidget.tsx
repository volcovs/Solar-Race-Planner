import { MessageCircle } from "lucide-react";
import { useState } from "react";
import { useNavigate } from "react-router";
import { AssistantPanel } from "./AssistantPanel";

/** The chat launcher in the bottom-right corner of every page, and the chat it opens. A km in an answer
 * opens the map there (on phones the chat covers the page, so it closes). */
export function AssistantWidget() {
  const [open, setOpen] = useState(false);
  const navigate = useNavigate();

  function showKm(km: number) {
    navigate(`/map?km=${km}`);
    if (window.matchMedia?.("(max-width: 767px)").matches) setOpen(false);
  }

  return (
    <>
      <AssistantPanel open={open} onClose={() => setOpen(false)} onKm={showKm} />
      {!open && (
        <button
          type="button"
          onClick={() => setOpen(true)}
          aria-label="Ask about the plan"
          className="fixed right-4 bottom-[calc(4.5rem+env(safe-area-inset-bottom))] z-40 inline-flex size-14 items-center justify-center rounded-full bg-brand text-on-brand shadow-lg transition-transform hover:scale-105 md:bottom-4"
        >
          <MessageCircle className="size-6" aria-hidden />
        </button>
      )}
    </>
  );
}
