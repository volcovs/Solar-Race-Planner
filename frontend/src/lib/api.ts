import type { AssistantReply } from "./assistant";
import { currentCar } from "./car";
import type { LayerName, MapLayer } from "./layers";
import type { ForecastResponse, PlanResponse, ReplanRequest, Scenario } from "./plan";
import { chooseRace, chosenPlanId, type RacePlan } from "./race";

// Deployed builds set VITE_API_URL to the API URL; in dev, /api is proxied to localhost:8000.
const BASE = import.meta.env.VITE_API_URL || "/api";

// Every call goes to the API. VITE_API_MOCK=true swaps in the in-browser stand-ins under mocks/
// instead (no backend needed: tests and offline demos); lib/route.ts reads the same flag.
const MOCK_API = import.meta.env.VITE_API_MOCK === "true";

export interface Health {
  status: string;
  version: string;
}

/** "/plan: 404 No plan in the database yet.": the API's own reason when it gives one as text. */
async function failure(path: string, res: Response): Promise<Error> {
  let detail: unknown;
  try {
    detail = ((await res.json()) as { detail?: unknown }).detail;
  } catch {
    // No JSON body: the status alone.
  }
  return new Error(`${path}: ${res.status}${typeof detail === "string" ? ` ${detail}` : ""}`);
}

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`${BASE}${path}`, { signal });
  if (!res.ok) throw await failure(path, res);
  return res.json() as Promise<T>;
}

/** Imported on demand, so a build without mocks doesn't include them. */
async function getMock<T>(path: "/plan" | "/forecast"): Promise<T> {
  const { mockResponse } = await import("../mocks/api");
  return mockResponse(path) as Promise<T>;
}

export const getHealth = () => getJson<Health>("/health");

/** `/plan` or `/forecast` of the race chosen in the header (lib/race.ts). A chosen race that is gone
 * from the server (its plan deleted) falls back to the current race. */
async function getRaceJson<T>(path: "/plan" | "/forecast", signal?: AbortSignal): Promise<T> {
  const planId = chosenPlanId();
  if (!planId) return getJson<T>(path, signal);
  try {
    return await getJson<T>(`${path}?plan_id=${encodeURIComponent(planId)}`, signal);
  } catch (error) {
    if (!(error instanceof Error && error.message.startsWith(`${path}?plan_id=${encodeURIComponent(planId)}: 404`)))
      throw error;
    chooseRace(null);
    return getJson<T>(path, signal);
  }
}

export const getPlan = (signal?: AbortSignal) =>
  MOCK_API ? getMock<PlanResponse>("/plan") : getRaceJson<PlanResponse>("/plan", signal);

export const getForecast = (signal?: AbortSignal) =>
  MOCK_API ? getMock<ForecastResponse>("/forecast") : getRaceJson<ForecastResponse>("/forecast", signal);

/** The races there are plans for (the header's race picker), latest start first; none in mock mode. */
export const getRaces = (signal?: AbortSignal) =>
  MOCK_API ? Promise.resolve<RacePlan[]>([]) : getJson<RacePlan[]>("/plans", signal);

/** A new plan from where the car is now, for the car on the Car page (sent with the request). */
export async function replan(request: ReplanRequest): Promise<PlanResponse> {
  if (MOCK_API) return (await import("../mocks/api")).mockReplan(request, currentCar());
  const res = await fetch(`${BASE}/replan`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...request, car: currentCar(), plan_id: chosenPlanId() }),
  });
  if (!res.ok) throw await failure("/replan", res);
  return res.json() as Promise<PlanResponse>;
}

/** One plan per scenario, in the same order, for the car on the Car page. Abort `signal` to cancel. */
export async function runScenarios(scenarios: Scenario[], signal?: AbortSignal): Promise<PlanResponse[]> {
  if (MOCK_API) return (await (await import("../mocks/api")).mockScenarios(scenarios, currentCar(), signal)).plans;
  const res = await fetch(`${BASE}/scenarios`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ scenarios, car: currentCar(), plan_id: chosenPlanId() }),
    signal,
  });
  if (!res.ok) throw await failure("/scenarios", res);
  return ((await res.json()) as { plans: PlanResponse[] }).plans;
}

/** The plan explainer (AI-05). Always the real API: it answers from canned templates when it has no model. */
export async function askAssistant(question: string, signal?: AbortSignal): Promise<AssistantReply> {
  const res = await fetch(`${BASE}/assistant`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question, plan_id: chosenPlanId() }),
    signal,
  });
  if (!res.ok) throw new Error(`/assistant: ${res.status}`);
  return res.json() as Promise<AssistantReply>;
}

/** A map layer's tiles, legend and credit. */
export async function getLayer(name: LayerName, signal?: AbortSignal): Promise<MapLayer> {
  if (MOCK_API) return (await import("../mocks/layers")).mockLayer(name, signal);
  return getJson<MapLayer>(`/layers/${name}`, signal);
}
