import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The tests run with VITE_API_MOCK=true (vite.config.ts); here it is off, as in a real build, so
// every call must reach the API at the path and with the body the backend serves.
let calls: { url: string; init?: RequestInit }[];

async function realApi() {
  vi.stubEnv("VITE_API_MOCK", "");
  vi.stubEnv("VITE_API_URL", "");
  vi.resetModules(); // the flag is read when the module loads
  return { api: await import("./api"), route: await import("./route") };
}

beforeEach(() => {
  calls = [];
  localStorage.clear();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return { ok: true, json: async () => (url.endsWith("/scenarios") ? { plans: [] } : {}) };
    }),
  );
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("api without mocks", () => {
  it("reads the plan, forecast, route, layers and health from the API", async () => {
    const { api, route } = await realApi();
    await api.getPlan();
    await api.getForecast();
    await api.getLayer("z0");
    await api.getHealth();
    expect(route.ROUTE_URL).toBe("/api/route");
    expect(calls.map((c) => c.url)).toEqual(["/api/plan", "/api/forecast", "/api/layers/z0", "/api/health"]);
  });

  it("posts the re-plan and scenarios with the Car page's car", async () => {
    const { api } = await realApi();
    const { REFERENCE_CAR } = await import("./car");
    await api.replan({ km: 1500, time_utc: "2025-08-25T02:00:00.000Z", soc: 0.65 });
    const scenario = { start_soc: 1, weather_shift_h: 0, weather: "p50" as const, cda_factor: 1, strategy: "planned" as const };
    await api.runScenarios([scenario]);

    const [replan, scenarios] = calls;
    expect(replan.url).toBe("/api/replan");
    expect(replan.init?.method).toBe("POST");
    expect(JSON.parse(replan.init!.body as string)).toEqual({
      km: 1500,
      time_utc: "2025-08-25T02:00:00.000Z",
      soc: 0.65,
      car: REFERENCE_CAR,
    });
    expect(scenarios.url).toBe("/api/scenarios");
    expect(JSON.parse(scenarios.init!.body as string)).toEqual({ scenarios: [scenario], car: REFERENCE_CAR });
  });

  it("says which call failed and the API's reason", async () => {
    const detail = { ok: false, status: 404, json: async () => ({ detail: "No plan in the database yet." }) };
    vi.stubGlobal("fetch", vi.fn(async () => detail));
    const { api } = await realApi();
    await expect(api.getPlan()).rejects.toThrow("/plan: 404 No plan in the database yet.");

    // A 422 from validation has a list, not a sentence: the status alone.
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false, status: 422, json: async () => ({ detail: [{}] }) })));
    await expect(api.replan({ km: 0, time_utc: "", soc: 1 })).rejects.toThrow(/^\/replan: 422$/);
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false, status: 502, json: async () => Promise.reject(new Error()) })));
    await expect(api.getLayer("landcover")).rejects.toThrow(/^\/layers\/landcover: 502$/);
  });
});
