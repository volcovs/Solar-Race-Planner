"""Schemas for background plan jobs, live re-planning and what-if scenarios."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from solar_race_planner.model.car import CarConfig

MAX_SCENARIOS = 3

Fraction = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]


class JobAcceptedOut(BaseModel):
    """A background job was stored and started; poll `status_url` for its outcome."""

    job_id: str
    kind: str
    status: Literal["queued", "running", "completed", "failed"]
    created_at: datetime
    status_url: str


class JobStatusOut(BaseModel):
    """A job's stored state. `result` is set once it has completed; `error` once it has failed."""

    job_id: str
    kind: str
    status: Literal["queued", "running", "completed", "failed"]
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    plan_id: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None


class StopOut(BaseModel):
    kind: Literal["start", "control_stop", "finish"]
    name: str
    km: float


class DayOut(BaseModel):
    day: int
    start_km: float
    end_km: float


class PlanResponseOut(BaseModel):
    """A plan as the web app reads it (frontend/src/lib/plan.ts): one array per quantity, ordered by km,
    all the same length, plus a summary for comparing plans."""

    model_config = ConfigDict(extra="allow")

    plan_id: str
    created_at: str
    timezone: str
    min_soc: float
    stops: list[StopOut]
    days: list[DayOut]
    km: list[float]
    time_utc: list[str]
    speed_kmh: list[float]
    soc: list[float] = Field(description="Planned SoC on the forecast band the plan was made for")
    soc_p10: list[float] = Field(description="SoC on the same schedule under the pessimistic forecast")
    soc_p90: list[float] = Field(description="SoC on the same schedule under the optimistic forecast")
    start_time: str
    finish_eta: str
    total_time_hours: float
    safe_under_p10: bool = Field(description="The battery stays at or above min_soc even under P10")
    first_unsafe_km: float | None = Field(
        None, description="Where the P10 SoC first goes below min_soc (null when safe_under_p10)"
    )
    feasible: bool = Field(description="The battery stays at or above min_soc on the planned band")
    cruise_kmh: float = Field(description="The plan's average speed while moving (stops and nights left out)")
    inputs: dict[str, Any]
    provenance: dict[str, Any]


class ReplanRequest(BaseModel):
    """Where the car is now. The answer is a plan from there to the finish."""

    model_config = ConfigDict(extra="forbid")

    km: float = Field(ge=0.0, allow_inf_nan=False, description="Distance from the start, km")
    time_utc: AwareDatetime = Field(description="The car's clock now, ISO 8601 with a zone")
    soc: Fraction = Field(description="State of charge now, 0-1")
    weather: Literal["p10", "p50", "p90"] = "p50"
    car: CarConfig | None = Field(default=None, description="Car profile; the reference car when omitted")
    plan_id: str | None = Field(
        default=None,
        description="Plans for the race of this plan (GET /plans); the current race's when omitted",
    )


class ScenarioVariant(BaseModel):
    """One what-if: what to change against the plan's own assumptions."""

    model_config = ConfigDict(extra="forbid")

    start_soc: Fraction = 1.0
    weather_shift_h: float = Field(
        default=0.0, ge=-12.0, le=12.0, allow_inf_nan=False, description="Clouds this many hours later (+)"
    )
    weather: Literal["p10", "p50", "p90"] = "p50"
    cda_factor: float = Field(
        default=1.0, ge=0.5, le=2.0, allow_inf_nan=False, description="Drag area multiplier"
    )
    strategy: Literal["planned", "constant"] = "planned"


class ScenarioRequest(BaseModel):
    """One to three variants, planned from the same start and returned in the same order."""

    model_config = ConfigDict(extra="forbid")

    scenarios: list[ScenarioVariant] = Field(min_length=1, max_length=MAX_SCENARIOS)
    car: CarConfig | None = Field(default=None, description="Car profile; the reference car when omitted")
    plan_id: str | None = Field(
        default=None,
        description="Plans for the race of this plan (GET /plans); the current race's when omitted",
    )
    start_km: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description="Defaults to the latest plan's start, else 0"
    )
    start_time: AwareDatetime | None = Field(
        default=None, description="Defaults to the latest plan's start, else the next 08:00 race time"
    )


class ScenarioPlanOut(PlanResponseOut):
    scenario_index: int


class ScenariosOut(BaseModel):
    plans: list[ScenarioPlanOut]
