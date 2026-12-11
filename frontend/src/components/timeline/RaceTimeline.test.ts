import { describe, expect, it } from "vitest";
import { namesThatFit } from "./RaceTimeline";

describe("namesThatFit", () => {
  const stops = [
    { km: 0, name: "Katherine" },
    { km: 40, name: "Dunmarra" }, // too close to Katherine at this scale
    { km: 300, name: "Tennant Creek" },
    { km: 330, name: "Barrow Creek" }, // too close to Tennant Creek
    { km: 600, name: "Alice Springs" },
  ];

  it("names a stop only when it clears the last name shown", () => {
    expect(namesThatFit(stops, 0.5)).toEqual([true, false, true, false, true]);
  });

  it("names them all when there is room", () => {
    expect(namesThatFit(stops, 5)).toEqual([true, true, true, true, true]);
  });
});
