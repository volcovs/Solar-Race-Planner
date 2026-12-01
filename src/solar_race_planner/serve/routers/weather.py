"""Weather forecast endpoints."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata
from solar_race_planner.serve.schemas.weather import WeatherResponse
from solar_race_planner.storage import access
from solar_race_planner.storage.db import get_db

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
    db: Session = Depends(get_db),
) -> WeatherResponse:
    """Return weather forecasts from the database."""
    if km is not None:
        forecast = access.get_forecast_at_km(db, km=km, target_time=valid_time)
        forecasts = [forecast] if forecast else []
    else:
        forecasts = list(access.get_forecasts(db, target_time=valid_time))
    return WeatherResponse(
        points_count=len(forecasts),
        forecasts=forecasts,
        provenance=ProvenanceMetadata(
            model_name="open-meteo-ensemble",
        ),
    )
