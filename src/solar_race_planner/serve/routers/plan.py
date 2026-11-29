"""Race plan endpoints."""

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException

from solar_race_planner.serve.schemas.plan import PlanDetailOut, PlanRunRequest, PlanSummaryOut
from solar_race_planner.serve.schemas.provenance import ProvenanceMetadata

router = APIRouter(prefix="/plan", tags=["Plans"])


@router.get(
    "/latest",
    response_model=PlanDetailOut,
    summary="Get latest generated race plan",
    description="Returns the most recently computed speed recommendation and battery SoC profile.",
)
def get_latest_plan() -> PlanDetailOut:
    """Stub returning latest race plan skeleton."""
    return PlanDetailOut(
        id="plan-latest-skeleton",
        created_at=datetime.now(UTC),
        car_profile_hash="reference-car-default",
        start_km=0.0,
        start_time=datetime.now(UTC),
        start_soc=1.0,
        status="completed",
        safe_under_p10=True,
        total_time_hours=36.0,
        provenance=ProvenanceMetadata(
            model_name="walking_skeleton_v1",
            notes="Skeleton stub. Real optimizer connected in SCRUM-39 & SCRUM-40.",
        ),
        segments=[],
    )


@router.get(
    "/{plan_id}",
    response_model=PlanDetailOut,
    summary="Get plan by ID",
)
def get_plan_by_id(plan_id: str) -> PlanDetailOut:
    """Stub returning plan by ID."""
    if plan_id != "plan-latest-skeleton":
        raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found")
    return get_latest_plan()


@router.post(
    "/run",
    response_model=PlanSummaryOut,
    status_code=202,
    summary="Trigger speed plan optimization job",
)
def run_plan(request: PlanRunRequest) -> PlanSummaryOut:
    """Stub accepting a plan calculation request."""
    return PlanSummaryOut(
        id="job-skeleton-queued",
        created_at=datetime.now(UTC),
        car_profile_hash=request.car_profile_name,
        start_km=request.start_km,
        start_time=request.start_time,
        start_soc=request.start_soc,
        status="computing",
        safe_under_p10=True,
        provenance=ProvenanceMetadata(notes="Queued computation stub."),
    )
