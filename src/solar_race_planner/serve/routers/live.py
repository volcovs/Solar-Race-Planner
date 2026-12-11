"""The web app's read endpoints: route GeoJSON, latest plan and the forecast along it (SCRUM-39).

Served at the root, where frontend/src/lib/api.ts calls them. Each response is built once per
data version and kept in serve.cache, so a repeat request costs one small version query.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from solar_race_planner.model.planner import RaceRules
from solar_race_planner.serve import views
from solar_race_planner.serve.cache import cached_response, responses
from solar_race_planner.serve.job_runner import reference_car
from solar_race_planner.storage import access
from solar_race_planner.storage.db import get_db

router = APIRouter(tags=["Web app"])

PlanIdQuery = Annotated[
    str | None, Query(description="A plan from GET /plans; the current race when omitted")
]

GEOJSON = "application/geo+json"


@router.get(
    "/route",
    summary="Route for the map, as GeoJSON",
    description=(
        "A FeatureCollection: the route line (`kind: route`, simplified), the start, control stops "
        "and finish as points, and one `kind: segment` line per km with that km's road attributes "
        "(mean elevation and slope, heading, lowest speed limit). For 100 m detail use /route/segments."
    ),
    response_class=Response,
    responses={200: {"content": {GEOJSON: {}}}, 304: {"description": "Not modified"}},
)
def get_route_geojson(request: Request, db: Session = Depends(get_db)) -> Response:
    version = access.route_version(db)
    if not version[0]:
        raise HTTPException(status_code=404, detail="No route in the database yet.")

    def build() -> dict:
        return views.route_geojson(access.get_route_segments(db), RaceRules.from_yaml())

    return cached_response(request, responses.get("route", version, build), GEOJSON)


@router.get(
    "/route/segments",
    summary="Full-resolution route segments for a km window, as GeoJSON",
    description=f"Every 100 m segment from `start_km` to `end_km`, at most {views.MAX_DETAIL_SPAN_KM:g} km.",
    response_class=Response,
    responses={200: {"content": {GEOJSON: {}}}, 304: {"description": "Not modified"}},
)
def get_route_segments_geojson(
    request: Request,
    start_km: Annotated[float, Query(ge=0.0, description="Window start, km from the start line")],
    end_km: Annotated[float, Query(ge=0.0, description="Window end, km from the start line")],
    db: Session = Depends(get_db),
) -> Response:
    if end_km <= start_km:
        raise HTTPException(status_code=422, detail="end_km must be after start_km.")
    if end_km - start_km > views.MAX_DETAIL_SPAN_KM:
        raise HTTPException(
            status_code=422, detail=f"At most {views.MAX_DETAIL_SPAN_KM:g} km at full resolution."
        )
    version = (access.route_version(db), start_km, end_km)

    def build() -> dict:
        return views.route_segments_geojson(access.get_route_segments(db, start_km, end_km))

    return cached_response(request, responses.get(f"route:{start_km}:{end_km}", version, build), GEOJSON)


@router.get(
    "/plan",
    summary="Latest plan, as the web app reads it",
    description="One array per quantity, ordered by km (PlanResponse in frontend/src/lib/plan.ts).",
    response_class=Response,
    responses={304: {"description": "Not modified"}, 404: {"description": "No plan yet"}},
)
def get_latest_plan(request: Request, plan_id: PlanIdQuery = None, db: Session = Depends(get_db)) -> Response:
    plan = _selected(db, plan_id)
    return cached_response(request, responses.get("plan", plan.id, lambda: _plan_or_404(db, plan.id)))


@router.get(
    "/plans",
    summary="The races there are plans for, for the race-date picker",
    description=(
        "The newest plan of each race start, latest start first. `archived`: a past race planned on "
        "the forecasts issued for it (`ingest.archived_forecast`); GET /plan shows the current race "
        "unless asked for one of these by `plan_id`."
    ),
)
def get_race_plans(db: Session = Depends(get_db)) -> list[dict]:
    return [
        {
            "plan_id": plan.id,
            "start_time": _utc_iso(plan.start_time),
            "finish_eta": _utc_iso(plan.finish_eta) if plan.finish_eta else None,
            "archived": access.is_archived(plan),
            "timezone": views.TIMEZONE,
        }
        for plan in access.race_plans(db)
    ]


@router.get(
    "/forecast/status",
    summary="How old the forecast being served is",
    description=(
        "When the newest stored forecast was issued (its model run) and its age in hours, with or "
        "without a plan, so the web app can show a banner when it is stale (WX-07). Both are null "
        "before the first forecast. The refresh (`ingest.forecast_refresh`) keeps the last good one "
        "when a fetch fails."
    ),
)
def get_forecast_status(db: Session = Depends(get_db)) -> dict:
    issued_at = access.latest_forecast_issue(db)
    if issued_at is None:
        return {"issue_time_utc": None, "age_hours": None}
    age_hours = (datetime.now(UTC) - issued_at).total_seconds() / 3600
    return {"issue_time_utc": issued_at.isoformat().replace("+00:00", "Z"), "age_hours": round(age_hours, 2)}


@router.get(
    "/forecast",
    summary="Latest forecast along the route at the planned arrival times",
    description=(
        "The forecast issue the plan was made on, sampled at each km of the plan (the current one, or "
        "`plan_id`) at the time the plan is there: P50 irradiance and headwind (+ against the car)."
    ),
    response_class=Response,
    responses={304: {"description": "Not modified"}, 404: {"description": "No plan or forecast yet"}},
)
def get_forecast_along_route(
    request: Request, plan_id: PlanIdQuery = None, db: Session = Depends(get_db)
) -> Response:
    plan = _selected(db, plan_id, missing="No plan yet: the forecast is shown at planned times.")
    plan_id = plan.id
    issued_at = access.plan_forecast_issue(db, plan)  # the issue it was made on: an archived race's own
    if issued_at is None:
        raise HTTPException(status_code=404, detail="No forecast in the database yet.")
    version = (plan_id, access.forecast_version(db), access.route_version(db))

    def build() -> dict:
        return views.forecast_response(
            access.get_route_segments(db),
            access.get_forecasts_issued_at(db, issued_at),
            _plan_or_404(db, plan_id),
            issued_at,
        )

    return cached_response(request, responses.get("forecast", version, build))


def _selected(db: Session, plan_id: str | None, missing: str = "No plan in the database yet."):
    plan = access.select_plan(db, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"No plan {plan_id}." if plan_id else missing)
    return plan


def _utc_iso(dt: datetime) -> str:
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt.isoformat().replace("+00:00", "Z")


def _plan_or_404(db: Session, plan_id: str) -> dict:
    plan = views.latest_plan_response(db, plan_id, min_soc=reference_car().battery.min_soc)
    if plan is None:
        raise HTTPException(status_code=404, detail="The latest plan has no segments.")
    return plan
