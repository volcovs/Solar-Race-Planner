from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata


class WeatherPointOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    issued_at: datetime = Field(..., description="Time when weather data was generated")
    valid_time: datetime
    km: float
    ghi_w_m2: float = Field(description="Gloabl Horizontal Irradiance (W/m2)")
    dni_w_m2: float = Field(description="Direct Normal Irradiance (W/m2)")
    dhi_w_m2: float = Field(description="Diffuse Horizontal Irradiance (W/m2)")
    wind_speed_ms: float = Field(description="Wind speed (m/s)")
    wind_dir_deg: float = Field(description="Wind direction in degrees")
    temp_c: float = Field(description="Ambient temperature in Celsius")
    ghi_p10: float = Field(description="Pessimistic GHI percentile (P10)")
    ghi_p50: float = Field(description="Median GHI percentile (P50)")
    ghi_p90: float = Field(description="Optimistic GHI percentile (P90)")
    source: str = Field(default="open-meteo")


class WeatherResponse(BaseModel):
    points_count: int
    forecasts: list[WeatherPointOut]
    provenance: ProvenanceMetadata
