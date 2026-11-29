"""Weather forecast endpoints."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query

from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata
from solar_race_planner.serve.schemas.weather import WeatherResponse

router = APIRouter(prefix="/forecast", tags=["Weather"])


@router.get(
    "",
    response_model=WeatherResponse,
    summary="Get weather forecast along the route",
    description="Returns solar irradiance, wind and temperature interpolated along the route corridor.",
)
def get_forecast(
    km: Annotated[float | None, Query(description="Filter by distance marker")] = None,
    valid_time: Annotated[datetime | None, Query(description="Target arrival time")] = None,
) -> WeatherResponse:
    """Stub returning weather forecast skeleton structure."""
    return WeatherResponse(
        points_count=0,
        forecasts=[],
        provenance=ProvenanceMetadata(
            model_name="open-meteo-ensemble",
            notes="Skeleton stub. Real database data connected in SCRUM-39.",
        ),
    )
