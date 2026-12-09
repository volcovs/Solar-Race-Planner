"""The assistant's tools: plan summary, conditions at a km, and scenarios, over a `PlanSource`.

Results carry ready-made percentages and differences, so the model can quote numbers instead of
computing them; the assistant checks that every number it says came from here (assistant.py).
Until the plan API exists (BE-04, BE-05), `SamplePlanSource` answers from the labelled sample.
"""

from typing import Any, Protocol

from solar_race_planner.assistant import sample
from solar_race_planner.model.car import CarConfig


class ToolError(ValueError):
    """A tool was called with input it cannot answer; the model is told why."""


class PlanSource(Protocol):
    def summary(self) -> dict[str, Any]: ...
    def conditions_at(self, km: float) -> dict[str, Any]: ...
    def scenario(self, scenario: sample.Scenario, at_km: list[float]) -> dict[str, Any]: ...


TOOLS = [
    {
        "name": "get_plan_summary",
        "description": "Overview of the current race plan: start and finish time, race days, "
        "average speed, battery at the finish and its lowest point, the battery floor, control stops "
        "and where each day ends.",
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "get_conditions_at_km",
        "description": "What the plan does at one route km and why: arrival time, planned speed "
        "against the race average, battery, sunlight, headwind against the route average, and how much "
        "the headwind and a low battery change the planned speed. Use it for any 'why' question about a "
        "place on the route.",
        "input_schema": {
            "type": "object",
            "properties": {
                "km": {"type": "number", "description": "Route km from the start line, 0 to the finish"}
            },
            "required": ["km"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "run_scenario",
        "description": "Re-plan under a what-if and compare it with the current plan: finish time, "
        "battery at the finish and its lowest point, average speed, and speed and battery at any km "
        "asked for. Use the defaults for anything the question does not change.",
        "input_schema": {
            "type": "object",
            "properties": {
                "weather_shift_h": {
                    "type": "number",
                    "description": "Clouds this many hours earlier (negative) or later (positive) "
                    "than forecast, -6 to 6; default 0",
                },
                "weather": {
                    "type": "string",
                    "enum": ["p10", "p50", "p90"],
                    "description": "Pessimistic, median or optimistic forecast; default p50",
                },
                "start_soc_pct": {
                    "type": "number",
                    "description": "Battery at the start, 10 to 100 %; default 100",
                },
                "cda_factor": {
                    "type": "number",
                    "description": "Drag against the car profile, 0.9 to 1.1; default 1",
                },
                "strategy": {
                    "type": "string",
                    "enum": ["planned", "constant"],
                    "description": "The planner's speeds, or the planned average speed held all race; "
                    "default planned",
                },
                "at_km": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "Route km to compare speed and battery at; may be empty",
                },
            },
            "required": ["weather_shift_h", "weather", "start_soc_pct", "cda_factor", "strategy", "at_km"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


def run_tool(source: PlanSource, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Call a tool by name; raises ToolError for input it cannot answer."""
    if name == "get_plan_summary":
        return source.summary()
    if name == "get_conditions_at_km":
        return source.conditions_at(float(args["km"]))
    if name == "run_scenario":
        checks = [
            ("weather_shift_h", -6, 6),
            ("start_soc_pct", 10, 100),
            ("cda_factor", 0.9, 1.1),
        ]
        for key, low, high in checks:
            if not low <= args[key] <= high:
                raise ToolError(f"{key} must be between {low} and {high}, got {args[key]}")
        scenario = sample.Scenario(
            weather_shift_h=float(args["weather_shift_h"]),
            weather=args["weather"],
            start_soc=args["start_soc_pct"] / 100,
            cda_factor=float(args["cda_factor"]),
            strategy=args["strategy"],
        )
        return source.scenario(scenario, [float(k) for k in args["at_km"]])
    raise ToolError(f"unknown tool {name!r}")


SAMPLE_NOTE = (
    "Sample data: made-up clouds and wind with a stand-in planner, not a real forecast or optimiser."
)


def _local(t) -> str:
    return t.astimezone(sample.TIMEZONE).strftime("%Y-%m-%d %H:%M")


def _average_speed(records) -> float:
    return sample.LENGTH_KM / sum(sample.STEP_KM / r["speed_kmh"] for r in records[:-1])


class SamplePlanSource:
    """Answers from the sample plan in sample.py, for the given car."""

    def __init__(self, car: CarConfig):
        self.car = car

    def _numbers(self, records) -> dict[str, Any]:
        lowest = min(records, key=lambda r: r["soc"])
        start_day = records[0]["time"].astimezone(sample.TIMEZONE).date()
        days: dict[int, list[float]] = {}
        for r in records:
            day = (r["time"].astimezone(sample.TIMEZONE).date() - start_day).days + 1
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
        records = sample.plan(self.car)
        floor = self.car.battery.min_soc
        below = [r["km"] for r in records if r["soc"] < floor]
        return {
            "sample": True,
            "note": SAMPLE_NOTE,
            "route_km": sample.LENGTH_KM,
            "timezone": str(sample.TIMEZONE),
            **self._numbers(records),
            "battery_floor_pct": round(100 * floor, 1),
            "below_floor_from_km_to_km": [below[0], below[-1]] if below else None,
            "control_stops_km": list(sample.CONTROL_STOPS_KM),
        }

    def conditions_at(self, km: float) -> dict[str, Any]:
        if not 0 <= km <= sample.LENGTH_KM:
            raise ToolError(f"km must be between 0 and {sample.LENGTH_KM}, got {km}")
        records = sample.plan(self.car)
        r = records[round(km / sample.STEP_KM)]
        average = _average_speed(records)
        average_wind = sum(x["headwind_ms"] for x in records) / len(records)
        next_stop = next((s for s in sample.CONTROL_STOPS_KM if s > r["km"]), None)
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

    def scenario(self, scenario: sample.Scenario, at_km: list[float]) -> dict[str, Any]:
        if any(not 0 <= km <= sample.LENGTH_KM for km in at_km):
            raise ToolError(f"at_km values must be between 0 and {sample.LENGTH_KM}")
        base, changed = sample.plan(self.car), sample.plan(self.car, scenario)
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
                for i in (round(km / sample.STEP_KM) for km in at_km)
            ],
        }
