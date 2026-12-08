"""Deterministic, offline-ready demo dataset and idempotent database seeder.

Usage:
    python -m solar_race_planner.storage.seed
    python -m solar_race_planner.storage.seed --reset
    python -m solar_race_planner.storage.seed --no-migrate
"""

from __future__ import annotations

import argparse
import bisect
import logging
import math
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
from alembic import command
from alembic.config import Config
from geoalchemy2 import Geometry
from sqlalchemy import delete, event, func, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from solar_race_planner import __version__
from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.planner import (
    MODEL_NAME,
    PlanInputs,
    RaceRules,
    car_profile_hash,
    clear_sky_ghi,
    load_planning_data,
    plan_race,
)
from solar_race_planner.serve.cache import responses as api_response_cache
from solar_race_planner.serve.job_runner import plan_rows
from solar_race_planner.storage import access
from solar_race_planner.storage.db import create_db_engine, get_database_url
from solar_race_planner.storage.models import (
    Job,
    Plan,
    PlanSegment,
    RouteSegment,
    TelemetryReading,
    WeatherForecast,
)

logger = logging.getLogger(__name__)

DEMO_PLAN_ID = "00000000-0000-4000-8000-000000000001"
DEMO_DATASET_ID = "demo_darwin_adelaide_v1"
DEMO_FORECAST_SOURCE = "open-meteo-demo"
DEMO_FORECAST_ISSUED_AT = datetime(2025, 8, 23, 18, 0, tzinfo=UTC)
DEMO_PLAN_CREATED_AT = datetime(2025, 8, 23, 18, 5, tzinfo=UTC)
DEMO_RACE_START_UTC = datetime(2025, 8, 23, 22, 30, tzinfo=UTC)  # 2025-08-24 08:00 ACST

_DEMO_ROUTE_STEP_KM = 1.0
_DEMO_FORECAST_STEP_KM = 50.0
_DEMO_FORECAST_STEP_HOURS = 3
_DEMO_FORECAST_DAYS = 9

# Representative elevation anchors (km, elevation_m) along Darwin -> Adelaide corridor.
_ELEVATION_ANCHORS: tuple[tuple[float, float], ...] = (
    (0.0, 25.0),
    (322.0, 115.0),
    (631.0, 230.0),
    (988.0, 375.0),
    (1212.3, 510.0),
    (1496.0, 576.0),
    (1694.0, 420.0),
    (2181.0, 220.0),
    (2434.0, 150.0),
    (2720.5, 15.0),
    (3027.0, 45.0),
)


@dataclass(frozen=True)
class SeedSummary:
    """Counts of seeded demo entities currently stored in the database."""

    route_segments: int
    control_stops: int
    weather_forecasts: int
    plan_id: str
    plan_segments: int
    telemetry_readings: int
    reset: bool


def _repo_root() -> Path:
    """Resolve repository root whether running from repo checkout or installed package."""
    candidate = Path(__file__).resolve().parents[3]
    if (candidate / "configs").is_dir():
        return candidate
    return Path.cwd()


def _resolve_config_file(relative_path: str) -> Path:
    cwd_path = Path(relative_path)
    if cwd_path.exists():
        return cwd_path
    root_path = _repo_root() / relative_path
    if root_path.exists():
        return root_path
    raise FileNotFoundError(f"Could not locate config file '{relative_path}'.")


def _iso_utc(dt: datetime) -> str:
    utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc.isoformat().replace("+00:00", "Z")


def _resolve_git_sha() -> str:
    """Resolve current git commit SHA from env, git CLI, or package version fallback."""
    for env_key in ("GIT_COMMIT", "GITHUB_SHA", "RENDER_GIT_COMMIT"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val[:12] if len(val) > 12 else val
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_repo_root(),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return __version__


def make_provenance(
    *,
    forecast_issued_at: datetime,
    car_profile_hash: str,
    git_sha: str | None = None,
    dataset_id: str = DEMO_DATASET_ID,
    model_name: str = MODEL_NAME,
    generated_at: datetime = DEMO_PLAN_CREATED_AT,
    notes: str | None = None,
) -> dict:
    """Build deterministic provenance metadata compatible with API schemas and CSV/PDF exports."""
    resolved_sha = git_sha or _resolve_git_sha()
    return {
        "generated_at": _iso_utc(generated_at),
        "code_version": resolved_sha,
        "git_sha": resolved_sha,
        "dataset_id": dataset_id,
        "model_name": model_name,
        "weather_issued_at": _iso_utc(forecast_issued_at),
        "car_profile_hash": car_profile_hash,
        "notes": notes,
    }


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
    dlon_r = math.radians(lon2 - lon1)
    y = math.sin(dlon_r) * math.cos(lat2_r)
    x = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon_r)
    if x == 0.0 and y == 0.0:
        return 180.0
    return math.degrees(math.atan2(y, x)) % 360.0


def _piecewise_interp(anchors: list[tuple[float, float]], x: float) -> float:
    xs = [a[0] for a in anchors]
    if x <= xs[0]:
        return anchors[0][1]
    if x >= xs[-1]:
        return anchors[-1][1]
    idx = max(bisect.bisect_right(xs, x) - 1, 0)
    x0, y0 = anchors[idx]
    x1, y1 = anchors[idx + 1]
    frac = (x - x0) / (x1 - x0) if x1 != x0 else 0.0
    return y0 + frac * (y1 - y0)


def _interpolate_corridor_anchors(rules: RaceRules) -> list[tuple[float, float, float]]:
    """Return ordered (km, lat, lon) anchors for the Darwin -> Adelaide corridor."""
    known: list[tuple[float, float, float]] = [(0.0, *rules.start_latlon)]
    known.extend(
        (km, lat, lon) for _, km, lat, lon in rules.control_stops if lat is not None and lon is not None
    )
    known.append((rules.finish_km, *rules.finish_latlon))
    known.sort(key=lambda item: item[0])
    return known


def _snap_control_stops(rules: RaceRules, max_index: int) -> dict[int, str]:
    """Snap each control stop from race config onto a unique segment index."""
    snapped: dict[int, str] = {}
    for name, stop_km, _, _ in rules.control_stops:
        idx = min(max(round(stop_km / _DEMO_ROUTE_STEP_KM), 0), max_index)
        while idx in snapped and idx < max_index:
            idx += 1
        snapped[idx] = name
    return snapped


def build_demo_route_segments(rules: RaceRules, *, include_geom: bool = False) -> list[dict]:
    """Build deterministic Darwin -> Adelaide corridor segments with snapped control stops."""
    anchors = _interpolate_corridor_anchors(rules)
    lat_anchors = [(km, lat) for km, lat, _ in anchors]
    lon_anchors = [(km, lon) for km, _, lon in anchors]
    elev_anchors = list(_ELEVATION_ANCHORS)

    max_km_idx = math.ceil(rules.finish_km / _DEMO_ROUTE_STEP_KM)
    snapped_stops = _snap_control_stops(rules, max_km_idx)
    stop_kms = [km for _, km, _, _ in rules.control_stops]

    raw_points: list[tuple[int, float, float, float, float]] = []
    for idx in range(max_km_idx + 1):
        km = round(idx * _DEMO_ROUTE_STEP_KM, 3)
        lat = _piecewise_interp(lat_anchors, km)
        lon = _piecewise_interp(lon_anchors, km)
        base_elev = _piecewise_interp(elev_anchors, km)
        undulation = 12.0 * math.sin(km / 18.0) + 5.0 * math.cos(km / 7.0)
        elev = max(1.0, base_elev + undulation)
        raw_points.append((idx, km, lat, lon, elev))

    segments: list[dict] = []
    for i, (idx, km, lat, lon, elev) in enumerate(raw_points):
        if i + 1 < len(raw_points):
            _, next_km, next_lat, next_lon, next_elev = raw_points[i + 1]
            dist_m = max((next_km - km) * 1000.0, 1.0)
            slope_pct = max(-6.0, min(6.0, (next_elev - elev) / dist_m * 100.0))
            heading_deg = _bearing_deg(lat, lon, next_lat, next_lon)
        else:
            _, prev_km, prev_lat, prev_lon, prev_elev = raw_points[i - 1]
            dist_m = max((km - prev_km) * 1000.0, 1.0)
            slope_pct = max(-6.0, min(6.0, (elev - prev_elev) / dist_m * 100.0))
            heading_deg = _bearing_deg(prev_lat, prev_lon, lat, lon)

        near_stop = any(abs(km - s_km) <= 1.5 for s_km in stop_kms)
        in_urban = km <= 15.0 or km >= rules.finish_km - 15.0 or abs(km - 1496.0) <= 5.0

        if in_urban or near_stop:
            speed_limit = 60.0
        elif lat > -26.0:
            speed_limit = 110.0
        else:
            speed_limit = 100.0

        if in_urban:
            roughness_z0 = 0.60
        elif near_stop:
            roughness_z0 = 0.25
        else:
            roughness_z0 = round(0.03 + 0.02 * (0.5 + 0.5 * math.sin(km / 45.0)), 4)

        stop_name = snapped_stops.get(idx)
        seg = {
            "segment_index": idx,
            "km": km,
            "latitude": round(lat, 6),
            "longitude": round(lon, 6),
            "elevation_m": round(elev, 2),
            "slope_pct": round(slope_pct, 3),
            "heading_deg": round(heading_deg, 2),
            "speed_limit_kmh": speed_limit,
            "roughness_z0": roughness_z0,
            "is_control_stop": stop_name is not None,
            "control_stop_name": stop_name,
        }
        if include_geom:
            seg["geom"] = f"SRID=4326;POINT({seg['longitude']:.6f} {seg['latitude']:.6f})"
        segments.append(seg)

    return segments


def build_demo_forecasts(route_segments: list[dict]) -> list[dict]:
    """Build a deterministic 7-day multi-band forecast along the seeded route corridor."""
    if not route_segments:
        return []

    max_km = route_segments[-1]["km"]
    sample_kms: list[float] = []
    km = 0.0
    while km < max_km:
        sample_kms.append(round(km, 3))
        km += _DEMO_FORECAST_STEP_KM
    sample_kms.append(round(max_km, 3))

    seg_kms = [s["km"] for s in route_segments]
    sample_points: list[tuple[float, float, float]] = []
    for target_km in sample_kms:
        pos = min(max(bisect.bisect_left(seg_kms, target_km), 0), len(route_segments) - 1)
        seg = route_segments[pos]
        sample_points.append((target_km, seg["latitude"], seg["longitude"]))

    n_steps = int((_DEMO_FORECAST_DAYS * 24) / _DEMO_FORECAST_STEP_HOURS) + 1
    forecasts: list[dict] = []
    for step in range(n_steps):
        valid_time = DEMO_FORECAST_ISSUED_AT + timedelta(hours=step * _DEMO_FORECAST_STEP_HOURS)
        epoch_s = valid_time.timestamp()
        day_offset = (valid_time - DEMO_RACE_START_UTC).total_seconds() / 86400.0
        local_dt = valid_time + timedelta(hours=9.5)
        local_hour = local_dt.hour + local_dt.minute / 60.0

        for pt_km, lat, lon in sample_points:
            clear_ghi = clear_sky_ghi(lat, lon, epoch_s)
            # Mild, realistic outback cloud cover variation (higher clearness in central NT/SA).
            cloud_factor = 0.93 + 0.04 * math.cos(day_offset * 1.1 + pt_km / 650.0)
            cloud_factor = max(0.85, min(0.97, cloud_factor))

            ghi_p50 = round(clear_ghi * cloud_factor, 1)
            ghi_p10 = round(ghi_p50 * 0.86, 1)
            ghi_p90 = round(max(ghi_p50, min(clear_ghi, ghi_p50 * 1.08)), 1)

            dni = round(ghi_p50 * 0.92, 1) if ghi_p50 > 0 else 0.0
            dhi = round(max(0.0, ghi_p50 * 0.18), 1) if ghi_p50 > 0 else 0.0

            # Diurnal temperature curve: warmer in Darwin/NT, cooler toward Adelaide.
            north_south_shift = (lat + 12.46) * 0.42  # ~0 in Darwin, ~-9.4 C in Adelaide
            diurnal = 6.0 * math.sin(math.pi * (local_hour - 8.5) / 12.0)
            temp_c = round(27.5 + north_south_shift + diurnal, 1)

            wind_speed_ms = round(2.8 + 1.2 * math.sin(pt_km / 400.0 + day_offset * 0.8), 2)
            # Easterly/SE trades in NT (~110 deg) shifting SW in SA (~220 deg).
            wind_dir_deg = round((110.0 if lat > -26.0 else 220.0) + 15.0 * math.cos(pt_km / 300.0), 1)

            forecasts.append(
                {
                    "issued_at": DEMO_FORECAST_ISSUED_AT,
                    "valid_time": valid_time,
                    "km": pt_km,
                    "ghi_w_m2": ghi_p50,
                    "dni_w_m2": dni,
                    "dhi_w_m2": dhi,
                    "wind_speed_ms": wind_speed_ms,
                    "wind_dir_deg": wind_dir_deg % 360.0,
                    "temp_c": temp_c,
                    "ghi_p10": ghi_p10,
                    "ghi_p50": ghi_p50,
                    "ghi_p90": ghi_p90,
                    "source": DEMO_FORECAST_SOURCE,
                }
            )

    return forecasts


def build_demo_plan(session: Session, car: CarConfig, rules: RaceRules) -> tuple[dict, list[dict]]:
    """Compute a deterministic Darwin -> Adelaide race plan using the existing planner."""
    data = load_planning_data(session, DEMO_RACE_START_UTC, rules=rules)
    inputs = PlanInputs(
        start_km=0.0,
        start_time=DEMO_RACE_START_UTC,
        start_soc=1.0,
        car=car,
        weather="p10",
    )
    result = plan_race(data, inputs)
    plan_data, segments_data = plan_rows(result)

    car_hash = car_profile_hash(car)
    plan_data["id"] = DEMO_PLAN_ID
    plan_data["created_at"] = DEMO_PLAN_CREATED_AT
    plan_data["car_profile_hash"] = car_hash
    plan_data["provenance"] = make_provenance(
        forecast_issued_at=DEMO_FORECAST_ISSUED_AT,
        car_profile_hash=car_hash,
        notes=(
            f"Deterministic offline demo plan ({len(result.days)} race days, "
            f"cruise {result.cruise_kmh:.1f} km/h)."
        ),
    )
    return plan_data, segments_data


def build_demo_telemetry(route_segments: list[dict]) -> list[dict]:
    """Build deterministic Day 1 sample telemetry readings for live re-plan smoke flows."""
    by_km = {round(s["km"]): s for s in route_segments}
    samples = [
        {
            "recorded_at": DEMO_RACE_START_UTC + timedelta(hours=2, minutes=0),
            "km": 160.0,
            "speed_kmh": 81.5,
            "battery_soc": 0.91,
            "array_power_w": 765.0,
            "motor_power_w": 920.0,
        },
        {
            "recorded_at": DEMO_RACE_START_UTC + timedelta(hours=2, minutes=30),
            "km": 202.0,
            "speed_kmh": 83.0,
            "battery_soc": 0.89,
            "array_power_w": 810.0,
            "motor_power_w": 945.0,
        },
    ]
    readings: list[dict] = []
    for sample in samples:
        seg = by_km.get(round(sample["km"]), route_segments[0])
        readings.append(
            {
                **sample,
                "latitude": seg["latitude"],
                "longitude": seg["longitude"],
            }
        )
    return readings


def register_sqlite_compat(engine) -> None:
    """Register GeoAlchemy2/SpatiaLite shims so SQLAlchemy & Alembic work on SQLite offline."""
    if engine.dialect.name != "sqlite" or getattr(engine, "_srp_sqlite_compat", False):
        return

    sqlite_admin.after_create = lambda *args, **kwargs: None
    sqlite_admin.before_create = lambda *args, **kwargs: None

    @compiles(Geometry, "sqlite")
    def _compile_geom_sqlite(type_, compiler, **kw):
        return "BLOB"

    @event.listens_for(engine, "connect")
    def _on_sqlite_connect(dbapi_connection, _connection_record):
        if isinstance(dbapi_connection, sqlite3.Connection):
            for fn_name in ("GeomFromEWKT", "GeomFromWKB", "AsEWKB", "AsBinary"):
                dbapi_connection.create_function(fn_name, 1, lambda x: x)

    engine._srp_sqlite_compat = True  # type: ignore[attr-defined]


def resolve_database_url(db_url: str | None = None) -> str:
    """Resolve database URL from argument, SRP_DATABASE_URL, DATABASE_URL, or db.get_database_url."""
    raw = (db_url or os.environ.get("SRP_DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if raw:
        if raw.startswith("postgresql://"):
            return raw.replace("postgresql://", "postgresql+psycopg://", 1)
        return raw
    return get_database_url()


def run_migrations(db_url: str | None = None, *, connection=None) -> None:
    """Run Alembic migrations up to head against `connection` or `db_url`."""
    root = _repo_root()
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    if connection is not None:
        cfg.attributes["connection"] = connection
    else:
        cfg.set_main_option("sqlalchemy.url", resolve_database_url(db_url))
    command.upgrade(cfg, "head")


def _utc_variants(dt: datetime) -> list[datetime]:
    utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return [utc, utc.replace(tzinfo=None)]


def _clear_demo_tables(session: Session) -> None:
    session.execute(delete(Job))
    session.execute(delete(PlanSegment))
    session.execute(delete(Plan))
    session.execute(delete(WeatherForecast))
    session.execute(delete(TelemetryReading))
    session.execute(delete(RouteSegment))
    session.commit()


def seed_demo_data(session: Session, *, reset: bool = False) -> SeedSummary:
    """Populate the database with the deterministic demo dataset (idempotent unless reset=True)."""
    if reset:
        logger.info("Resetting database tables before seeding demo data...")
        _clear_demo_tables(session)

    race_path = _resolve_config_file("configs/race.bwsc.yaml")
    car_path = _resolve_config_file("configs/car.reference.yaml")
    rules = RaceRules.from_yaml(race_path)
    car = CarConfig.from_yaml(car_path)

    dialect = session.bind.dialect.name if session.bind is not None else ""
    route_segments = build_demo_route_segments(rules, include_geom=(dialect == "postgresql"))
    access.insert_route_segments(session, route_segments)

    existing_forecast = session.execute(
        select(func.count(WeatherForecast.id)).where(
            WeatherForecast.issued_at.in_(_utc_variants(DEMO_FORECAST_ISSUED_AT)),
            WeatherForecast.source == DEMO_FORECAST_SOURCE,
        )
    ).scalar_one()
    if existing_forecast == 0:
        forecasts = build_demo_forecasts(route_segments)
        access.insert_weather_forecasts(session, forecasts)

    if access.get_plan(session, DEMO_PLAN_ID) is None:
        plan_data, plan_segments = build_demo_plan(session, car, rules)
        access.save_plan(session, plan_data, plan_segments)

    for reading in build_demo_telemetry(route_segments):
        existing_tel = session.execute(
            select(func.count(TelemetryReading.id)).where(
                TelemetryReading.recorded_at.in_(_utc_variants(reading["recorded_at"]))
            )
        ).scalar_one()
        if existing_tel == 0:
            access.save_telemetry_reading(session, reading)

    api_response_cache.clear()

    summary = SeedSummary(
        route_segments=session.execute(select(func.count(RouteSegment.id))).scalar_one(),
        control_stops=session.execute(
            select(func.count(RouteSegment.id)).where(RouteSegment.is_control_stop.is_(True))
        ).scalar_one(),
        weather_forecasts=session.execute(select(func.count(WeatherForecast.id))).scalar_one(),
        plan_id=DEMO_PLAN_ID,
        plan_segments=session.execute(
            select(func.count(PlanSegment.id)).where(PlanSegment.plan_id == DEMO_PLAN_ID)
        ).scalar_one(),
        telemetry_readings=session.execute(select(func.count(TelemetryReading.id))).scalar_one(),
        reset=reset,
    )
    logger.info(
        "Demo seed complete (reset=%s): segments=%d, control_stops=%d, forecasts=%d, "
        "plan_id=%s, plan_segments=%d, telemetry=%d",
        summary.reset,
        summary.route_segments,
        summary.control_stops,
        summary.weather_forecasts,
        summary.plan_id,
        summary.plan_segments,
        summary.telemetry_readings,
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Seed deterministic offline demo data for Solar Race Planner."
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Wipe existing route, forecast, plan, job, and telemetry rows before seeding.",
    )
    parser.add_argument(
        "--migrate",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run 'alembic upgrade head' before seeding (default: enabled).",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Optional SQLAlchemy database URL override (defaults to SRP_DATABASE_URL / DATABASE_URL).",
    )
    args = parser.parse_args(argv)

    db_url = resolve_database_url(args.database_url)
    engine = create_db_engine(db_url)
    register_sqlite_compat(engine)

    try:
        if args.migrate:
            with engine.connect() as conn:
                run_migrations(db_url, connection=conn)
                conn.commit()
        logger.disabled = False
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            force=True,
        )
        session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        with session_factory() as session:
            seed_demo_data(session, reset=args.reset)
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
