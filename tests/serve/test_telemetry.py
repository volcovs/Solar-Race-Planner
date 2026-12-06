"""Offline tests for the live telemetry HTTP endpoint, storage helpers, and CSV-drop ingestion."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
import pytest
from fastapi.testclient import TestClient
from geoalchemy2 import Geometry
from sqlalchemy import create_engine, event
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from solar_race_planner.ingest.telemetry import ingest_telemetry_drop_dir
from solar_race_planner.serve.app import app
from solar_race_planner.storage.access import (
    get_latest_telemetry,
    get_recent_telemetry,
    insert_route_segments,
    save_telemetry_reading,
)
from solar_race_planner.storage.db import Base, get_db

sqlite_admin.after_create = lambda *args, **kwargs: None
sqlite_admin.before_create = lambda *args, **kwargs: None


@compiles(Geometry, "sqlite")
def _compile_geom_sqlite(type_, compiler, **kw):
    return "BLOB"


@pytest.fixture
def db_session():
    """Provide an isolated in-memory SQLite DB wired into FastAPI's get_db dependency."""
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
    app.dependency_overrides[get_db] = lambda: session
    try:
        yield session
    finally:
        app.dependency_overrides.clear()
        session.close()


@pytest.fixture
def client(db_session):
    """FastAPI TestClient backed by the isolated in-memory database."""
    return TestClient(app)


@pytest.fixture
def telemetry_token(monkeypatch):
    """Configure a deterministic test token in TELEMETRY_TOKEN."""
    token = "test-telemetry-token-123"
    monkeypatch.setenv("TELEMETRY_TOKEN", token)
    return token


def test_latest_telemetry_returns_404_when_empty(client):
    response = client.get("/api/v1/telemetry/latest")
    assert response.status_code == 404


def test_post_telemetry_rejected_when_token_missing(client, telemetry_token):
    response = client.post(
        "/api/v1/telemetry",
        json={
            "timestamp": "2026-11-15T10:00:00Z",
            "km": 120.5,
            "soc": 0.85,
            "array_power_w": 950.0,
        },
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer wrong-token"},
        {"X-Telemetry-Token": "wrong-token"},
    ],
)
def test_post_telemetry_rejected_when_token_wrong(client, telemetry_token, headers):
    response = client.post(
        "/api/v1/telemetry",
        headers=headers,
        json={
            "timestamp": "2026-11-15T10:00:00Z",
            "km": 120.5,
            "soc": 0.85,
            "array_power_w": 950.0,
        },
    )
    assert response.status_code == 403


def test_post_telemetry_rejected_when_server_token_unset(client, monkeypatch):
    monkeypatch.delenv("TELEMETRY_TOKEN", raising=False)
    monkeypatch.delenv("SRP_TELEMETRY_TOKEN", raising=False)
    response = client.post(
        "/api/v1/telemetry",
        headers={"Authorization": "Bearer anything"},
        json={
            "timestamp": "2026-11-15T10:00:00Z",
            "km": 120.5,
            "soc": 0.85,
            "array_power_w": 950.0,
        },
    )
    assert response.status_code == 403


def test_post_telemetry_km_and_gps_persist_and_update_latest(client, db_session, telemetry_token):
    insert_route_segments(
        db_session,
        [
            {"segment_index": 1000, "km": 100.0, "latitude": -13.0, "longitude": 131.0},
            {"segment_index": 1500, "km": 150.0, "latitude": -13.5, "longitude": 131.2},
        ],
    )

    # 1. km-based payload via Bearer token
    km_resp = client.post(
        "/api/v1/telemetry",
        headers={"Authorization": f"Bearer {telemetry_token}"},
        json={
            "timestamp": "2026-11-15T09:30:00+00:00",
            "km": 100.0,
            "soc": 0.91,
            "array_power_w": 875.5,
            "speed_kmh": 82.0,
        },
    )
    assert km_resp.status_code == 201
    km_data = km_resp.json()
    assert km_data["reading"]["km"] == pytest.approx(100.0)
    assert km_data["reading"]["battery_soc"] == pytest.approx(0.91)
    assert km_data["reading"]["array_power_w"] == pytest.approx(875.5)
    assert km_data["provenance"]["dataset_id"] == "live_telemetry"

    latest_1 = client.get("/api/v1/telemetry/latest")
    assert latest_1.status_code == 200
    assert latest_1.json()["reading"]["km"] == pytest.approx(100.0)

    # 2. Newer GPS-based payload via X-Telemetry-Token resolves km from route segments
    gps_resp = client.post(
        "/api/v1/telemetry",
        headers={"X-Telemetry-Token": telemetry_token},
        json={
            "timestamp": "2026-11-15T10:15:00Z",
            "lat": -13.501,
            "lon": 131.201,
            "soc": 0.84,
            "array_power_w": 920.0,
        },
    )
    assert gps_resp.status_code == 201
    gps_data = gps_resp.json()
    assert gps_data["reading"]["km"] == pytest.approx(150.0)
    assert gps_data["reading"]["latitude"] == pytest.approx(-13.501)
    assert gps_data["reading"]["longitude"] == pytest.approx(131.201)

    latest_2 = client.get("/api/v1/telemetry/latest")
    assert latest_2.status_code == 200
    assert latest_2.json()["reading"]["battery_soc"] == pytest.approx(0.84)
    assert latest_2.json()["reading"]["km"] == pytest.approx(150.0)

    # 3. Older reading does not overwrite latest state
    older_resp = client.post(
        "/api/v1/telemetry",
        headers={"X-Telemetry-Token": telemetry_token},
        json={
            "timestamp": "2026-11-15T08:00:00Z",
            "km": 50.0,
            "soc": 0.99,
            "array_power_w": 600.0,
        },
    )
    assert older_resp.status_code == 201
    latest_3 = client.get("/api/v1/telemetry/latest")
    assert latest_3.status_code == 200
    assert latest_3.json()["reading"]["km"] == pytest.approx(150.0)


@pytest.mark.parametrize(
    "bad_payload",
    [
        # Missing both km and GPS
        {"timestamp": "2026-11-15T10:00:00Z", "soc": 0.8, "array_power_w": 800.0},
        # Partial GPS (lat without lon)
        {"timestamp": "2026-11-15T10:00:00Z", "lat": -13.5, "soc": 0.8, "array_power_w": 800.0},
        # SoC out of [0.0, 1.0] range
        {"timestamp": "2026-11-15T10:00:00Z", "km": 10.0, "soc": 85.0, "array_power_w": 800.0},
        {"timestamp": "2026-11-15T10:00:00Z", "km": 10.0, "soc": -0.1, "array_power_w": 800.0},
        # Negative array power
        {"timestamp": "2026-11-15T10:00:00Z", "km": 10.0, "soc": 0.8, "array_power_w": -5.0},
        # Invalid timestamp
        {"timestamp": "not-a-timestamp", "km": 10.0, "soc": 0.8, "array_power_w": 800.0},
    ],
)
def test_post_telemetry_invalid_payload_returns_422(client, telemetry_token, bad_payload):
    response = client.post(
        "/api/v1/telemetry",
        headers={"Authorization": f"Bearer {telemetry_token}"},
        json=bad_payload,
    )
    assert response.status_code == 422


def test_csv_drop_ingestion_parses_and_updates_latest_state(client, db_session, tmp_path: Path, monkeypatch):
    drop_dir = tmp_path / "telemetry_drop"
    drop_dir.mkdir()
    csv_file = drop_dir / "race_day_1.csv"
    csv_file.write_text(
        "\n".join(
            [
                "timestamp,km,lat,lon,soc,array_power_w,speed_kmh",
                "2026-11-15T08:00:00Z,10.0,,,0.95,700.0,80.0",
                "2026-11-15T08:05:00Z,,-12.6,131.1,1.5,720.0,81.0",  # invalid soc -> skipped
                "2026-11-15T08:10:00Z,,-12.7,131.2,0.92,890.0,85.0",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("TELEMETRY_DROP_DIR", str(drop_dir))
    inserted = ingest_telemetry_drop_dir(db_session)
    assert inserted == 2

    # Second run is idempotent
    assert ingest_telemetry_drop_dir(db_session) == 0

    latest = get_latest_telemetry(db_session)
    assert latest is not None
    assert latest.latitude == pytest.approx(-12.7)
    assert latest.longitude == pytest.approx(131.2)
    assert latest.battery_soc == pytest.approx(0.92)
    assert latest.array_power_w == pytest.approx(890.0)

    # Accessible via API /latest as well
    resp = client.get("/api/v1/telemetry/latest")
    assert resp.status_code == 200
    assert resp.json()["reading"]["array_power_w"] == pytest.approx(890.0)

    # Recent readings helper returns chronological order
    recent = get_recent_telemetry(db_session, since=datetime(2026, 11, 15, 8, 5, tzinfo=UTC))
    assert len(recent) == 1
    assert recent[0].battery_soc == pytest.approx(0.92)


def test_csv_drop_ingestion_handles_missing_and_empty_folders(db_session, tmp_path: Path, monkeypatch):
    # Unset env var
    monkeypatch.delenv("TELEMETRY_DROP_DIR", raising=False)
    monkeypatch.delenv("SRP_TELEMETRY_DROP_DIR", raising=False)
    assert ingest_telemetry_drop_dir(db_session) == 0

    # Non-existent folder
    monkeypatch.setenv("TELEMETRY_DROP_DIR", str(tmp_path / "does_not_exist"))
    assert ingest_telemetry_drop_dir(db_session) == 0

    # Empty folder
    empty_dir = tmp_path / "empty_drop"
    empty_dir.mkdir()
    assert ingest_telemetry_drop_dir(db_session, empty_dir) == 0


def test_resolve_position_from_km_picks_nearest_segment(db_session):
    insert_route_segments(
        db_session,
        [
            {"segment_index": 100, "km": 10.0, "latitude": -12.5, "longitude": 130.9},
            {"segment_index": 200, "km": 20.0, "latitude": -12.6, "longitude": 131.0},
        ],
    )

    # Below first segment -> picks km=10.0
    r_below = save_telemetry_reading(
        db_session,
        {
            "recorded_at": datetime(2026, 11, 15, 8, 0, tzinfo=UTC),
            "km": 5.0,
            "battery_soc": 0.9,
            "array_power_w": 700.0,
        },
    )
    assert r_below.latitude == pytest.approx(-12.5)
    assert r_below.longitude == pytest.approx(130.9)

    # Between segments, closer to lower (12.0 vs 10.0 / 20.0) -> picks km=10.0
    r_lower = save_telemetry_reading(
        db_session,
        {
            "recorded_at": datetime(2026, 11, 15, 8, 1, tzinfo=UTC),
            "km": 12.0,
            "battery_soc": 0.9,
            "array_power_w": 700.0,
        },
    )
    assert r_lower.latitude == pytest.approx(-12.5)

    # Between segments, closer to upper (18.0 vs 10.0 / 20.0) -> picks km=20.0
    r_upper = save_telemetry_reading(
        db_session,
        {
            "recorded_at": datetime(2026, 11, 15, 8, 2, tzinfo=UTC),
            "km": 18.0,
            "battery_soc": 0.9,
            "array_power_w": 700.0,
        },
    )
    assert r_upper.latitude == pytest.approx(-12.6)

    # Above last segment -> picks km=20.0
    r_above = save_telemetry_reading(
        db_session,
        {
            "recorded_at": datetime(2026, 11, 15, 8, 3, tzinfo=UTC),
            "km": 50.0,
            "battery_soc": 0.9,
            "array_power_w": 700.0,
        },
    )
    assert r_above.latitude == pytest.approx(-12.6)


def test_resolve_position_from_gps_bbox_and_fallback(db_session):
    insert_route_segments(
        db_session,
        [
            {"segment_index": 0, "km": 0.0, "latitude": -12.46, "longitude": 130.84},
            {"segment_index": 1500, "km": 150.0, "latitude": -13.50, "longitude": 131.20},
        ],
    )

    # Within ±0.1° bounding box of km=0.0
    r_near = save_telemetry_reading(
        db_session,
        {
            "recorded_at": datetime(2026, 11, 15, 8, 0, tzinfo=UTC),
            "latitude": -12.48,
            "longitude": 130.85,
            "battery_soc": 0.9,
            "array_power_w": 700.0,
        },
    )
    assert r_near.km == pytest.approx(0.0)

    # Beyond ±0.1° of any segment -> falls back to full SQL nearest lookup
    r_far = save_telemetry_reading(
        db_session,
        {
            "recorded_at": datetime(2026, 11, 15, 8, 5, tzinfo=UTC),
            "latitude": -13.80,
            "longitude": 131.50,
            "battery_soc": 0.88,
            "array_power_w": 750.0,
        },
    )
    assert r_far.km == pytest.approx(150.0)
