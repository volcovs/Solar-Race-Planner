import { CalendarDays } from "lucide-react";
import { useEffect, useState } from "react";
import { getRaces } from "../lib/api";
import { chooseRace, chosenRace, type RacePlan } from "../lib/race";

/** "24 Aug 2025", the date in the race's zone. */
export const day = (iso: string, timeZone: string) =>
  new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone }).format(new Date(iso));

/** The race start's date in race time, "24 Aug 2025". */
export const raceDate = (race: RacePlan) => day(race.start_time, race.timezone);

/** The race the app shows: the current one, or a past race planned on the forecasts issued for it.
 * Hidden while there is only the current race. Choosing reloads the app on the chosen race.
 * The list is checked again every `intervalMs` and whenever the tab comes back into view, so a race
 * loaded meanwhile shows up without a reload; a failed check keeps the last list. */
export function RacePicker({
  reload = () => window.location.reload(),
  intervalMs = 5 * 60_000,
}: {
  reload?: () => void;
  intervalMs?: number;
}) {
  const [races, setRaces] = useState<RacePlan[]>([]);

  useEffect(() => {
    let controller: AbortController | undefined;
    const check = () => {
      controller?.abort();
      controller = new AbortController();
      getRaces(controller.signal)
        .then(setRaces)
        .catch(() => {}); // offline or aborted: keep what is shown
    };
    const onVisible = () => document.visibilityState === "visible" && check();

    check();
    const timer = setInterval(check, intervalMs);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      controller?.abort();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [intervalMs]);

  const current = races.find((r) => !r.archived);
  const past = races.filter((r) => r.archived);
  if (past.length === 0) return null;

  const chosen = chosenRace();
  const value = chosen && past.some((r) => r.plan_id === chosen.plan_id) ? chosen.plan_id : "";

  return (
    <label className="inline-flex h-9 items-center gap-2 rounded-full border border-line bg-surface px-3 text-sm text-ink-muted">
      <CalendarDays className="size-4 shrink-0" aria-hidden />
      <span className="sr-only">Race</span>
      <select
        aria-label="Race"
        value={value}
        onChange={(e) => {
          chooseRace(past.find((r) => r.plan_id === e.target.value) ?? null);
          reload();
        }}
        title="Race: today's on the live forecast, or a past race on the forecasts issued for it"
        className="max-w-48 bg-transparent text-ink focus:outline-none"
      >
        <option value="">{current ? `${raceDate(current)} · live` : "Current race"}</option>
        {past.map((race) => (
          <option key={race.plan_id} value={race.plan_id}>
            {raceDate(race)} · past
          </option>
        ))}
      </select>
    </label>
  );
}
