"""Offline tests for the deterministic demo seed module and API smoke checks."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from solar_race_planner import __version__
from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.planner import RaceRules, car_profile_hash
from solar_race_planner.serve import app as app_module
from solar_race_planner.serve.cache import responses as api_response_cache
from solar_race_planner.storage import access
from solar_race_planner.storage.db import get_db
from solar_race_planner.storage.models import (
    Plan,
    PlanSegment,
    RouteSegment,
    TelemetryReading,
    WeatherForecast,
)
from solar_race_planner.storage.seed import (
    DEMO_FORECAST_ISSUED_AT,
    DEMO_PLAN_ID,
    register_sqlite_compat,
    run_migrations,
    seed_demo_data,
)
from solar_race_planner.storage.seed import (
    main as seed_main,
)


@pytest.fixture
def migrated_sqlite_session():
    """Fresh in-memory SQLite database migrated with Alembic (`upgrade head`)."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    register_sqlite_compat(engine)

    with engine.connect() as conn:
        run_migrations(connection=conn)
        conn.commit()

    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _table_counts(session) -> dict[str, int]:
    return {
        "route_segments": session.execute(select(func.count(RouteSegment.id))).scalar_one(),
        "control_stops": session.execute(
            select(func.count(RouteSegment.id)).where(RouteSegment.is_control_stop.is_(True))
        ).scalar_one(),
        "weather_forecasts": session.execute(select(func.count(WeatherForecast.id))).scalar_one(),
        "plans": session.execute(select(func.count(Plan.id))).scalar_one(),
        "plan_segments": session.execute(select(func.count(PlanSegment.id))).scalar_one(),
        "telemetry_readings": session.execute(select(func.count(TelemetryReading.id))).scalar_one(),
    }


def test_migrations_and_seed_populate_demo_data(migrated_sqlite_session):
    """Alembic upgrade + seed_demo_data populates route, stops, forecast, plan, and telemetry."""
    summary = seed_demo_data(migrated_sqlite_session)
    rules = RaceRules.from_yaml()
    expected_stop_names = {name for name, _, _, _ in rules.control_stops}

    assert summary.route_segments > 3000
    assert summary.control_stops == len(expected_stop_names)
    assert summary.weather_forecasts > 0
    assert summary.plan_id == DEMO_PLAN_ID
    assert summary.plan_segments > 3000
    assert summary.telemetry_readings >= 2

    stops = (
        migrated_sqlite_session.execute(
            select(RouteSegment).where(RouteSegment.is_control_stop.is_(True)).order_by(RouteSegment.km.asc())
        )
        .scalars()
        .all()
    )
    assert {s.control_stop_name for s in stops} == expected_stop_names
    assert all(0.0 < s.roughness_z0 <= 1.0 for s in stops)

    forecasts = migrated_sqlite_session.execute(select(WeatherForecast)).scalars().all()
    assert all(0.0 <= f.ghi_p10 <= f.ghi_p50 <= f.ghi_p90 for f in forecasts)

    plan = access.get_plan(migrated_sqlite_session, DEMO_PLAN_ID)
    assert plan is not None
    assert plan.safe_under_p10 is True
    assert plan.total_time_hours is not None and plan.total_time_hours > 24.0
    assert plan.car_profile_hash == car_profile_hash(CarConfig.from_yaml())
    assert plan.provenance["weather_issued_at"] == DEMO_FORECAST_ISSUED_AT.isoformat().replace("+00:00", "Z")
    assert plan.provenance["car_profile_hash"] == plan.car_profile_hash
    assert plan.provenance["git_sha"]
    assert plan.provenance["code_version"]


def test_seed_is_idempotent(migrated_sqlite_session):
    """Running seed_demo_data twice produces identical row counts and no duplicate errors."""
    first = seed_demo_data(migrated_sqlite_session)
    counts_after_first = _table_counts(migrated_sqlite_session)

    second = seed_demo_data(migrated_sqlite_session)
    counts_after_second = _table_counts(migrated_sqlite_session)

    assert counts_after_second == counts_after_first
    assert second.route_segments == first.route_segments
    assert second.weather_forecasts == first.weather_forecasts
    assert second.plan_segments == first.plan_segments
    assert second.telemetry_readings == first.telemetry_readings


def test_seed_reset_restores_clean_demo_state(migrated_sqlite_session):
    """reset=True wipes modified/extra data and restores the exact known demo state."""
    seed_demo_data(migrated_sqlite_session)
    baseline_counts = _table_counts(migrated_sqlite_session)

    # Mutate route segment, add extra plan and extra telemetry reading.
    seg0 = migrated_sqlite_session.execute(
        select(RouteSegment).where(RouteSegment.segment_index == 0)
    ).scalar_one()
    original_elev = seg0.elevation_m
    seg0.elevation_m = 9999.0
    migrated_sqlite_session.commit()

    access.save_plan(
        migrated_sqlite_session,
        {
            "id": "extra-plan-to-wipe",
            "car_profile_hash": "dirty-hash",
            "start_km": 0.0,
            "start_time": datetime(2025, 8, 24, 0, 0, tzinfo=UTC),
            "start_soc": 0.8,
            "provenance": {"model_name": "test"},
        },
        [],
    )
    access.save_telemetry_reading(
        migrated_sqlite_session,
        {
            "recorded_at": datetime(2025, 8, 24, 5, 0, tzinfo=UTC),
            "km": 300.0,
            "battery_soc": 0.72,
            "array_power_w": 650.0,
        },
    )

    assert _table_counts(migrated_sqlite_session)["plans"] == baseline_counts["plans"] + 1
    assert (
        _table_counts(migrated_sqlite_session)["telemetry_readings"]
        == baseline_counts["telemetry_readings"] + 1
    )

    seed_demo_data(migrated_sqlite_session, reset=True)
    assert _table_counts(migrated_sqlite_session) == baseline_counts

    restored_seg0 = migrated_sqlite_session.execute(
        select(RouteSegment).where(RouteSegment.segment_index == 0)
    ).scalar_one()
    assert restored_seg0.elevation_m == pytest.approx(original_elev)
    assert access.get_plan(migrated_sqlite_session, "extra-plan-to-wipe") is None


def test_seed_cli_runs_end_to_end_on_sqlite_file(tmp_path):
    """python -m solar_race_planner.storage.seed CLI migrates, seeds, and resets a file DB."""
    db_file = tmp_path / "cli_demo.db"
    db_url = f"sqlite:///{db_file}"

    assert seed_main(["--database-url", db_url]) == 0
    assert seed_main(["--database-url", db_url, "--no-migrate"]) == 0
    assert seed_main(["--database-url", db_url, "--reset"]) == 0


def test_seeded_api_smoke_endpoints(migrated_sqlite_session):
    """End-to-end FastAPI TestClient smoke check against the seeded SQLite DB."""
    seed_demo_data(migrated_sqlite_session)
    api_response_cache.clear()
    app_module.app.dependency_overrides[get_db] = lambda: migrated_sqlite_session
    client = TestClient(app_module.app)

    try:
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "ok", "version": __version__}

        route_resp = client.get("/api/v1/route?start_km=0&end_km=500")
        assert route_resp.status_code == 200
        assert route_resp.json()["total_segments"] > 0

        forecast_resp = client.get("/api/v1/forecast")
        assert forecast_resp.status_code == 200
        assert forecast_resp.json()["points_count"] > 0

        plan_resp = client.get("/api/v1/plan/latest")
        assert plan_resp.status_code == 200
        plan_json = plan_resp.json()
        assert plan_json["id"] == DEMO_PLAN_ID
        assert len(plan_json["segments"]) > 3000

        csv_resp = client.get("/api/v1/plan/latest/export.csv")
        assert csv_resp.status_code == 200
        assert csv_resp.headers["content-type"].startswith("text/csv")
        rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        assert len(rows) == len(plan_json["segments"])
        assert rows[0]["plan_id"] == DEMO_PLAN_ID

        pdf_resp = client.get("/api/v1/plan/latest/export.pdf")
        assert pdf_resp.status_code == 200
        assert pdf_resp.headers["content-type"].startswith("application/pdf")
        assert pdf_resp.content.startswith(b"%PDF")

        tel_resp = client.get("/api/v1/telemetry/latest")
        assert tel_resp.status_code == 200
        assert tel_resp.json()["reading"]["km"] == 202.0

        # Web app root endpoints also work cleanly against seeded data.
        assert client.get("/route").status_code == 200
        assert client.get("/plan").status_code == 200
        web_forecast = client.get("/forecast")
        assert web_forecast.status_code == 200
        assert web_forecast.json()["clear_sky_share"] == 0.0
    finally:
        app_module.app.dependency_overrides.clear()
        api_response_cache.clear()
