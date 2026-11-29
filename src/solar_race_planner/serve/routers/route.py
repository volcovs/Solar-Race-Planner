"""Route endpoints."""

from typing import Annotated

from fastapi import APIRouter, Query

from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata
from solar_race_planner.serve.schemas.route import RouteResponse

router = APIRouter(prefix="/route", tags=["Route"])


@router.get(
    "",
    response_model=RouteResponse,
    summary="Get route geometry and segment attributes",
    description="Returns 100 m segments between Darwin and Adelaide with grade, heading and limits.",
)
def get_route(
    start_km: Annotated[float, Query(ge=0.0, le=3026.9, description="Start distance marker in km")] = 0.0,
    end_km: Annotated[
        float | None, Query(ge=0.0, le=3026.9, description="Optional end distance marker in km")
    ] = None,
) -> RouteResponse:
    """Stub returning route skeleton structure."""
    actual_end_km = end_km if end_km is not None else 3026.9
    return RouteResponse(
        total_segments=0,
        start_km=start_km,
        end_km=actual_end_km,
        segments=[],
        provenance=ProvenanceMetadata(
            dataset_id="osm_darwin_adelaide_100m_v1",
            notes="Skeleton stub. Real database data connected in SCRUM-39.",
        ),
    )
