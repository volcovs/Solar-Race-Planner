"""Speed and energy plan schemas."""

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from solar_race_planner.model.car import CarConfig
from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata


class PlanSegmentOut(BaseModel):
    """Recommended target speed and battery state for a segment."""

    model_config = ConfigDict(from_attributes=True)

    segment_index: int
    km: float
    target_speed_kmh: float
    arrival_time: datetime
    soc_p50: float = Field(description="Estimated battery SoC under P50 weather (0.0 to 1.0)")
    soc_p10: float = Field(description="Estimated battery SoC under P10 weather (0.0 to 1.0)")
    soc_p90: float = Field(description="Estimated battery SoC under P90 weather (0.0 to 1.0)")
    solar_power_w: float = 0.0
    motor_power_w: float = 0.0


class PlanSummaryOut(BaseModel):
    """Summary of a calculated race plan."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    created_at: datetime
    car_profile_hash: str
    start_km: float
    start_time: datetime
    start_soc: float
    status: str
    safe_under_p10: bool
    total_time_hours: float | None = None
    finish_eta: datetime | None = None
    provenance: ProvenanceMetadata


class PlanDetailOut(PlanSummaryOut):
    """Detailed plan including all segment speed recommendations."""

    segments: list[PlanSegmentOut] = []


class PlanRunRequest(BaseModel):
    """Request payload to trigger a new plan computation."""

    car_profile_name: str = Field(default="reference-car", description="Car profile config name")
    start_km: float = Field(default=0.0, ge=0.0, le=3026.9, description="Current position in km")
    start_time: AwareDatetime = Field(description="Race or segment start time, ISO 8601 with a zone")
    start_soc: float = Field(default=1.0, ge=0.0, le=1.0, description="Initial battery State of Charge")
    target_p_band: Literal["P10", "P50", "P90"] = Field(
        default="P50", description="Forecast band the speeds are planned on (P10, P50, P90)"
    )
    car: CarConfig | None = Field(
        default=None, description="Car profile; replaces car_profile_name when given"
    )

    @field_validator("target_p_band", mode="before")
    @classmethod
    def _upper_band(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value
