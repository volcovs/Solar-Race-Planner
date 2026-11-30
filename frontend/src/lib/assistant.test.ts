import { describe, expect, it } from "vitest";
import { answerParts, numbersUsed, type ToolCall } from "./assistant";

describe("answerParts", () => {
  it("turns each km mention into a link, with thousands separators and decimals", () => {
    expect(answerParts("At km 1,200 it is faster than at km 2642.5.")).toEqual([
      { text: "At " },
      { text: "km 1,200", km: 1200 },
      { text: " it is faster than at " },
      { text: "km 2642.5", km: 2642 },
      { text: "." },
    ]);
  });

  it("leaves speeds and plain text alone", () => {
    expect(answerParts("It drives 76.8 km/h.")).toEqual([{ text: "It drives 76.8 km/h." }]);
  });
});

describe("numbersUsed", () => {
  const conditions: ToolCall = {
    tool: "get_conditions_at_km",
    input: { km: 1200 },
    result: { sample: true, note: "Sample data…", km: 1200, planned_speed_kmh: 76.8, battery_soc_pct: 28.4, arrival_local: "2025-08-26 09:40" },
  };

  it("lists each tool's numbers with readable labels, km values as places", () => {
    const [{ title, numbers }] = numbersUsed([conditions]);

    expect(title).toBe("Conditions at km 1200");
    expect(numbers).toEqual([
      { label: "km", value: 1200, km: 1200 },
      { label: "planned speed kmh", value: 76.8 },
      { label: "battery soc %", value: 28.4 },
      { label: "arrival local", value: "2025-08-26 09:40" },
    ]);
  });

  it("flattens one level of nesting and skips lists", () => {
    const scenario: ToolCall = {
      tool: "run_scenario",
      input: { weather_shift_h: -1, weather: "p50", strategy: "planned" },
      result: { changes: { finish_time_min: -25 }, scenario_plan: { lowest_soc_km: 2677 }, at_km: [] },
    };

    const [{ title, numbers }] = numbersUsed([scenario]);

    expect(title).toBe("Scenario: clouds -1 h, p50, planned");
    expect(numbers).toEqual([
      { label: "changes · finish time min", value: -25 },
      { label: "scenario plan · lowest soc km", value: 2677, km: 2677 },
    ]);
  });
});
