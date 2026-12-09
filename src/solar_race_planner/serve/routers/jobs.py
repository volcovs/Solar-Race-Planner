"""Polling for background jobs."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from solar_race_planner.serve.job_runner import PROCESS_STARTED_AT
from solar_race_planner.serve.schemas.strategy import JobStatusOut
from solar_race_planner.storage import access
from solar_race_planner.storage.db import get_db

router = APIRouter(prefix="/jobs", tags=["Jobs"])


@router.get(
    "/{job_id}",
    response_model=JobStatusOut,
    summary="Get a background job's status and result",
    description=(
        "`queued` and `running` have no result yet; `completed` carries the plan (and `plan_id`); "
        "`failed` carries a short message. Jobs are stored in the database, so a finished job outlives "
        "a restart; one cut off by a restart reads as `failed`."
    ),
    responses={404: {"description": "No job with this id"}},
)
def get_job(job_id: str, db: Session = Depends(get_db)) -> JobStatusOut:
    job = access.get_job(db, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    job = access.fail_job_if_interrupted(db, job, PROCESS_STARTED_AT)
    return JobStatusOut(
        job_id=job.id,
        kind=job.kind,
        status=job.status,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        plan_id=job.plan_id,
        result=job.result if job.status == "completed" else None,
        error=job.error if job.status == "failed" else None,
    )
