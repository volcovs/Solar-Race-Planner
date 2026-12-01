from pydantic import BaseModel, ConfigDict, Field

from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata


class RouteSegmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    segment_index: int = Field(..., description="Index from 0 to ~30.000")
    km: float = Field(..., description="Distance in km from Darwin start line")
    latitude: float = Field(..., description="WGS84 latitude")
    longitude: float = Field(..., description="WGS84 longitude")
    elevation_m: float = Field(default=0.0, description="Elevation above sea level in meters")
    slope_pct: float = Field(default=0.0, description="Inclinde grade percentage")
    heading_deg: float = Field(default=0.0, description="Road bearing in degrees(0-360)")
    speed_limit_kmh: float = Field(default=110.0, description="Speed limit in km/h")
    roughness_z0: float = Field(default=0.03, description="Surface roughtness length in meters")
    is_control_stop: bool = Field(default=False, description="True if mandatory 30-min control stop")
    control_stop_name: str | None = Field(default=None, description="Name of the control stop, if any")


class RouteResponse(BaseModel):
    total_segments: int = Field(..., description="Total number of segments in this response")
    start_km: float = Field(..., description="Start distance marker(km)")
    end_km: float = Field(..., description="End distance marker(km)")
    segments: list[RouteSegmentOut] = Field(..., description="List of 100m route segments")
    provenance: ProvenanceMetadata = Field(..., description="Traceability metadata")
