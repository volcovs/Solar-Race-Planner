"""Data access functions for queries and mutations."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import desc, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from solar_race_planner.storage.models import (
    BacktestResult,
    Job,
    Plan,
    PlanSegment,
    RouteSegment,
    TelemetryReading,
    WeatherForecast,
)

_ROUTE_SEGMENT_DEFAULTS: dict[str, object] = {
    "elevation_m": 0.0,
    "slope_pct": 0.0,
    "heading_deg": 0.0,
    "speed_limit_kmh": 110.0,
    "roughness_z0": 0.03,
    "is_control_stop": False,
    "control_stop_name": None,
}
_ROUTE_UPSERT_BATCH_SIZE = 500


def _as_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC (SQLite strips tzinfo on read)."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def insert_route_segments(session: Session, segments: list[dict]) -> int:
    """Bulk insert or update (upsert) route segments keyed on segment_index."""
    if not segments:
        return 0

    include_geom = any("geom" in s for s in segments)
    rows: list[dict] = []
    for seg in segments:
        row = {
            "segment_index": seg["segment_index"],
            "km": seg["km"],
            "latitude": seg["latitude"],
            "longitude": seg["longitude"],
            **{k: seg.get(k, default) for k, default in _ROUTE_SEGMENT_DEFAULTS.items()},
        }
        if include_geom:
            row["geom"] = seg.get("geom")
        rows.append(row)

    dialect = session.bind.dialect.name if session.bind is not None else ""
    insert_fn = pg_insert if dialect == "postgresql" else sqlite_insert if dialect == "sqlite" else None

    if insert_fn is not None:
        update_cols = [c for c in rows[0] if c != "segment_index"]
        for i in range(0, len(rows), _ROUTE_UPSERT_BATCH_SIZE):
            batch = rows[i : i + _ROUTE_UPSERT_BATCH_SIZE]
            stmt = insert_fn(RouteSegment).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=["segment_index"],
                set_={col: getattr(stmt.excluded, col) for col in update_cols},
            )
            session.execute(stmt)
    else:
        for row in rows:
            existing = session.execute(
                select(RouteSegment).where(RouteSegment.segment_index == row["segment_index"])
            ).scalar_one_or_none()
            if existing is None:
                session.add(RouteSegment(**row))
            else:
                for col, val in row.items():
                    setattr(existing, col, val)

    session.commit()
    return len(rows)


def _columns(model, *leave_out: str) -> list:
    return [column for column in model.__table__.c if column.name not in leave_out]


def get_route_segments(
    session: Session, start_km: float = 0.0, end_km: float | None = None
) -> Sequence[RouteSegment]:
    """Route segments ordered by km, read-only: rows with RouteSegment's columns as attributes.

    Plain rows, not ORM objects, and without the geometry: the whole route is 30,000 segments,
    which as ORM objects took about 60 MB of a small API container's memory per request.
    """
    stmt = select(*_columns(RouteSegment, "geom")).where(RouteSegment.km >= start_km)
    if end_km is not None:
        stmt = stmt.where(RouteSegment.km <= end_km)
    stmt = stmt.order_by(RouteSegment.km.asc())
    return session.execute(stmt).all()


def insert_weather_forecasts(session: Session, forecasts: list[dict]) -> int:
    """Insert forecasts data points."""
    models = [WeatherForecast(**f) for f in forecasts]
    session.add_all(models)
    session.commit()
    return len(models)


def get_forecast_at_km(
    session: Session, km: float, target_time: datetime | None = None
) -> WeatherForecast | None:
    """Get the closest forecast point to `km` (within ±1 km) and `target_time`."""
    stmt = select(WeatherForecast).where(WeatherForecast.km >= km - 1.0, WeatherForecast.km <= km + 1.0)
    candidates = session.execute(stmt).scalars().all()
    if not candidates:
        return None

    if target_time is not None:
        target_utc = _as_utc(target_time)
        return min(
            candidates,
            key=lambda f: (
                abs(f.km - km),
                abs((_as_utc(f.valid_time) - target_utc).total_seconds()),
                -_as_utc(f.issued_at).timestamp(),
            ),
        )

    return min(
        candidates,
        key=lambda f: (
            abs(f.km - km),
            -_as_utc(f.issued_at).timestamp(),
            _as_utc(f.valid_time).timestamp(),
        ),
    )


def get_forecasts(
    session: Session, target_time: datetime | None = None, limit: int = 500
) -> Sequence[WeatherForecast]:
    """Retrieve weather forecasts ordered by km (filtered near target_time if given)."""
    stmt = select(WeatherForecast)
    if target_time is not None:
        stmt = stmt.where(WeatherForecast.valid_time >= _as_utc(target_time))
    stmt = stmt.order_by(WeatherForecast.km.asc(), WeatherForecast.valid_time.asc()).limit(limit)
    return session.execute(stmt).scalars().all()


def get_forecasts_between(session: Session, start: datetime, end: datetime) -> Sequence[WeatherForecast]:
    """All forecast points valid between `start` and `end` (UTC), for planning over that window."""
    stmt = (
        select(*_columns(WeatherForecast))
        .where(WeatherForecast.valid_time >= _as_utc(start), WeatherForecast.valid_time <= _as_utc(end))
        .order_by(WeatherForecast.km.asc(), WeatherForecast.valid_time.asc())
    )
    return session.execute(stmt).all()  # read-only rows, as in get_route_segments


def save_plan(session: Session, plan_data: dict, segments_data: list[dict]) -> Plan:
    """Save a generated plan and its segments."""
    plan = Plan(**plan_data)
    session.add(plan)
    session.flush()

    for seg in segments_data:
        seg_model = PlanSegment(plan_id=plan.id, **seg)
        session.add(seg_model)

    session.commit()
    session.refresh(plan)
    return plan


def get_plan(session: Session, plan_id: str) -> Plan | None:
    """Retrieve a plan by its UUID."""
    stmt = select(Plan).where(Plan.id == plan_id)
    return session.execute(stmt).scalars().first()


def get_latest_plan(session: Session) -> Plan | None:
    """The current plan (see `current_plan`): an archived race's plan never replaces it."""
    return current_plan(session)


def save_backtest_result(session: Session, backtest_data: dict) -> BacktestResult:
    """Save a backtest simulation result."""
    result = BacktestResult(**backtest_data)
    session.add(result)
    session.commit()
    session.refresh(result)
    return result


def _resolve_telemetry_position(session: Session, data: dict) -> None:
    """Fill missing km from (latitude, longitude) or vice versa using indexed SQL lookups."""
    km = data.get("km")
    lat = data.get("latitude")
    lon = data.get("longitude")

    if km is None and lat is not None and lon is not None:
        dialect = session.bind.dialect.name if session.bind is not None else ""
        if dialect == "postgresql":
            nearest_km = session.execute(
                select(RouteSegment.km)
                .where(RouteSegment.geom.is_not(None))
                .order_by(RouteSegment.geom.op("<->")(func.ST_SetSRID(func.ST_MakePoint(lon, lat), 4326)))
                .limit(1)
            ).scalar_one_or_none()
            if nearest_km is not None:
                data["km"] = nearest_km
                return

        dist_sq = (RouteSegment.latitude - lat) * (RouteSegment.latitude - lat) + (
            RouteSegment.longitude - lon
        ) * (RouteSegment.longitude - lon)
        nearest_km = session.execute(
            select(RouteSegment.km)
            .where(
                RouteSegment.latitude.between(lat - 0.1, lat + 0.1),
                RouteSegment.longitude.between(lon - 0.1, lon + 0.1),
            )
            .order_by(dist_sq)
            .limit(1)
        ).scalar_one_or_none()
        if nearest_km is None:
            nearest_km = session.execute(
                select(RouteSegment.km).order_by(dist_sq).limit(1)
            ).scalar_one_or_none()
        if nearest_km is not None:
            data["km"] = nearest_km
    elif km is not None and (lat is None or lon is None):
        upper = session.execute(
            select(RouteSegment.km, RouteSegment.latitude, RouteSegment.longitude)
            .where(RouteSegment.km >= km)
            .order_by(RouteSegment.km.asc())
            .limit(1)
        ).first()
        lower = session.execute(
            select(RouteSegment.km, RouteSegment.latitude, RouteSegment.longitude)
            .where(RouteSegment.km < km)
            .order_by(RouteSegment.km.desc())
            .limit(1)
        ).first()
        candidates = [c for c in (upper, lower) if c is not None]
        if candidates:
            nearest = min(candidates, key=lambda r: abs(r.km - km))
            if lat is None:
                data["latitude"] = nearest.latitude
            if lon is None:
                data["longitude"] = nearest.longitude


def save_telemetry_reading(session: Session, reading_data: dict) -> TelemetryReading:
    """Save an incoming telemetry reading, normalizing timestamps to UTC."""
    data = dict(reading_data)
    recorded_at = data.get("recorded_at")
    if isinstance(recorded_at, datetime):
        data["recorded_at"] = _as_utc(recorded_at)
    _resolve_telemetry_position(session, data)
    reading = TelemetryReading(**data)
    session.add(reading)
    session.commit()
    session.refresh(reading)
    return reading


def create_job(session: Session, kind: str, request: dict) -> Job:
    job = Job(kind=kind, status="queued", request=request)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def mark_job_running(session: Session, job_id: str) -> Job | None:
    job = get_job(session, job_id)
    if job is None:
        return None
    job.status = "running"
    job.started_at = datetime.now(UTC)
    job.error = None
    session.commit()
    session.refresh(job)
    return job


def complete_job(session: Session, job_id: str, result: dict, plan_id: str | None = None) -> Job | None:
    job = get_job(session, job_id)
    if job is None:
        return None
    job.status = "completed"
    job.result = result
    job.plan_id = plan_id
    job.completed_at = datetime.now(UTC)
    session.commit()
    session.refresh(job)
    return job


def fail_job(session: Session, job_id: str, error: str) -> Job | None:
    job = get_job(session, job_id)
    if job is None:
        return None

    job.status = "failed"
    job.error = error[:1000]
    job.completed_at = datetime.now(UTC)
    session.commit()
    session.refresh(job)
    return job


def get_job(session: Session, job_id: str) -> Job | None:
    stmt = select(Job).where(Job.id == job_id)
    return session.execute(stmt).scalars().first()


def fail_job_if_interrupted(session: Session, job: Job, process_started_at: datetime) -> Job:
    """A job still queued or running that was accepted before this process started was cut off by a
    restart: nothing will finish it, so record it as failed rather than leave it polling forever."""
    if job.status in {"queued", "running"} and _as_utc(job.created_at) < _as_utc(process_started_at):
        return fail_job(session, job.id, "Interrupted by a server restart. Please run it again.") or job
    return job


# Read views for the web app (SCRUM-39): cheap "has this changed?" checks and latest-only queries.


def route_version(session: Session) -> tuple:
    """Changes whenever route segments are added, removed or re-cut."""
    row = session.execute(
        select(func.count(RouteSegment.id), func.max(RouteSegment.segment_index), func.max(RouteSegment.km))
    ).one()
    return tuple(row)


def latest_forecast_issue(session: Session) -> datetime | None:
    """When the newest stored forecast was issued (UTC), or None without forecasts."""
    issued = session.execute(select(func.max(WeatherForecast.issued_at))).scalar()
    return _as_utc(issued) if issued is not None else None


def forecast_version(session: Session) -> tuple:
    """Changes whenever forecast rows are added or removed, even within the newest issue."""
    row = session.execute(select(func.count(WeatherForecast.id), func.max(WeatherForecast.id))).one()
    return tuple(row)


def get_forecasts_issued_at(session: Session, issued_at: datetime) -> Sequence[WeatherForecast]:
    """Every forecast point of one issue, ordered by km and valid time."""
    # SQLite keeps naive datetimes: match both spellings of the same instant.
    utc = _as_utc(issued_at)
    stmt = (
        select(*_columns(WeatherForecast))
        .where(WeatherForecast.issued_at.in_([utc, utc.replace(tzinfo=None)]))
        .order_by(WeatherForecast.km.asc(), WeatherForecast.valid_time.asc())
    )
    return session.execute(stmt).all()  # read-only rows, as in get_route_segments


def get_plan_segments(session: Session, plan_id: str) -> Sequence[PlanSegment]:
    stmt = select(PlanSegment).where(PlanSegment.plan_id == plan_id).order_by(PlanSegment.km.asc())
    return session.execute(stmt).scalars().all()


def get_plan_job_result(session: Session, plan_id: str) -> dict | None:
    """The web app's plan payload stored by the job that made `plan_id`, if a job made it."""
    stmt = (
        select(Job.result)
        .where(Job.plan_id == plan_id, Job.status == "completed")
        .order_by(desc(Job.completed_at))
    )
    return session.execute(stmt).scalars().first()


def latest_plan_id(session: Session) -> str | None:
    """The current plan's id (see `current_plan`)."""
    plan = current_plan(session)
    return plan.id if plan is not None else None


# A plan whose race started longer ago than this is an archived race's (a past race planned on the
# forecasts issued for it): it is shown only when asked for by id, never instead of the current one.
CURRENT_RACE_DAYS = 10


def current_plan(session: Session, now: datetime | None = None) -> Plan | None:
    """The plan the app shows by default: the newest plan for a race that started at most
    CURRENT_RACE_DAYS ago (or starts later); the newest plan of all when there is none."""
    since = _as_utc(now or datetime.now(UTC)) - timedelta(days=CURRENT_RACE_DAYS)
    newest = select(Plan).order_by(desc(Plan.created_at))
    current = session.execute(newest.where(Plan.start_time >= since)).scalars().first()
    return current or session.execute(newest).scalars().first()


def select_plan(session: Session, plan_id: str | None = None) -> Plan | None:
    """The plan with this id, or the current plan when no id is given."""
    return get_plan(session, plan_id) if plan_id else current_plan(session)


def is_archived(plan: Plan, now: datetime | None = None) -> bool:
    """Whether the plan is an archived race's (its race started over CURRENT_RACE_DAYS ago)."""
    return _as_utc(plan.start_time) < _as_utc(now or datetime.now(UTC)) - timedelta(days=CURRENT_RACE_DAYS)


def race_plans(session: Session, limit: int = 10) -> list[Plan]:
    """The newest plan of each race start (the race-date picker's choices), latest start first."""
    plans = session.execute(select(Plan).order_by(desc(Plan.created_at))).scalars()
    seen, out = set(), []
    for plan in plans:
        key = _as_utc(plan.start_time)
        if key not in seen:
            seen.add(key)
            out.append(plan)
    return sorted(out, key=lambda p: _as_utc(p.start_time), reverse=True)[:limit]


def plan_forecast_issue(session: Session, plan: Plan) -> datetime | None:
    """The forecast issue a plan was made on: the newest issued before it was made and before its
    race started (an archived race's own issue, not today's); the newest of all if none was."""
    by = min(_as_utc(plan.created_at), _as_utc(plan.start_time))
    # A handful of issues are stored: compare in Python (SQLite keeps naive datetimes)
    issues = [_as_utc(i) for i in session.execute(select(WeatherForecast.issued_at).distinct()).scalars()]
    issued = max((i for i in issues if i <= by), default=None)
    return _as_utc(issued) if issued is not None else latest_forecast_issue(session)


def get_latest_telemetry(session: Session) -> TelemetryReading | None:
    """Retrieve the most recent telemetry reading by recorded_at (breaking ties by id)."""
    stmt = (
        select(TelemetryReading)
        .order_by(desc(TelemetryReading.recorded_at), desc(TelemetryReading.id))
        .limit(1)
    )
    return session.execute(stmt).scalars().first()


def get_recent_telemetry(
    session: Session, since: datetime | None = None, limit: int = 100
) -> Sequence[TelemetryReading]:
    """Retrieve telemetry readings ordered chronologically, optionally filtered by `since`."""
    stmt = select(TelemetryReading)
    if since is not None:
        stmt = stmt.where(TelemetryReading.recorded_at >= _as_utc(since))
    stmt = stmt.order_by(TelemetryReading.recorded_at.asc(), TelemetryReading.id.asc()).limit(limit)
    return session.execute(stmt).scalars().all()
