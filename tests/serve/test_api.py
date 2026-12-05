import importlib
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
import pytest
from fastapi.testclient import TestClient
from geoalchemy2 import Geometry
from sqlalchemy import create_engine, event
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from solar_race_planner import __version__
from solar_race_planner.serve import app as app_module
from solar_race_planner.storage.access import (
    create_job,
    get_job,
    insert_route_segments,
    insert_weather_forecasts,
    mark_job_running,
    save_plan,
)
from solar_race_planner.storage.db import Base, get_db

sqlite_admin.after_create = lambda *args, **kwargs: None
sqlite_admin.before_create = lambda *args, **kwargs: None


@compiles(Geometry, "sqlite")
def _compile_geom_sqlite(type_, compiler, **kw):
    return "BLOB"


def mock_db():
    """Return a mock DB session configured to return None for all queries (empty DB)."""
    db = MagicMock()
    db.execute.return_value.scalars.return_value.first.return_value = None
    db.execute.return_value.scalars.return_value.all.return_value = []
    return db


@pytest.fixture(autouse=True)
def override_db():
    """Override FastAPI's get_db dependency with a mock for all tests."""
    app_module.app.dependency_overrides[get_db] = mock_db
    yield
    app_module.app.dependency_overrides.clear()


client = TestClient(app_module.app)


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_openapi_docs_available():
    """Verify OpenAPI JSON schema and Swagger UI endpoints are generated."""
    docs_resp = client.get("/docs")
    assert docs_resp.status_code == 200

    openapi_resp = client.get("/openapi.json")
    assert openapi_resp.status_code == 200
    schema = openapi_resp.json()
    assert schema["info"]["title"] == "Solar Race Planner API"
    assert "/api/v1/route" in schema["paths"]
    assert "/api/v1/forecast" in schema["paths"]
    assert "/api/v1/plan/latest" in schema["paths"]


def test_route_endpoint_returns_empty_when_db_has_no_segments():
    """Route endpoint returns valid response with empty segments when DB is empty."""
    response = client.get("/api/v1/route?start_km=10&end_km=50")
    assert response.status_code == 200
    data = response.json()
    assert data["start_km"] == 10.0
    assert data["end_km"] == 50.0
    assert data["total_segments"] == 0
    assert data["segments"] == []
    assert "provenance" in data


def test_forecast_endpoint_returns_empty_when_no_km():
    """Forecast endpoint returns empty list when no km filter given."""
    response = client.get("/api/v1/forecast")
    assert response.status_code == 200
    data = response.json()
    assert "forecasts" in data
    assert "provenance" in data


def test_plan_latest_returns_404_when_db_is_empty():
    """GET /api/v1/plan/latest returns 404 when no plan exists in DB."""
    response = client.get("/api/v1/plan/latest")
    assert response.status_code == 404


def test_plan_by_id_returns_404_for_unknown_id():
    """GET /api/v1/plan/{id} returns 404 for any unknown plan ID."""
    not_found = client.get("/api/v1/plan/unknown-id")
    assert not_found.status_code == 404


def test_plan_run_starts_background_job_and_persists_result(seeded_db):
    """POST /plan/run starts a background job and GET /jobs/{id} returns DB-persisted result."""
    start_resp = client.post(
        "/plan/run",
        json={"start_km": 0.0, "start_time": "2025-08-24T00:00:00Z", "start_soc": 0.9},
    )
    assert start_resp.status_code == 202
    job_info = start_resp.json()
    job_id = job_info["job_id"]
    assert job_info["status"] in {"queued", "running", "completed"}
    assert job_info["status_url"] == f"/jobs/{job_id}"

    # Poll GET /jobs/{id} until completed
    final = None
    for _ in range(50):
        poll = client.get(f"/jobs/{job_id}")
        assert poll.status_code == 200
        body = poll.json()
        if body["status"] == "completed":
            final = body
            break
        assert body["status"] != "failed", f"Job failed: {body.get('error')}"
        time.sleep(0.05)

    assert final is not None, "Background job did not complete in time"
    assert final["plan_id"] is not None
    result = final["result"]
    assert result["plan_id"] == final["plan_id"]
    assert result["km"][0] == 0.0
    assert result["km"][-1] > 3000.0
    assert len(result["km"]) == len(result["speed_kmh"]) == len(result["soc"])

    # Verify the plan was also persisted to the plans table
    latest = client.get("/api/v1/plan/latest")
    assert latest.status_code == 200
    assert latest.json()["id"] == final["plan_id"]


def test_get_unknown_job_returns_404():
    response = client.get("/jobs/non-existent-job-id")
    assert response.status_code == 404


def test_replan_from_live_state(seeded_db):
    """POST /replan computes a fresh plan from the car's live km, time_utc, and soc."""
    response = client.post(
        "/replan",
        json={
            "km": 1500.0,
            "time_utc": "2025-08-25T02:00:00Z",
            "soc": 0.65,
        },
    )
    assert response.status_code == 200
    plan = response.json()
    assert plan["km"][0] == 1500.0
    assert plan["km"][-1] > 3000.0
    assert plan["soc"][0] == pytest.approx(0.65)
    assert plan["stops"][0]["name"] == "Re-plan point"
    assert plan["stops"][-1]["kind"] == "finish"
    assert len(plan["days"]) >= 1


def test_scenarios_runs_up_to_three_variants_side_by_side(seeded_db):
    """POST /scenarios compares up to 3 variants and rejects >3."""
    response = client.post(
        "/scenarios",
        json={
            "scenarios": [
                {
                    "start_soc": 1.0,
                    "weather_shift_h": 0.0,
                    "weather": "p50",
                    "cda_factor": 1.0,
                    "strategy": "planned",
                },
                {
                    "start_soc": 0.7,
                    "weather_shift_h": -1.0,
                    "weather": "p10",
                    "cda_factor": 1.1,
                    "strategy": "planned",
                },
                {
                    "start_soc": 1.0,
                    "weather_shift_h": 1.0,
                    "weather": "p90",
                    "cda_factor": 0.9,
                    "strategy": "constant",
                },
            ]
        },
    )
    assert response.status_code == 200
    data = response.json()
    plans = data["plans"]
    assert len(plans) == 3
    assert plans[0]["soc"][0] == pytest.approx(1.0)
    assert plans[1]["soc"][0] == pytest.approx(0.7)
    assert plans[2]["soc"][0] == pytest.approx(1.0)
    # Optimistic P90 + lower drag finishes no slower than pessimistic P10 + higher drag + lower SoC
    assert plans[2]["total_time_hours"] <= plans[1]["total_time_hours"]

    # More than 3 scenarios must be rejected with 422
    too_many = client.post(
        "/scenarios",
        json={"scenarios": [{"start_soc": 1.0}] * 4},
    )
    assert too_many.status_code == 422


@pytest.fixture
def seeded_db(tmp_path: Path):
    """Provide a file-backed SQLite session safe across threads, wired into FastAPI's get_db override."""
    db_path = tmp_path / "test_api.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection, connection_record):
        if isinstance(dbapi_connection, sqlite3.Connection):
            dbapi_connection.create_function("GeomFromEWKT", 1, lambda x: x)
            dbapi_connection.create_function("GeomFromWKB", 1, lambda x: x)
            dbapi_connection.create_function("AsEWKB", 1, lambda x: x)
            dbapi_connection.create_function("AsBinary", 1, lambda x: x)

    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    app_module.app.dependency_overrides[get_db] = lambda: session
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_route_endpoint_returns_stored_segments(seeded_db):
    insert_route_segments(
        seeded_db,
        [
            {"segment_index": 100, "km": 10.0, "latitude": -12.5, "longitude": 130.9, "elevation_m": 30.0},
            {"segment_index": 200, "km": 20.0, "latitude": -12.6, "longitude": 131.0, "elevation_m": 45.0},
            {"segment_index": 600, "km": 60.0, "latitude": -13.0, "longitude": 131.2, "elevation_m": 80.0},
        ],
    )
    response = client.get("/api/v1/route?start_km=10&end_km=50")
    assert response.status_code == 200
    data = response.json()
    assert data["total_segments"] == 2
    assert [s["segment_index"] for s in data["segments"]] == [100, 200]
    assert data["provenance"]["dataset_id"] == "osm_darwin_adelaide_100m_v1"


def test_forecast_endpoint_returns_stored_forecasts(seeded_db):
    insert_weather_forecasts(
        seeded_db,
        [
            {
                "issued_at": datetime(2026, 11, 15, 6, 0, tzinfo=UTC),
                "valid_time": datetime(2026, 11, 15, 8, 0, tzinfo=UTC),
                "km": 10.0,
                "ghi_w_m2": 800.0,
            },
            {
                "issued_at": datetime(2026, 11, 15, 6, 0, tzinfo=UTC),
                "valid_time": datetime(2026, 11, 15, 10, 0, tzinfo=UTC),
                "km": 10.0,
                "ghi_w_m2": 950.0,
            },
        ],
    )
    resp_filtered = client.get("/api/v1/forecast?km=10.1&valid_time=2026-11-15T09:45:00Z")
    assert resp_filtered.status_code == 200
    filtered = resp_filtered.json()
    assert filtered["points_count"] == 1
    assert filtered["forecasts"][0]["ghi_w_m2"] == 950.0

    resp_all = client.get("/api/v1/forecast")
    assert resp_all.status_code == 200
    assert resp_all.json()["points_count"] == 2


def test_plan_latest_and_by_id_return_stored_plan(seeded_db):
    save_plan(
        seeded_db,
        {
            "id": "plan-uuid-1",
            "car_profile_hash": "car-hash-1",
            "start_km": 0.0,
            "start_time": datetime(2026, 11, 15, 8, 0, tzinfo=UTC),
            "start_soc": 1.0,
            "status": "completed",
            "safe_under_p10": True,
            "total_time_hours": 34.5,
            "provenance": {"model_name": "dp_v1", "dataset_id": "osm_darwin_adelaide_100m_v1"},
        },
        [
            {
                "segment_index": 0,
                "km": 0.0,
                "target_speed_kmh": 85.0,
                "arrival_time": datetime(2026, 11, 15, 8, 0, tzinfo=UTC),
                "soc_p50": 1.0,
                "soc_p10": 0.99,
                "soc_p90": 1.0,
            }
        ],
    )

    latest_resp = client.get("/api/v1/plan/latest")
    assert latest_resp.status_code == 200
    latest = latest_resp.json()
    assert latest["id"] == "plan-uuid-1"
    assert latest["total_time_hours"] == 34.5
    assert len(latest["segments"]) == 1
    assert latest["segments"][0]["target_speed_kmh"] == 85.0
    assert latest["provenance"]["model_name"] == "dp_v1"

    by_id_resp = client.get("/api/v1/plan/plan-uuid-1")
    assert by_id_resp.status_code == 200
    assert by_id_resp.json()["id"] == "plan-uuid-1"


def test_failed_plan_job_stores_a_safe_error(seeded_db, monkeypatch):
    """A planner crash marks the job failed with a short message, never the exception text."""

    def explode(*args, **kwargs):
        raise RuntimeError("secret connection string postgres://user:pw@host")

    monkeypatch.setattr("solar_race_planner.serve.job_runner.plan_race", explode)
    job_id = client.post("/plan/run", json={"start_time": "2025-08-24T00:00:00Z"}).json()["job_id"]

    body = client.get(f"/jobs/{job_id}").json()
    assert body["status"] == "failed"
    assert body["error"] == "Optimisation failed. Please try again."
    assert body["result"] is None and body["plan_id"] is None
    assert "secret" not in str(body)


def test_plan_run_rejects_unknown_car_profile_before_queueing():
    response = client.post(
        "/plan/run", json={"start_time": "2025-08-24T00:00:00Z", "car_profile_name": "not-a-car"}
    )
    assert response.status_code == 422


def test_completed_job_survives_a_restart(seeded_db):
    """The result lives in the database: a new engine and session (a restarted process) still read it."""
    job_id = client.post("/plan/run", json={"start_time": "2025-08-24T00:00:00Z"}).json()["job_id"]
    db_url = seeded_db.get_bind().url

    fresh_engine = create_engine(db_url)
    try:
        with sessionmaker(bind=fresh_engine)() as fresh:
            job = get_job(fresh, job_id)
            assert job.status == "completed"
            assert job.result["plan_id"] == job.plan_id
    finally:
        fresh_engine.dispose()


def test_job_cut_off_by_a_restart_reads_as_failed(seeded_db, monkeypatch):
    """A job still running from before this process started will never finish: polling reports it."""
    job = create_job(seeded_db, kind="plan", request={"start_time": "2025-08-24T00:00:00Z"})
    mark_job_running(seeded_db, job.id)
    monkeypatch.setattr(
        "solar_race_planner.serve.routers.jobs.PROCESS_STARTED_AT", datetime.now(UTC) + timedelta(seconds=1)
    )

    body = client.get(f"/jobs/{job.id}").json()
    assert body["status"] == "failed"
    assert "restart" in body["error"]


def test_replan_rejects_time_without_zone_and_bad_soc(seeded_db):
    naive = client.post("/replan", json={"km": 100.0, "time_utc": "2025-08-25T02:00:00", "soc": 0.5})
    assert naive.status_code == 422
    too_full = client.post("/replan", json={"km": 100.0, "time_utc": "2025-08-25T02:00:00Z", "soc": 1.5})
    assert too_full.status_code == 422


def test_scenarios_keep_order_and_echo_their_inputs(seeded_db):
    variants = [
        {"start_soc": 0.8, "cda_factor": 1.1},
        {"start_soc": 1.0, "weather": "p90", "strategy": "constant"},
    ]
    response = client.post(
        "/scenarios", json={"scenarios": variants, "start_time": "2025-08-24T00:00:00Z", "start_km": 0}
    )
    assert response.status_code == 200
    plans = response.json()["plans"]
    assert [p["scenario_index"] for p in plans] == [0, 1]
    assert plans[0]["inputs"]["cda_factor"] == 1.1 and plans[0]["inputs"]["start_soc"] == 0.8
    assert plans[1]["inputs"]["weather"] == "p90" and plans[1]["inputs"]["strategy"] == "constant"
    assert len(set(plans[1]["speed_kmh"])) == 1
    assert plans[1]["total_time_hours"] < plans[0]["total_time_hours"]

    assert client.post("/scenarios", json={"scenarios": []}).status_code == 422


# Keep last: it reloads the app module, after which `client` no longer serves `app_module.app`.
def test_cors_origins_ignore_spaces_and_trailing_slashes(monkeypatch):
    monkeypatch.setenv("SRP_CORS_ORIGINS", "https://web.example.test/, http://localhost:5173")
    module = importlib.reload(app_module)
    try:
        cors_client = TestClient(module.app)
        for origin in ["https://web.example.test", "http://localhost:5173"]:
            response = cors_client.get("/health", headers={"Origin": origin})
            assert response.headers["access-control-allow-origin"] == origin
            assert "access-control-allow-credentials" not in response.headers
    finally:
        monkeypatch.delenv("SRP_CORS_ORIGINS")
        importlib.reload(app_module)
