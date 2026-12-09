"""Live telemetry input and output schemas."""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata


def _normalize_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


class TelemetryIn(BaseModel):
    """Incoming live telemetry payload from HTTP POST or CSV-drop ingestion."""

    timestamp: datetime = Field(..., description="ISO 8601 observation timestamp (UTC)")
    km: float | None = Field(default=None, ge=0.0, description="Distance along route in km")
    lat: float | None = Field(default=None, ge=-90.0, le=90.0, description="WGS84 latitude")
    lon: float | None = Field(default=None, ge=-180.0, le=180.0, description="WGS84 longitude")
    soc: float = Field(..., ge=0.0, le=1.0, description="Battery state of charge (0.0 to 1.0)")
    array_power_w: float = Field(..., ge=0.0, description="Measured solar array power in Watts")
    speed_kmh: float | None = Field(default=None, ge=0.0, description="Optional vehicle speed in km/h")
    motor_power_w: float | None = Field(
        default=None, ge=0.0, description="Optional motor power draw in Watts"
    )

    @field_validator("timestamp")
    @classmethod
    def _ensure_utc(cls, value: datetime) -> datetime:
        return _normalize_utc(value)

    @model_validator(mode="after")
    def _validate_position(self) -> "TelemetryIn":
        if (self.lat is None) != (self.lon is None):
            raise ValueError("Both 'lat' and 'lon' must be provided together.")
        if self.km is None and self.lat is None:
            raise ValueError("Provide either 'km' or GPS coordinates ('lat' and 'lon').")
        return self

    def to_storage_dict(self) -> dict[str, object]:
        """Convert validated input fields into TelemetryReading ORM column names."""
        return {
            "recorded_at": self.timestamp,
            "km": self.km,
            "latitude": self.lat,
            "longitude": self.lon,
            "battery_soc": self.soc,
            "array_power_w": self.array_power_w,
            "speed_kmh": self.speed_kmh,
            "motor_power_w": self.motor_power_w,
        }


class TelemetryReadingOut(BaseModel):
    """Persisted telemetry reading returned by the API."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    recorded_at: datetime
    km: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    battery_soc: float
    array_power_w: float
    speed_kmh: float | None = None
    motor_power_w: float | None = None

    @field_validator("recorded_at")
    @classmethod
    def _ensure_utc(cls, value: datetime) -> datetime:
        return _normalize_utc(value)


class TelemetryResponse(BaseModel):
    """Telemetry API response with provenance metadata."""

    reading: TelemetryReadingOut
    provenance: ProvenanceMetadata
