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
from solar_race_planner.serve.cache import responses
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
    responses.clear()  # each test has its own database; never serve another test's response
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


def test_the_plan_schema_says_where_the_pessimistic_day_breaks_the_floor():
    # MOD-10: the plan carries MOD-08's first_unsafe_km (null when safe under P10)
    plan = client.get("/openapi.json").json()["components"]["schemas"]["PlanResponseOut"]
    assert "first_unsafe_km" in plan["properties"]
    assert "first_unsafe_km" not in plan.get("required", [])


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


# The car as the web app sends it (REFERENCE_CAR in frontend/src/lib/car.ts), with a lighter battery.
WEB_CAR = {
    "name": "my-car",
    "mass_kg": 260,
    "cda_m2": 0.1,
    "crr": 0.006,
    "drivetrain_eff": 0.95,
    "max_speed_kmh": 110,
    "array": {"area_m2": 4, "efficiency": 0.24, "temp_coeff_per_c": -0.0029},
    "battery": {"capacity_wh": 2000, "min_soc": 0.15, "charge_eff": 0.97, "discharge_eff": 0.97},
}


def test_replan_and_scenarios_accept_the_web_apps_requests(seeded_db):
    """The bodies frontend/src/lib/api.ts sends: the Re-plan and What-if pages, with the Car page's car."""
    replanned = client.post(
        "/replan", json={"km": 1500.0, "time_utc": "2025-08-25T02:00:00.000Z", "soc": 0.65, "car": WEB_CAR}
    )
    assert replanned.status_code == 200
    assert replanned.json()["min_soc"] == 0.15
    assert replanned.json()["inputs"]["car"] == "my-car"

    scenario = {
        "start_soc": 1,
        "weather_shift_h": -1,
        "weather": "p50",
        "cda_factor": 0.9,
        "strategy": "planned",
    }
    compared = client.post(
        "/scenarios", json={"scenarios": [scenario, {**scenario, "strategy": "constant"}], "car": WEB_CAR}
    )
    assert compared.status_code == 200
    assert [p["inputs"]["car"] for p in compared.json()["plans"]] == ["my-car", "my-car"]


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


# --------------------------------------------------------------------------------------------------
# Web app reads: GET /route, /route/segments, /plan, /forecast (SCRUM-39)


@pytest.fixture
def web() -> TestClient:
    """A client on the current app: test_cors_origins reloads the module, which replaces `app`."""
    return TestClient(app_module.app)


def _full_route(n: int = 30_000) -> list[dict]:
    """A 3,000 km route of 100 m segments heading south and wiggling, with two control stops."""
    import math

    stops = {3220: "Katherine", 14960: "Alice Springs"}
    return [
        {
            "segment_index": i,
            "km": i * 0.1,
            "latitude": -12.46 - i * 0.0007,
            "longitude": 130.84 + 0.05 * math.sin(i / 400),
            "elevation_m": 100.0 + 50 * math.sin(i / 1000),
            "slope_pct": 0.5 * math.cos(i / 1000),
            "heading_deg": 180.0,
            "speed_limit_kmh": 60.0 if i % 1000 < 10 else 130.0,
            "is_control_stop": i in stops,
            "control_stop_name": stops.get(i),
        }
        for i in range(n)
    ]


def test_route_is_geojson_for_the_map_aggregated_to_1_km(seeded_db, web):
    insert_route_segments(seeded_db, _full_route())

    response = web.get("/route")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/geo+json")
    data = response.json()
    assert data["type"] == "FeatureCollection"
    by_kind: dict[str, list] = {}
    for f in data["features"]:
        by_kind.setdefault(f["properties"]["kind"], []).append(f)

    (line,) = by_kind["route"]
    assert line["geometry"]["type"] == "LineString"
    assert line["properties"]["length_km"] == pytest.approx(3000.0)
    assert 2 < len(line["geometry"]["coordinates"]) < 3000  # simplified, not 30,000 points
    lon, lat = line["geometry"]["coordinates"][0]
    assert (lon, lat) == pytest.approx((130.84, -12.46))  # GeoJSON order: lon, lat

    assert [s["properties"]["name"] for s in by_kind["control_stop"]] == ["Katherine", "Alice Springs"]
    assert by_kind["start"][0]["properties"]["km"] == 0.0
    assert by_kind["finish"][0]["properties"]["km"] == pytest.approx(3000.0)

    bins = by_kind["segment"]
    assert len(bins) == 3000
    first = bins[0]["properties"]
    assert first["km_start"] == 0.0 and first["km_end"] == pytest.approx(1.0)
    assert first["speed_limit_kmh"] == 60.0  # the lowest in the km
    assert first["heading_deg"] == pytest.approx(180.0)
    assert bins[322]["properties"]["control_stop_name"] == "Katherine"
    # Bins join up: each starts where the previous one ends.
    assert bins[1]["geometry"]["coordinates"][0] == bins[0]["geometry"]["coordinates"][-1]


def test_route_is_served_from_cache_in_under_a_second_and_revalidates(seeded_db, web):
    insert_route_segments(seeded_db, _full_route())
    first = web.get("/route")
    assert first.status_code == 200
    assert first.headers["content-encoding"] == "gzip"

    started = time.perf_counter()
    again = web.get("/route")
    assert time.perf_counter() - started < 1.0
    assert again.content == first.content

    etag = first.headers["etag"]
    not_modified = web.get("/route", headers={"If-None-Match": etag})
    assert not_modified.status_code == 304

    # New segments: a new version, so a new body and ETag.
    extra = {"segment_index": 30_000, "km": 3000.0, "latitude": -33.5, "longitude": 138.6}
    insert_route_segments(seeded_db, [extra])
    changed = web.get("/route", headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag


def test_route_segments_serve_full_resolution_for_a_window_only(seeded_db, web):
    insert_route_segments(seeded_db, _full_route())
    window = web.get("/route/segments?start_km=320&end_km=330")
    assert window.status_code == 200
    features = window.json()["features"]
    assert len(features) == 101
    assert features[0]["geometry"]["type"] == "Point"
    assert features[0]["properties"]["segment_index"] == 3200
    assert features[20]["properties"]["control_stop_name"] == "Katherine"

    assert web.get("/route/segments?start_km=0&end_km=500").status_code == 422
    assert web.get("/route/segments?start_km=50&end_km=10").status_code == 422


def test_route_404_without_segments(seeded_db, web):
    assert web.get("/route").status_code == 404


def test_plan_and_forecast_404_before_there_is_a_plan(web):
    assert web.get("/plan").status_code == 404
    assert web.get("/forecast").status_code == 404


def _forecast_issue(issued_at: datetime, ghi: float, wind_from_deg: float) -> list[dict]:
    """Every 100 km, every 3 hours from the race start to 8 days on."""
    start = datetime(2025, 8, 23, 12, 0, tzinfo=UTC)
    return [
        {
            "issued_at": issued_at,
            "valid_time": start + timedelta(hours=h),
            "km": float(km),
            "ghi_w_m2": ghi,
            "wind_speed_ms": 5.0,
            "wind_dir_deg": wind_from_deg,
            "source": "open-meteo",
        }
        for km in range(0, 3100, 100)
        for h in range(0, 8 * 24, 3)
    ]


def _run_plan_job(web: TestClient) -> dict:
    job_id = web.post(
        "/plan/run", json={"start_km": 0.0, "start_time": "2025-08-24T00:00:00Z", "start_soc": 0.9}
    ).json()["job_id"]
    for _ in range(100):
        body = web.get(f"/jobs/{job_id}").json()
        if body["status"] == "completed":
            return body
        assert body["status"] != "failed", body.get("error")
        time.sleep(0.05)
    raise AssertionError("plan job did not finish")


def test_plan_serves_the_latest_job_result_and_forecast_the_latest_issue(seeded_db, web):
    older = datetime(2025, 8, 23, 0, 0, tzinfo=UTC)
    newer = datetime(2025, 8, 23, 6, 0, tzinfo=UTC)
    insert_weather_forecasts(seeded_db, _forecast_issue(older, ghi=100.0, wind_from_deg=0.0))
    insert_weather_forecasts(seeded_db, _forecast_issue(newer, ghi=900.0, wind_from_deg=180.0))
    job = _run_plan_job(web)

    plan = web.get("/plan")
    assert plan.status_code == 200
    assert plan.json() == job["result"]

    forecast = web.get("/forecast")
    assert forecast.status_code == 200
    data = forecast.json()
    assert data["issue_time_utc"] == "2025-08-23T06:00:00Z"
    assert data["model"] == "open-meteo"
    assert data["plan_id"] == job["plan_id"]
    assert data["km"] == job["result"]["km"]
    assert len(data["ghi_w_m2"]) == len(data["headwind_ms"]) == len(data["km"])
    assert data["clear_sky_share"] == 0.0
    assert set(data["ghi_w_m2"]) == {900.0}  # the newer issue only
    # Wind from the south, car driving south: headwind, so positive.
    assert sum(data["headwind_ms"]) / len(data["headwind_ms"]) > 3.0

    # More rows for the newest issue: a new version, not the cached response.
    late = [r for r in _forecast_issue(newer, ghi=500.0, wind_from_deg=180.0) if r["km"] == 0.0]
    for r in late:
        r["km"] = 50.0  # between two points: the samples nearest it now read 500
    insert_weather_forecasts(seeded_db, late)
    updated = web.get("/forecast", headers={"If-None-Match": forecast.headers["etag"]})
    assert updated.status_code == 200
    assert 500.0 in updated.json()["ghi_w_m2"]

    # A new plan replaces the cached one.
    second = _run_plan_job(web)
    assert web.get("/plan").json()["plan_id"] == second["plan_id"]
    assert web.get("/forecast").json()["plan_id"] == second["plan_id"]


def test_plan_without_a_job_is_rebuilt_from_its_segments(seeded_db, web):
    times = [datetime(2026, 11, 15, 0, 0, tzinfo=UTC), datetime(2026, 11, 15, 7, 0, tzinfo=UTC)]
    times.append(datetime(2026, 11, 15, 23, 0, tzinfo=UTC))  # 08:30 next morning in Darwin
    save_plan(
        seeded_db,
        {
            "id": "plan-without-job",
            "car_profile_hash": "h",
            "start_km": 0.0,
            "start_time": times[0],
            "safe_under_p10": True,
            "total_time_hours": 23.0,
        },
        [
            {
                "segment_index": i,
                "km": km,
                "target_speed_kmh": 80.0,
                "arrival_time": t,
                "soc_p50": 0.9,
                "soc_p10": 0.8,
                "soc_p90": 0.95,
            }
            for i, (km, t) in enumerate(zip([0.0, 500.0, 600.0], times, strict=True))
        ],
    )
    data = web.get("/plan").json()
    assert data["plan_id"] == "plan-without-job"
    assert data["km"] == [0.0, 500.0, 600.0]
    assert data["time_utc"][0] == "2026-11-15T00:00:00Z"
    assert data["soc"] == [0.9] * 3 and data["soc_p10"] == [0.8] * 3
    assert data["days"] == [
        {"day": 1, "start_km": 0.0, "end_km": 500.0},
        {"day": 2, "start_km": 600.0, "end_km": 600.0},
    ]
    assert [s["kind"] for s in data["stops"]] == ["start", "control_stop", "finish"]  # Katherine at 322
    assert 0.0 < data["min_soc"] < 1.0
