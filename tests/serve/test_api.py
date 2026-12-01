import importlib
import sqlite3
from datetime import UTC, datetime
from unittest.mock import MagicMock

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
import pytest
from fastapi.testclient import TestClient
from geoalchemy2 import Geometry
from sqlalchemy import create_engine, event
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from solar_race_planner import __version__
from solar_race_planner.serve import app as app_module
from solar_race_planner.storage.access import (
    insert_route_segments,
    insert_weather_forecasts,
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


def test_plan_run_returns_501_not_implemented():
    """POST /api/v1/plan/run returns 501 rather than fake queued plan data."""
    response = client.post(
        "/api/v1/plan/run",
        json={"start_time": "2026-11-15T08:00:00Z"},
    )
    assert response.status_code == 501


@pytest.fixture
def seeded_db():
    """Provide an in-memory SQLite session wired into FastAPI's get_db override."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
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
