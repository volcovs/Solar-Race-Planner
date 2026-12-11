import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { getRaces } from "../lib/api";
import { chosenPlanId, chooseRace, type RacePlan } from "../lib/race";
import { RacePicker } from "./RacePicker";

vi.mock("../lib/api", () => ({ getRaces: vi.fn() }));

const ZONE = "Australia/Darwin";
const CURRENT: RacePlan = { plan_id: "now", start_time: "2026-12-13T22:30:00Z", finish_eta: null, archived: false, timezone: ZONE };
const PAST: RacePlan = { plan_id: "aug", start_time: "2025-08-23T22:30:00Z", finish_eta: null, archived: true, timezone: ZONE };

afterEach(() => {
  chooseRace(null);
  vi.restoreAllMocks();
});

describe("RacePicker", () => {
  it("offers the current race and the past ones, dated in race time", async () => {
    vi.mocked(getRaces).mockResolvedValue([CURRENT, PAST]);
    render(<RacePicker />);

    const picker = await screen.findByRole("combobox", { name: "Race" });
    expect([...(picker as HTMLSelectElement).options].map((o) => o.text)).toEqual([
      "14 Dec 2026 · live",
      "24 Aug 2025 · past",
    ]);
    expect(picker).toHaveValue("");
  });

  it("is hidden while there is only the current race", async () => {
    vi.mocked(getRaces).mockResolvedValue([CURRENT]);
    render(<RacePicker />);
    await new Promise((resolve) => setTimeout(resolve, 20));

    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("remembers the chosen race, sends it to the API and reloads; the current race clears it", async () => {
    vi.mocked(getRaces).mockResolvedValue([CURRENT, PAST]);
    const reload = vi.fn();
    render(<RacePicker reload={reload} />);

    fireEvent.change(await screen.findByRole("combobox", { name: "Race" }), { target: { value: "aug" } });
    expect(chosenPlanId()).toBe("aug");
    expect(reload).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByRole("combobox", { name: "Race" }), { target: { value: "" } });
    expect(chosenPlanId()).toBeUndefined();
  });

  it("shows a race loaded meanwhile when the tab comes back into view, and keeps the list when offline", async () => {
    vi.mocked(getRaces).mockResolvedValueOnce([CURRENT]).mockResolvedValueOnce([CURRENT, PAST]).mockRejectedValue(new Error("offline"));
    render(<RacePicker />);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();

    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(await screen.findByRole("combobox", { name: "Race" })).toBeInTheDocument();

    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByRole("combobox", { name: "Race" })).toBeInTheDocument();
  });

  it("checks again every interval", async () => {
    vi.useFakeTimers();
    vi.mocked(getRaces).mockReset().mockResolvedValue([CURRENT]);
    render(<RacePicker intervalMs={1000} />);
    expect(getRaces).toHaveBeenCalledTimes(1);

    await act(() => vi.advanceTimersByTimeAsync(2500));
    expect(getRaces).toHaveBeenCalledTimes(3);
    vi.useRealTimers();
  });
});
