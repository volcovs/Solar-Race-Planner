"""The assistant's tools: plan summary, conditions at a km, and scenarios, over a `PlanSource`.

Results carry ready-made percentages and differences, so the model can quote numbers instead of
computing them; the assistant checks that every number it says came from here (assistant.py).
The API's source is the stored plan (`serve.plan_source.StoredPlanSource`).
"""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Scenario:
    weather_shift_h: float = 0.0  # clouds this many hours earlier (−) or later (+)
    weather: str = "p50"
    start_soc: float = 1.0
    cda_factor: float = 1.0
    strategy: str = "planned"  # or "constant": the planned average speed all race


AS_FORECAST = Scenario()


class ToolError(ValueError):
    """A tool was called with input it cannot answer; the model is told why."""


class PlanSource(Protocol):
    def summary(self) -> dict[str, Any]: ...
    def conditions_at(self, km: float) -> dict[str, Any]: ...
    def scenario(self, scenario: Scenario, at_km: list[float]) -> dict[str, Any]: ...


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
        scenario = Scenario(
            weather_shift_h=float(args["weather_shift_h"]),
            weather=args["weather"],
            start_soc=args["start_soc_pct"] / 100,
            cda_factor=float(args["cda_factor"]),
            strategy=args["strategy"],
        )
        return source.scenario(scenario, [float(k) for k in args["at_km"]])
    raise ToolError(f"unknown tool {name!r}")
