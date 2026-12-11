import { CalendarDays, Clock, WifiOff } from "lucide-react";
import { useEffect, useState } from "react";
import { getForecast } from "../lib/api";
import { chosenRace } from "../lib/race";
import { useOnline } from "../lib/useOnline";
import { day, raceDate } from "./RacePicker";

/** Older than this, the forecast is worth a warning even with signal. Its age counts from the model
 * run's start, and runs are public about 8 h later, every 6 h: a just-refreshed forecast is about 8 h
 * old and the next one is due by about 14 h. Past 20 h, at least one refresh has been missed. */
const STALE_HOURS = 20;

const relative = new Intl.RelativeTimeFormat("en");

const UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
  ["year", 31_557_600],
  ["month", 2_629_800],
  ["day", 86_400],
  ["hour", 3_600],
  ["minute", 60],
];

/** "5 minutes ago", "28 hours ago", "15 months ago": the largest unit there are at least two of. */
export function age(from: Date, now = new Date()): string {
  const seconds = (from.getTime() - now.getTime()) / 1000;
  const [unit, size] = UNITS.find(([, size]) => Math.abs(seconds) >= 2 * size) ?? UNITS[UNITS.length - 1];
  return relative.format(Math.round(seconds / size), unit);
}

/** Says when the app is offline, and the forecast's age when offline or old; otherwise hidden. */
export function DataBanner() {
  const online = useOnline();
  const [issued, setIssued] = useState<Date | null>();

  useEffect(() => {
    let active = true;
    getForecast()
      .then((f) => active && setIssued(new Date(f.issue_time_utc)))
      .catch(() => active && setIssued(null));
    return () => {
      active = false;
    };
  }, [online]);

  const race = chosenRace();
  if (online && race?.archived)
    return (
      <aside
        aria-label="Data status"
        className="flex items-center gap-2 border-b border-line bg-surface-muted px-4 py-2 text-sm text-ink md:px-6"
      >
        <CalendarDays className="size-4 shrink-0" aria-hidden />
        <p>
          Past race, {raceDate(race)}: planned on the forecast as issued
          {issued ? ` on ${day(issued.toISOString(), race.timezone)}` : ""}.{" "}
          <span className="text-ink-muted">Weather bands are estimated: no ensemble was archived.</span>
        </p>
      </aside>
    );

  const hours = issued ? (Date.now() - issued.getTime()) / 3_600_000 : 0;
  if (online && !(issued && hours > STALE_HOURS)) return null;

  const forecast =
    issued === undefined ? "" : issued === null ? "No forecast saved on this device yet." : `Forecast issued ${age(issued)}.`;

  return (
    <aside
      aria-label="Data status"
      className={`flex items-center gap-2 border-b px-4 py-2 text-sm md:px-6 ${
        online ? "border-line bg-surface-muted text-ink" : "border-brand-band bg-brand-band text-brand-ink"
      }`}
    >
      {online ? <Clock className="size-4 shrink-0" aria-hidden /> : <WifiOff className="size-4 shrink-0" aria-hidden />}
      <p>
        {online ? (
          <>
            {forecast} <span className="text-ink-muted">It may be out of date.</span>
          </>
        ) : (
          <>
            <span className="font-semibold">Offline.</span> Showing what this device saved. {forecast}
          </>
        )}
      </p>
    </aside>
  );
}
