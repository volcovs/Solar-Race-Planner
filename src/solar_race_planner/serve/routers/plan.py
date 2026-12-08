"""Race plan endpoints."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from solar_race_planner.serve.schemas.plan import PlanDetailOut
from solar_race_planner.storage import access
from solar_race_planner.storage.db import get_db

router = APIRouter(prefix="/plan", tags=["Plans"])


@router.get(
    "/latest",
    response_model=PlanDetailOut,
    summary="Get latest generated race plan",
    description="Returns the most recently computed speed recommendation and battery SoC profile.",
)
def get_latest_plan(db: Session = Depends(get_db)) -> PlanDetailOut:
    """Return the latest plan from the database."""
    plan = access.get_latest_plan(db)
    if plan is None:
        raise HTTPException(status_code=404, detail="No plan found in the database yet.")
    return PlanDetailOut.model_validate(plan)


@router.get(
    "/{plan_id}",
    response_model=PlanDetailOut,
    summary="Get plan by ID",
)
def get_plan_by_id(plan_id: str, db: Session = Depends(get_db)) -> PlanDetailOut:
    """Return a specific plan by its UUID."""
    plan = access.get_plan(db, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found")
    return PlanDetailOut.model_validate(plan)
