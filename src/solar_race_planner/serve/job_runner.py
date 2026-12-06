"""Runs plan jobs in the background and turns API requests into planner inputs.

Jobs live in the `jobs` table, not in memory: a job is stored (`queued`) before its work starts, and its
result is stored with it, so a finished job survives a restart. A job cut off by a restart is reported
as failed the next time it is polled (see `access.fail_job_if_interrupted`).

The work runs in-process (FastAPI background task, in a worker thread). To move it to a separate worker
(RQ, Celery), enqueue `run_plan_job(job_id)` there instead; the table and the endpoints stay the same.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from solar_race_planner import __version__
from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.planner import (
    TIMEZONE,
    PlanInputs,
    PlannerInputError,
    PlanResult,
    car_profile_hash,
    load_planning_data,
    plan_race,
)
from solar_race_planner.serve.cache import responses
from solar_race_planner.serve.schemas.plan import PlanRunRequest
from solar_race_planner.storage import access

logger = logging.getLogger(__name__)

PROCESS_STARTED_AT = datetime.now(UTC)
JOB_FAILED_MESSAGE = "Optimisation failed. Please try again."

SessionFactory = Callable[[], Session]


@cache
def reference_car() -> CarConfig:
    return CarConfig.from_yaml()


def resolve_car(car: CarConfig | None, profile_name: str | None = None) -> CarConfig:
    """The car sent with the request, else the named profile (only the reference car is built in)."""
    if car is not None:
        return car
    reference = reference_car()
    if profile_name not in (None, reference.name):
        raise PlannerInputError(f"Unknown car profile '{profile_name}'. Send the profile as 'car'.")
    return reference


def run_request_inputs(request: PlanRunRequest) -> PlanInputs:
    return PlanInputs(
        start_km=request.start_km,
        start_time=request.start_time,
        start_soc=request.start_soc,
        car=resolve_car(request.car, request.car_profile_name),
        weather=request.target_p_band.lower(),
    )


def next_race_morning(now: datetime | None = None) -> datetime:
    """The next 08:00 on the race clock: the default start for what-ifs when there's no plan yet."""
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo(TIMEZONE))
    morning = local.replace(hour=8, minute=0, second=0, microsecond=0)
    if morning <= local:
        morning += timedelta(days=1)
    return morning.astimezone(UTC)


def plan_rows(result: PlanResult) -> tuple[dict, list[dict]]:
    """A result as rows for `plans` and `plan_segments`."""
    inputs = result.inputs
    plan = {
        "car_profile_hash": car_profile_hash(inputs.car),
        "start_km": inputs.start_km,
        "start_time": inputs.start_time,
        "start_soc": inputs.start_soc,
        "status": "completed",
        "safe_under_p10": result.safe_under_p10,
        "total_time_hours": result.total_time_hours,
        "finish_eta": result.finish_eta,
        "provenance": {**result.provenance, "code_version": __version__},
    }
    segments = [
        {
            "segment_index": i,
            "km": result.km[i],
            "target_speed_kmh": result.speed_kmh[i],
            "arrival_time": result.time_utc[i],
            "soc_p50": result.soc["p50"][i],
            "soc_p10": result.soc["p10"][i],
            "soc_p90": result.soc["p90"][i],
            "solar_power_w": result.solar_power_w[i],
            "motor_power_w": result.motor_power_w[i],
        }
        for i in range(len(result.km))
    ]
    return plan, segments


def run_plan_job(job_id: str, session_factory: SessionFactory) -> None:
    """Run one stored plan job with its own session: plan, store the plan, store the result on the job."""
    with session_factory() as session:
        job = access.mark_job_running(session, job_id)
        if job is None:
            logger.warning("Plan job %s vanished before it started.", job_id)
            return
        try:
            request = PlanRunRequest.model_validate(job.request)
            inputs = run_request_inputs(request)
            data = load_planning_data(session, inputs.start_time)
            result = plan_race(data, inputs)
            plan_data, segments = plan_rows(result)
            plan = access.save_plan(session, plan_data, segments)
            payload = result.to_response(plan_id=plan.id, created_at=plan.created_at)
            access.complete_job(session, job_id, result=payload, plan_id=plan.id)
            responses.clear()  # GET /plan and /forecast now answer with this plan
        except PlannerInputError as exc:
            session.rollback()
            access.fail_job(session, job_id, str(exc))
        except Exception:
            logger.exception("Plan job %s failed.", job_id)
            session.rollback()
            access.fail_job(session, job_id, JOB_FAILED_MESSAGE)
