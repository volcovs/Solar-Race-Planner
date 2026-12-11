"""The assistant's `PlanSource` on real data: the latest stored plan, and what-ifs re-planned from it.

`summary` and `conditions_at` read the plan GET /plan serves and the forecast GET /forecast samples
along it; `scenario` runs the planner again (the same `plan_race` as POST /scenarios) with the what-if
applied to the latest plan's own start, battery and band, and compares the two.
"""

import bisect
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy.orm import Session

from solar_race_planner.assistant.sample import Scenario
from solar_race_planner.assistant.tools import ToolError
from solar_race_planner.model.plan_bridge import clear_sky_w_m2
from solar_race_planner.model.planner import (
    TIMEZONE,
    PlanInputs,
    PlannerInputError,
    load_planning_data,
    plan_race,
)
from solar_race_planner.serve import views
from solar_race_planner.serve.job_runner import reference_car
from solar_race_planner.storage import access

NO_PLAN = "there is no plan yet; one is made after each forecast refresh"


def _when(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _local(iso: str) -> str:
    return _when(iso).astimezone(ZoneInfo(TIMEZONE)).strftime("%Y-%m-%d %H:%M")


def _moving_kmh(plan: dict) -> float:
    if plan.get("cruise_kmh"):
        return float(plan["cruise_kmh"])
    km, speed = np.asarray(plan["km"], dtype=float), np.asarray(plan["speed_kmh"], dtype=float)
    return float((km[-1] - km[0]) / np.sum(np.diff(km) / speed[:-1]))


def _index(plan: dict, km: float) -> int:
    # The plan point at or just before `km` (the point's speed is the one driven from it)
    return max(bisect.bisect_right(plan["km"], km + 1e-9) - 1, 0)


def numbers(plan: dict) -> dict[str, Any]:
    """The figures the assistant quotes for one plan (the latest, or a what-if)."""
    soc = plan["soc"]
    low = int(np.argmin(soc))
    return {
        "start_local": _local(plan["time_utc"][0]),
        "finish_local": _local(plan["time_utc"][-1]),
        "race_days": len(plan["days"]),
        "average_speed_kmh": round(_moving_kmh(plan), 1),
        "finish_soc_pct": round(100 * soc[-1], 1),
        "lowest_soc_pct": round(100 * soc[low], 1),
        "lowest_soc_km": plan["km"][low],
        "safe_under_p10": plan["safe_under_p10"],
        "first_unsafe_km": plan.get("first_unsafe_km"),
        "days": plan["days"],
    }


class StoredPlanSource:
    """Answers from the database: the latest plan and the forecast it was made on."""

    def __init__(self, session: Session, plan_id: str | None = None):
        self.session = session
        self.plan_id = plan_id  # an archived race's plan (GET /plans); the current one when None

    def _plan(self) -> dict:
        stored = access.select_plan(self.session, self.plan_id)
        plan = None
        if stored is not None:
            plan = views.latest_plan_response(self.session, stored.id, reference_car().battery.min_soc)
        if plan is None:
            raise ToolError(NO_PLAN)
        return plan

    def summary(self) -> dict[str, Any]:
        plan = self._plan()
        floor = plan["min_soc"]
        below = [km for km, s in zip(plan["km"], plan["soc"], strict=True) if s < floor - 1e-9]
        return {
            "sample": False,
            "route_km": plan["km"][-1],
            "timezone": TIMEZONE,
            **numbers(plan),
            "battery_floor_pct": round(100 * floor, 1),
            "below_floor_from_km_to_km": [below[0], below[-1]] if below else None,
            "control_stops_km": [s["km"] for s in plan["stops"] if s["kind"] == "control_stop"],
        }

    def conditions_at(self, km: float) -> dict[str, Any]:
        plan = self._plan()
        start, end = plan["km"][0], plan["km"][-1]
        if not start <= km <= end:
            raise ToolError(f"km must be between {start:g} and {end:g}, got {km}")
        i = _index(plan, km)
        average = _moving_kmh(plan)
        result = {
            "sample": False,
            "km": plan["km"][i],
            "arrival_local": _local(plan["time_utc"][i]),
            "planned_speed_kmh": round(plan["speed_kmh"][i], 1),
            "race_average_speed_kmh": round(average, 1),
            "speed_vs_average_kmh": round(plan["speed_kmh"][i] - average, 1),
            "battery_soc_pct": round(100 * plan["soc"][i], 1),
            "battery_soc_p10_pct": round(100 * plan["soc_p10"][i], 1),
            "battery_floor_pct": round(100 * plan["min_soc"], 1),
            "next_control_stop_km": next(
                (s["km"] for s in plan["stops"] if s["kind"] == "control_stop" and s["km"] > plan["km"][i]),
                None,
            ),
        }
        weather = self._weather(plan, i)
        return result | weather

    def _weather(self, plan: dict, i: int) -> dict[str, Any]:
        # The forecast at the plan's km and time, as GET /forecast gives it; nothing when none stored
        stored = access.select_plan(self.session, self.plan_id)
        issued = access.plan_forecast_issue(self.session, stored) if stored is not None else None
        if issued is None:
            return {}
        segments = access.get_route_segments(self.session)
        forecast = views.forecast_response(
            segments, access.get_forecasts_issued_at(self.session, issued), plan, issued
        )
        ghi, headwind = forecast["ghi_w_m2"], forecast["headwind_ms"]
        km = plan["km"][i]
        near = min(segments, key=lambda s: abs(s.km - km)) if segments else None
        clear = (
            float(clear_sky_w_m2(near.latitude, near.longitude, [_when(plan["time_utc"][i])])[0])
            if near is not None
            else 0.0
        )
        return {
            "sunlight_w_m2": round(ghi[i]),
            "sunlight_share_of_clear_sky_pct": round(100 * ghi[i] / clear) if clear > 50 else None,
            "headwind_ms": round(headwind[i], 1),
            "route_average_headwind_ms": round(float(np.mean(headwind)), 1),
        }

    def scenario(self, scenario: Scenario, at_km: list[float]) -> dict[str, Any]:
        plan = self._plan()
        if any(not plan["km"][0] <= km <= plan["km"][-1] for km in at_km):
            raise ToolError(f"at_km values must be between {plan['km'][0]:g} and {plan['km'][-1]:g}")
        base_inputs = plan.get("inputs", {})
        start = _when(plan.get("start_time") or plan["time_utc"][0])
        inputs = PlanInputs(
            start_km=float(base_inputs.get("start_km", plan["km"][0])),
            start_time=start,
            start_soc=scenario.start_soc,
            car=reference_car(),
            weather=scenario.weather,
            weather_shift_h=scenario.weather_shift_h,
            cda_factor=scenario.cda_factor,
            strategy=scenario.strategy,
        )
        try:
            changed = plan_race(load_planning_data(self.session, start), inputs).to_response()
        except PlannerInputError as error:
            raise ToolError(str(error)) from error
        before, after = numbers(plan), numbers(changed)
        minutes = (_when(changed["time_utc"][-1]) - _when(plan["time_utc"][-1])).total_seconds() / 60
        rows = []
        for km in at_km:
            i, j = _index(plan, km), _index(changed, km)
            rows.append(
                {
                    "km": plan["km"][i],
                    "current_speed_kmh": round(plan["speed_kmh"][i], 1),
                    "scenario_speed_kmh": round(changed["speed_kmh"][j], 1),
                    "current_soc_pct": round(100 * plan["soc"][i], 1),
                    "scenario_soc_pct": round(100 * changed["soc"][j], 1),
                }
            )
        return {
            "sample": False,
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
            "at_km": rows,
        }
