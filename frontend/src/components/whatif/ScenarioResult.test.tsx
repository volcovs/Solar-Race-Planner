import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { PlanResponse } from "../../lib/plan";
import { ScenarioResult } from "./ScenarioResult";

const km = [0, 100, 200, 300, 400];
const plan = (soc: number[]): PlanResponse => ({
  plan_id: "test",
  created_at: "2025-08-23T12:00:00Z",
  timezone: "UTC",
  min_soc: 0.1,
  stops: [],
  days: [{ day: 1, start_km: 0, end_km: 400 }],
  km,
  time_utc: km.map((k) => new Date(Date.UTC(2025, 7, 24, 8) + k * 45_000).toISOString()),
  speed_kmh: km.map(() => 80),
  soc,
  soc_p10: soc,
  soc_p90: soc,
});
const planned = plan([1, 0.6, 0.4, 0.3, 0.2]);

describe("ScenarioResult", () => {
  it("says where the battery runs out, and doesn't credit that plan's finish", () => {
    render(<ScenarioResult plan={plan([1, 0.3, 0, 0, 0.25])} baseline={planned} />);

    expect(screen.getByText("Battery runs out")).toBeInTheDocument();
    expect(screen.getByText("At km 200")).toBeInTheDocument();
    expect(screen.getByText(/Empty for 200 km: the car would stop/)).toBeInTheDocument();
    expect(screen.queryByText("+5 pts")).not.toBeInTheDocument(); // 25% vs 20% at the finish: not a gain
  });

  it("says nothing about running out when it doesn't", () => {
    render(<ScenarioResult plan={planned} />);
    expect(screen.queryByText("Battery runs out")).not.toBeInTheDocument();
  });
});
