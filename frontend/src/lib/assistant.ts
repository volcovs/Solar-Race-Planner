// The plan explainer's replies (POST /assistant, docs/data-contracts.md) and how the chat panel shows them.

export interface ToolCall {
  tool: string;
  input: Record<string, unknown> | null;
  result: Record<string, unknown>;
}

export interface AssistantReply {
  answer: string;
  mode: "live" | "offline";
  grounded: boolean; // every number in the answer came from a tool or the question
  sample: boolean; // built on a labelled sample plan (tests), not a stored one
  tool_calls: ToolCall[];
  note: string | null; // why it is offline, or why an answer was withheld
}

/** The questions the demo uses; offline, the API answers exactly these from its templates. */
export const DEMO_QUESTIONS = ["Why slow down at km 1,200?", "What if clouds arrive 1 h early?", "Give me a summary of the plan"];

export type AnswerPart = { text: string } | { text: string; km: number };

const KM = /\bkm\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?/gi;

/** The answer split into text and "km …" mentions, which the panel turns into links to that km. */
export function answerParts(answer: string): AnswerPart[] {
  const parts: AnswerPart[] = [];
  let last = 0;
  for (const match of answer.matchAll(KM)) {
    if (match.index > last) parts.push({ text: answer.slice(last, match.index) });
    parts.push({ text: match[0], km: Number(match[1].replace(/,/g, "")) });
    last = match.index + match[0].length;
  }
  if (last < answer.length) parts.push({ text: answer.slice(last) });
  return parts;
}

export interface NumberUsed {
  label: string;
  value: string | number;
  km?: number; // the value is a place on the route
}

const TOOL_TITLES: Record<string, (input: Record<string, unknown>) => string> = {
  get_plan_summary: () => "Plan summary",
  get_conditions_at_km: (input) => `Conditions at km ${input.km}`,
  run_scenario: (input) => `Scenario: clouds ${input.weather_shift_h} h, ${input.weather}, ${input.strategy}`,
};

const label = (key: string) => key.replace(/_pct$/, " %").replace(/_/g, " ");
const isKm = (key: string) => key === "km" || key.endsWith("_km");

/** Each tool call with the numbers it returned, one level of nesting flattened; notes left out. */
export function numbersUsed(calls: ToolCall[]): { title: string; numbers: NumberUsed[] }[] {
  return calls.map(({ tool, input, result }) => {
    const numbers: NumberUsed[] = [];
    const add = (key: string, value: unknown, prefix = "") => {
      if (typeof value === "number") numbers.push({ label: prefix + label(key), value, ...(isKm(key) && { km: value }) });
      else if (typeof value === "string" && key !== "note") numbers.push({ label: prefix + label(key), value });
    };
    for (const [key, value] of Object.entries(result)) {
      if (value && typeof value === "object" && !Array.isArray(value)) {
        for (const [inner, v] of Object.entries(value)) add(inner, v, `${label(key)} · `);
      } else add(key, value);
    }
    return { title: TOOL_TITLES[tool]?.(input ?? {}) ?? tool, numbers };
  });
}
