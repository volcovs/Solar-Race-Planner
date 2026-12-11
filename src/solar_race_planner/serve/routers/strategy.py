"""Starting plan optimisations, re-planning from live state and comparing what-if scenarios."""

from datetime import UTC

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session, sessionmaker

from solar_race_planner.model.planner import PlanInputs, PlannerInputError, load_planning_data, plan_race
from solar_race_planner.serve.job_runner import (
    next_race_morning,
    resolve_car,
    run_plan_job,
    run_request_inputs,
)
from solar_race_planner.serve.schemas.plan import PlanRunRequest
from solar_race_planner.serve.schemas.strategy import (
    JobAcceptedOut,
    PlanResponseOut,
    ReplanRequest,
    ScenarioRequest,
    ScenariosOut,
)
from solar_race_planner.storage import access
from solar_race_planner.storage.db import get_db

router = APIRouter(tags=["Plans"])


@router.post(
    "/plan/run",
    response_model=JobAcceptedOut,
    status_code=202,
    summary="Start a plan optimisation in the background",
    description=(
        "Stores a job and returns at once. Poll `status_url` (GET /jobs/{job_id}) until it is "
        "`completed` (the plan is in `result` and stored under `plan_id`) or `failed`."
    ),
)
def run_plan(
    request: PlanRunRequest, background: BackgroundTasks, db: Session = Depends(get_db)
) -> JobAcceptedOut:
    try:
        run_request_inputs(request)  # reject a bad car profile now, not in the background
    except PlannerInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    job = access.create_job(db, kind="plan", request=request.model_dump(mode="json"))
    # The worker gets its own sessions on the same database; the request's session closes with it.
    background.add_task(run_plan_job, job.id, sessionmaker(bind=db.get_bind()))
    return JobAcceptedOut(
        job_id=job.id,
        kind=job.kind,
        status=job.status,
        created_at=job.created_at,
        status_url=f"/jobs/{job.id}",
    )


@router.post(
    "/replan",
    response_model=PlanResponseOut,
    summary="Re-plan from the car's live position, time and battery",
    description=(
        "Plans from `km`, `time_utc` and `soc` to the finish and returns the plan directly (it takes "
        "seconds: the optimiser does a fixed number of passes). It is not stored, so the latest "
        "stored plan stays there to compare with."
    ),
)
def replan(request: ReplanRequest, db: Session = Depends(get_db)) -> dict:
    latest = access.select_plan(db, request.plan_id)  # its start is the race's: days are numbered from it
    race_start = latest.start_time if latest else None
    if race_start is not None and race_start.tzinfo is None:  # SQLite drops the zone; stored times are UTC
        race_start = race_start.replace(tzinfo=UTC)
    try:
        inputs = PlanInputs(
            start_km=request.km,
            start_time=request.time_utc,
            start_soc=request.soc,
            car=resolve_car(request.car),
            weather=request.weather,
            race_start=race_start,
        )
        data = load_planning_data(db, inputs.start_time)
        return plan_race(data, inputs).to_response()
    except PlannerInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/scenarios",
    response_model=ScenariosOut,
    summary="Compare up to three what-if scenarios side by side",
    description=(
        "Plans each variant (start SoC, cloud timing, forecast band, drag, strategy) from the same start "
        "and returns them in request order. More than three variants are rejected with 422."
    ),
)
def compare_scenarios(request: ScenarioRequest, db: Session = Depends(get_db)) -> dict:
    latest = access.select_plan(db, request.plan_id)
    start_km = request.start_km if request.start_km is not None else (latest.start_km if latest else 0.0)
    start_time = request.start_time or (latest.start_time if latest else None) or next_race_morning()
    if start_time.tzinfo is None:  # SQLite drops the zone; stored times are UTC
        start_time = start_time.replace(tzinfo=UTC)
    try:
        car = resolve_car(request.car)
        data = load_planning_data(db, start_time)
        plans = []
        for index, variant in enumerate(request.scenarios):
            inputs = PlanInputs(
                start_km=start_km,
                start_time=start_time,
                start_soc=variant.start_soc,
                car=car,
                weather=variant.weather,
                weather_shift_h=variant.weather_shift_h,
                cda_factor=variant.cda_factor,
                strategy=variant.strategy,
            )
            plans.append({"scenario_index": index, **plan_race(data, inputs).to_response()})
    except PlannerInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"plans": plans}
