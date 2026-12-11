/** Which race the app shows: the current one (nothing chosen), or a past race picked in the header.
 * Kept in this browser only, like the car profile; every call to the API sends it (lib/api.ts). */

export interface RacePlan {
  plan_id: string;
  start_time: string;
  finish_eta: string | null;
  /** A past race, planned on the forecasts issued for it (GET /plans). */
  archived: boolean;
  /** The race's IANA zone: its dates are given in race time. */
  timezone: string;
}

const STORAGE_KEY = "srp.race";

/** The chosen past race, or null for the current one. */
export function chosenRace(): RacePlan | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as RacePlan) : null;
  } catch {
    return null; // storage blocked or a broken value: the current race
  }
}

/** Choose a past race, or `null` for the current one. */
export function chooseRace(race: RacePlan | null): void {
  try {
    if (race?.archived) localStorage.setItem(STORAGE_KEY, JSON.stringify(race));
    else localStorage.removeItem(STORAGE_KEY);
  } catch {
    // Storage blocked: the current race.
  }
}

/** The chosen race's plan id, for the API; undefined for the current race. */
export const chosenPlanId = (): string | undefined => chosenRace()?.plan_id;
