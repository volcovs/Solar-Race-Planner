"""A labelled sample plan for the assistant's tests: `SamplePlanSource` answers from it.

Made-up clouds and wind on a 3,000 km route, the same rules as the frontend mock
(`frontend/src/mocks/api.ts`): a cruise speed found by bisection so the car finishes with about 20 %
battery, eased into headwinds and near the battery floor, driving 08:00–17:00 local with 30-minute
control stops. Battery use comes from the energy model. Every result says `sample: true`.
"""

import math
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from solar_race_planner.assistant.tools import AS_FORECAST, Scenario, ToolError
from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import segment_energy_wh, solar_energy_wh

TIMEZONE = ZoneInfo("Australia/Darwin")
START = datetime(2025, 8, 24, 8, 30, tzinfo=TIMEZONE)
LENGTH_KM = 3000
STEP_KM = 1.0
CONTROL_STOPS_KM = tuple(range(300, LENGTH_KM, 300))
DRIVE_FROM_H, DRIVE_UNTIL_H = 8, 17
CONTROL_STOP = timedelta(minutes=30)
FINISH_SOC = 0.2
CLOUD_KM_PER_H = 80  # a cloud shift of one hour moves the clouds this far along the route
WEATHER = {"p10": (0.85, 1.5), "p50": (1.0, 0.0), "p90": (1.1, -1.5)}  # sun factor, added headwind m/s


def sunlight_share(km: float, shift_h: float = 0.0) -> float:
    """Made-up clouds laid along the route: the share of sunlight that gets through (0.4–1)."""
    x = km - CLOUD_KM_PER_H * shift_h
    cloud = min(max(0.5 + 0.5 * math.sin(x / 97) + 0.3 * math.sin(x / 41 + 1), 0), 1)
    return 1 - 0.6 * min(max((cloud - 0.6) / 0.4, 0), 1)


def headwind_ms(km: float, extra: float = 0.0) -> float:
    """Made-up wind along the route, m/s: + against the car."""
    return 3 * math.sin(km / 180) + 2 * math.sin(km / 53 + 2) + extra


def clear_sky_w_m2(t: datetime) -> float:
    local = t.astimezone(TIMEZONE)
    hour = local.hour + local.minute / 60
    height = math.sin(math.pi * (hour - 6.25) / 11.5)
    return 1050 * height**1.2 if height > 0 else 0.0


def simulate(
    car: CarConfig, scenario: Scenario, cruise_kmh: float | None = None, constant_kmh: float | None = None
):
    """Drive the route in 1 km steps; one record per km with the plan and its conditions."""
    sun, extra_wind = WEATHER[scenario.weather]
    car = car.model_copy(update={"cda_m2": car.cda_m2 * scenario.cda_factor})
    floor = car.battery.min_soc
    t, soc, records = START, scenario.start_soc, []
    stops = list(CONTROL_STOPS_KM)
    km = 0.0
    while True:
        share = sunlight_share(km, scenario.weather_shift_h)
        ghi = min(1100.0, sun * clear_sky_w_m2(t) * share)
        wind = headwind_ms(km, extra_wind)
        headwind_factor = 1 - 0.03 * wind
        reserve_factor = 0.4 + 0.6 * min(max((soc - floor) / 0.1, 0), 1)
        planned = (cruise_kmh or 70) * headwind_factor * reserve_factor
        speed = constant_kmh or min(max(planned, 15), car.max_speed_kmh)
        records.append(
            {
                "km": km,
                "time": t,
                "speed_kmh": speed,
                "cruise_kmh": constant_kmh or cruise_kmh or 70,
                "soc": soc,
                "ghi_w_m2": ghi,
                "sunlight_share": share,
                "headwind_ms": wind,
                "headwind_factor": headwind_factor,
                "reserve_factor": reserve_factor,
            }
        )
        if km >= LENGTH_KM:
            return records
        hours = STEP_KM / speed
        # battery_wh is what the battery gains (charge > 0); 25 °C air, flat array taking the GHI.
        energy = segment_energy_wh(car, STEP_KM * 1000, speed / 3.6, ghi, 25.0, headwind_ms=wind)
        net_wh = -float(energy.battery_wh)
        soc = min(max(soc - net_wh / car.battery.capacity_wh, 0.02), 1.0)
        t += timedelta(hours=hours)
        km += STEP_KM
        departure = t
        if stops and km >= stops[0]:
            stops.pop(0)
            departure += CONTROL_STOP
        local = departure.astimezone(TIMEZONE)
        if local.hour >= DRIVE_UNTIL_H:
            departure = (local + timedelta(days=1)).replace(
                hour=DRIVE_FROM_H, minute=0, second=0, microsecond=0
            )
        while t < departure:  # parked: the array charges the battery while the sun is up
            gained_wh = float(solar_energy_wh(car, sun * clear_sky_w_m2(t), 600))
            soc = min(soc + gained_wh / car.battery.capacity_wh, 1.0)
            t += timedelta(minutes=10)
        t = departure


@lru_cache(maxsize=32)
def plan(car: CarConfig, scenario: Scenario = AS_FORECAST) -> tuple[dict, ...]:
    """The plan for a scenario: the fastest cruise speed that still finishes with about 20 % battery."""
    slow, fast = 20.0, car.max_speed_kmh
    for _ in range(12):
        cruise = (slow + fast) / 2
        if simulate(car, scenario, cruise_kmh=cruise)[-1]["soc"] > FINISH_SOC:
            slow = cruise
        else:
            fast = cruise
    records = simulate(car, scenario, cruise_kmh=slow)
    if scenario.strategy == "constant":
        average = LENGTH_KM / sum(STEP_KM / r["speed_kmh"] for r in records[:-1])
        records = simulate(car, scenario, constant_kmh=average)
    return tuple(records)


SAMPLE_NOTE = (
    "Sample data: made-up clouds and wind with a stand-in planner, not a real forecast or optimiser."
)


def _local(t) -> str:
    return t.astimezone(TIMEZONE).strftime("%Y-%m-%d %H:%M")


def _average_speed(records) -> float:
    return LENGTH_KM / sum(STEP_KM / r["speed_kmh"] for r in records[:-1])


class SamplePlanSource:
    """Answers from the sample plan in py, for the given car."""

    def __init__(self, car: CarConfig):
        self.car = car

    def _numbers(self, records) -> dict[str, Any]:
        lowest = min(records, key=lambda r: r["soc"])
        start_day = records[0]["time"].astimezone(TIMEZONE).date()
        days: dict[int, list[float]] = {}
        for r in records:
            day = (r["time"].astimezone(TIMEZONE).date() - start_day).days + 1
            days.setdefault(day, [r["km"], r["km"]])[1] = r["km"]
        return {
            "start_local": _local(records[0]["time"]),
            "finish_local": _local(records[-1]["time"]),
            "race_days": len(days),
            "average_speed_kmh": round(_average_speed(records), 1),
            "finish_soc_pct": round(100 * records[-1]["soc"], 1),
            "lowest_soc_pct": round(100 * lowest["soc"], 1),
            "lowest_soc_km": lowest["km"],
            "days": [{"day": d, "start_km": a, "end_km": b} for d, (a, b) in days.items()],
        }

    def summary(self) -> dict[str, Any]:
        records = plan(self.car)
        floor = self.car.battery.min_soc
        below = [r["km"] for r in records if r["soc"] < floor]
        return {
            "sample": True,
            "note": SAMPLE_NOTE,
            "route_km": LENGTH_KM,
            "timezone": str(TIMEZONE),
            **self._numbers(records),
            "battery_floor_pct": round(100 * floor, 1),
            "below_floor_from_km_to_km": [below[0], below[-1]] if below else None,
            "control_stops_km": list(CONTROL_STOPS_KM),
        }

    def conditions_at(self, km: float) -> dict[str, Any]:
        if not 0 <= km <= LENGTH_KM:
            raise ToolError(f"km must be between 0 and {LENGTH_KM}, got {km}")
        records = plan(self.car)
        r = records[round(km / STEP_KM)]
        average = _average_speed(records)
        average_wind = sum(x["headwind_ms"] for x in records) / len(records)
        next_stop = next((s for s in CONTROL_STOPS_KM if s > r["km"]), None)
        return {
            "sample": True,
            "note": SAMPLE_NOTE,
            "km": r["km"],
            "arrival_local": _local(r["time"]),
            "planned_speed_kmh": round(r["speed_kmh"], 1),
            "race_average_speed_kmh": round(average, 1),
            "speed_vs_average_kmh": round(r["speed_kmh"] - average, 1),
            "planner_cruise_kmh": round(r["cruise_kmh"], 1),
            "speed_change_from_headwind_pct": round(100 * (r["headwind_factor"] - 1), 1),
            "speed_change_from_low_battery_pct": round(100 * (r["reserve_factor"] - 1), 1),
            "battery_soc_pct": round(100 * r["soc"], 1),
            "battery_floor_pct": round(100 * self.car.battery.min_soc, 1),
            "sunlight_w_m2": round(r["ghi_w_m2"]),
            "sunlight_share_of_clear_sky_pct": round(100 * r["sunlight_share"]),
            "headwind_ms": round(r["headwind_ms"], 1),
            "route_average_headwind_ms": round(average_wind, 1),
            "next_control_stop_km": next_stop,
        }

    def scenario(self, scenario: Scenario, at_km: list[float]) -> dict[str, Any]:
        if any(not 0 <= km <= LENGTH_KM for km in at_km):
            raise ToolError(f"at_km values must be between 0 and {LENGTH_KM}")
        base, changed = plan(self.car), plan(self.car, scenario)
        before, after = self._numbers(base), self._numbers(changed)
        minutes = (changed[-1]["time"] - base[-1]["time"]).total_seconds() / 60
        return {
            "sample": True,
            "note": SAMPLE_NOTE + " Speeds are re-planned by the same stand-in planner.",
            "scenario": {
                "weather_shift_h": scenario.weather_shift_h,
                "weather": scenario.weather,
                "start_soc_pct": round(100 * scenario.start_soc, 1),
                "cda_factor": scenario.cda_factor,
                "strategy": scenario.strategy,
            },
            "current_plan": {k: v for k, v in before.items() if k != "days"},
            "scenario_plan": {k: v for k, v in after.items() if k != "days"},
            "changes": {
                "finish_time_min": round(minutes),
                "finish_soc_pct_points": round(after["finish_soc_pct"] - before["finish_soc_pct"], 1),
                "lowest_soc_pct_points": round(after["lowest_soc_pct"] - before["lowest_soc_pct"], 1),
                "average_speed_kmh": round(after["average_speed_kmh"] - before["average_speed_kmh"], 1),
            },
            "at_km": [
                {
                    "km": base[i]["km"],
                    "current_speed_kmh": round(base[i]["speed_kmh"], 1),
                    "scenario_speed_kmh": round(changed[i]["speed_kmh"], 1),
                    "current_soc_pct": round(100 * base[i]["soc"], 1),
                    "scenario_soc_pct": round(100 * changed[i]["soc"], 1),
                    "current_sunlight_w_m2": round(base[i]["ghi_w_m2"]),
                    "scenario_sunlight_w_m2": round(changed[i]["ghi_w_m2"]),
                }
                for i in (round(km / STEP_KM) for km in at_km)
            ],
        }
