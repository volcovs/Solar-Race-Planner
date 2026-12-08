"""Offline tests for plan export endpoints (CSV and printable PDF)."""

import csv
import io
import re
import sqlite3
import zlib
from datetime import UTC, datetime

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from geoalchemy2 import Geometry
from sqlalchemy import create_engine, event
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from solar_race_planner.serve.app import app
from solar_race_planner.serve.services.plan_export import CSV_COLUMNS
from solar_race_planner.storage.access import save_plan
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


def _extract_pdf_page_texts(pdf_bytes: bytes) -> list[str]:
    """Decompress FlateDecode page streams and extract PDF literal text operators."""
    streams = re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.DOTALL)
    pages: list[str] = []
    for raw_stream in streams:
        try:
            content = zlib.decompress(raw_stream).decode("latin-1", errors="replace")
        except zlib.error:
            continue
        if "BT " not in content:
            continue
        tokens = re.findall(r"\(((?:\\.|[^\\)])*)\)\s*Tj", content)
        unescaped = [tok.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\") for tok in tokens]
        pages.append(" ".join(unescaped))
    return pages


def _count_pdf_pages(pdf_bytes: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page(?!s)\b", pdf_bytes))


def _seed_multiday_plan(db_session, plan_id: str = "plan-bwsc-3day") -> str:
    save_plan(
        db_session,
        {
            "id": plan_id,
            "car_profile_hash": "car-sha-9f8e7d6c",
            "start_km": 0.0,
            "start_time": datetime(2025, 8, 23, 22, 30, tzinfo=UTC),  # 08:00 ACST on 2025-08-24
            "start_soc": 1.0,
            "status": "completed",
            "safe_under_p10": False,
            "total_time_hours": 42.0,
            "finish_eta": datetime(2025, 8, 26, 7, 0, tzinfo=UTC),
            "provenance": {
                "git_sha": "abc1234",
                "weather_issued_at": "2025-08-23T18:00:00Z",
                "model_name": "dp_v1",
                "dataset_id": "osm_darwin_adelaide_100m_v1",
            },
        },
        [
            # Day 1 (2025-08-24 ACST): spans UTC midnight (22:30Z -> 08:00 ACST)
            {
                "segment_index": 0,
                "km": 0.0,
                "target_speed_kmh": 80.0,
                "arrival_time": datetime(2025, 8, 23, 22, 30, tzinfo=UTC),
                "soc_p50": 1.0,
                "soc_p10": 0.98,
                "soc_p90": 1.0,
                "solar_power_w": 550.0,
                "motor_power_w": 900.0,
            },
            {
                "segment_index": 3220,
                "km": 322.0,  # Katherine control stop
                "target_speed_kmh": 84.0,
                "arrival_time": datetime(2025, 8, 24, 2, 30, tzinfo=UTC),  # 12:00 ACST
                "soc_p50": 0.85,
                "soc_p10": 0.80,
                "soc_p90": 0.90,
                "solar_power_w": 920.0,
                "motor_power_w": 1050.0,
            },
            {
                "segment_index": 6310,
                "km": 631.0,  # Dunmarra control stop
                "target_speed_kmh": 82.0,
                "arrival_time": datetime(2025, 8, 24, 7, 0, tzinfo=UTC),  # 16:30 ACST
                "soc_p50": 0.68,
                "soc_p10": 0.62,
                "soc_p90": 0.74,
                "solar_power_w": 410.0,
                "motor_power_w": 980.0,
            },
            # Day 2 (2025-08-25 ACST): includes Low SoC checkpoint
            {
                "segment_index": 6311,
                "km": 631.1,
                "target_speed_kmh": 86.0,
                "arrival_time": datetime(2025, 8, 24, 22, 30, tzinfo=UTC),  # 08:00 ACST
                "soc_p50": 0.72,
                "soc_p10": 0.66,
                "soc_p90": 0.78,
                "solar_power_w": 600.0,
                "motor_power_w": 1100.0,
            },
            {
                "segment_index": 9880,
                "km": 988.0,  # Tennant Creek control stop
                "target_speed_kmh": 88.0,
                "arrival_time": datetime(2025, 8, 25, 3, 0, tzinfo=UTC),  # 12:30 ACST
                "soc_p50": 0.45,
                "soc_p10": 0.38,
                "soc_p90": 0.52,
                "solar_power_w": 890.0,
                "motor_power_w": 1220.0,
            },
            {
                "segment_index": 13200,
                "km": 1320.0,
                "target_speed_kmh": 75.0,
                "arrival_time": datetime(2025, 8, 25, 7, 15, tzinfo=UTC),  # 16:45 ACST
                "soc_p50": 0.18,
                "soc_p10": 0.12,
                "soc_p90": 0.25,
                "solar_power_w": 320.0,
                "motor_power_w": 840.0,
            },
            # Day 3 (2025-08-26 ACST)
            {
                "segment_index": 13201,
                "km": 1320.1,
                "target_speed_kmh": 80.0,
                "arrival_time": datetime(2025, 8, 25, 22, 30, tzinfo=UTC),  # 08:00 ACST
                "soc_p50": 0.35,
                "soc_p10": 0.28,
                "soc_p90": 0.42,
                "solar_power_w": 610.0,
                "motor_power_w": 920.0,
            },
            {
                "segment_index": 14960,
                "km": 1496.0,  # Alice Springs control stop
                "target_speed_kmh": 85.0,
                "arrival_time": datetime(2025, 8, 26, 0, 45, tzinfo=UTC),  # 10:15 ACST
                "soc_p50": 0.55,
                "soc_p10": 0.48,
                "soc_p90": 0.62,
                "solar_power_w": 880.0,
                "motor_power_w": 1070.0,
            },
            {
                "segment_index": 18500,
                "km": 1850.0,
                "target_speed_kmh": 83.0,
                "arrival_time": datetime(2025, 8, 26, 7, 0, tzinfo=UTC),  # 16:30 ACST
                "soc_p50": 0.64,
                "soc_p10": 0.57,
                "soc_p90": 0.71,
                "solar_power_w": 450.0,
                "motor_power_w": 1010.0,
            },
        ],
    )
    return plan_id


def test_export_returns_404_when_plan_not_found(client):
    """Both CSV and PDF exports return 404 for unknown IDs and empty latest."""
    for url in (
        "/api/v1/plan/does-not-exist/export.csv",
        "/api/v1/plan/does-not-exist/export.pdf",
        "/api/v1/plan/latest/export.csv",
        "/api/v1/plan/latest/export.pdf",
    ):
        resp = client.get(url)
        assert resp.status_code == 404


def test_csv_export_returns_valid_day_grouped_acst_csv(client, db_session):
    """CSV export sets headers, converts UTC -> ACST, matches control stops, and parses cleanly."""
    plan_id = _seed_multiday_plan(db_session)

    resp = client.get(f"/api/v1/plan/{plan_id}/export.csv")
    assert resp.status_code == 200
    assert resp.headers["content-type"].lower().startswith("text/csv")
    assert "charset=utf-8" in resp.headers["content-type"].lower()
    assert resp.headers["content-disposition"] == f'attachment; filename="plan-{plan_id}.csv"'

    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert len(rows) == 9
    assert tuple(rows[0].keys()) == CSV_COLUMNS

    # Verify Pandas parses cleanly too
    df = pd.read_csv(io.StringIO(resp.text))
    assert list(df.columns) == list(CSV_COLUMNS)
    assert len(df) == 9

    # Segment 0: 2025-08-23T22:30:00Z -> 2025-08-24 08:00:00 ACST (Day 1)
    first = rows[0]
    assert first["day"] == "1"
    assert first["date_local"] == "2025-08-24"
    assert first["time_local"] == "08:00:00 ACST"
    assert first["time_utc"] == "2025-08-23T22:30:00Z"
    assert first["timezone"] == "Australia/Darwin"
    assert first["target_speed_kmh"] == "80.0"
    assert first["soc_pct"] == "100.0"
    assert first["plan_id"] == plan_id
    assert first["forecast_issued_utc"] == "2025-08-23T18:00:00Z"
    assert first["car_profile_hash"] == "car-sha-9f8e7d6c"
    assert first["git_sha"] == "abc1234"

    # Control stops matched from race config
    stops = [r for r in rows if r["is_control_stop"] == "true"]
    assert [s["control_stop_name"] for s in stops] == [
        "Katherine",
        "Dunmarra",
        "Tennant Creek",
        "Alice Springs",
    ]
    assert all(s["control_stop_hold_min"] == "30" for s in stops)
    assert stops[0]["time_local"] == "12:00:00 ACST"
    assert stops[0]["soc_pct"] == "85.0"

    # Latest alias resolves the same plan
    latest_resp = client.get("/api/v1/plan/latest/export.csv")
    assert latest_resp.status_code == 200
    assert latest_resp.text == resp.text


def test_pdf_export_returns_one_page_per_day_with_chase_car_details(client, db_session):
    """PDF export returns valid %PDF- bytes, 1 page per day, ACST labels, stops, and footer."""
    plan_id = _seed_multiday_plan(db_session)

    resp = client.get(f"/api/v1/plan/{plan_id}/export.pdf")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.headers["content-disposition"] == f'attachment; filename="plan-{plan_id}.pdf"'

    pdf_bytes = resp.content
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"%%EOF" in pdf_bytes[-64:]
    assert _count_pdf_pages(pdf_bytes) == 3

    page_texts = _extract_pdf_page_texts(pdf_bytes)
    assert len(page_texts) == 3

    # Page 1: Day 1 summary, Katherine & Dunmarra control stops, ETD, SoC strip, write-ins, footer
    assert "DAY 1 / 3" in page_texts[0]
    assert "ACST" in page_texts[0]
    assert "P10 RISK" in page_texts[0]
    assert "BATTERY SoC PROFILE" in page_texts[0]
    assert "Act. Time" in page_texts[0]
    assert "Act. SoC" in page_texts[0]
    assert "[CONTROL STOP] Katherine" in page_texts[0]
    assert "HOLD 30m" in page_texts[0]
    assert "DEP ETD 12:30" in page_texts[0]
    assert "[CONTROL STOP] Dunmarra" in page_texts[0]
    assert "84.0" in page_texts[0]
    assert "85%" in page_texts[0]
    assert f"Plan: {plan_id}" in page_texts[0]
    assert "Forecast: 2025-08-23T18:00:00Z" in page_texts[0]
    assert "Car: car-sha-9f8e7d6c" in page_texts[0]
    assert "Git: abc1234" in page_texts[0]
    assert "Day 1 of 3" in page_texts[0]

    # Page 2: Day 2, Tennant Creek, and [LOW SoC] badge
    assert "DAY 2 / 3" in page_texts[1]
    assert "[CONTROL STOP] Tennant Creek" in page_texts[1]
    assert "DEP ETD 13:00" in page_texts[1]
    assert "[LOW SoC]" in page_texts[1]
    assert "Day 2 of 3" in page_texts[1]

    # Page 3: Day 3, Alice Springs, provenance footer
    assert "DAY 3 / 3" in page_texts[2]
    assert "[CONTROL STOP] Alice Springs" in page_texts[2]
    assert "DEP ETD 10:45" in page_texts[2]
    assert "Day 3 of 3" in page_texts[2]

    # Latest alias resolves the same plan
    latest_resp = client.get("/api/v1/plan/latest/export.pdf")
    assert latest_resp.status_code == 200
    assert _count_pdf_pages(latest_resp.content) == 3


def test_pdf_export_condenses_dense_day_onto_single_page(client, db_session):
    """A single race day with 200 segments still fits strictly on 1 PDF page."""
    plan_id = "plan-dense-day"
    base_time = datetime(2025, 8, 23, 22, 30, tzinfo=UTC)  # 08:00 ACST
    segments = [
        {
            "segment_index": i * 20,
            "km": float(i * 2),
            "target_speed_kmh": 85.0,
            "arrival_time": base_time.replace(hour=(22 + (i // 30)) % 24, minute=(30 + i) % 60)
            if i < 30
            else datetime(2025, 8, 24, (i - 30) // 60, (i - 30) % 60, tzinfo=UTC),
            "soc_p50": max(0.25, 1.0 - i * 0.003),
            "soc_p10": max(0.20, 0.95 - i * 0.003),
            "soc_p90": 1.0,
        }
        for i in range(200)
    ]
    save_plan(
        db_session,
        {
            "id": plan_id,
            "car_profile_hash": "car-hash-dense",
            "start_km": 0.0,
            "start_time": base_time,
            "start_soc": 1.0,
            "provenance": {"git_sha": "def5678"},
        },
        segments,
    )

    resp = client.get(f"/api/v1/plan/{plan_id}/export.pdf")
    assert resp.status_code == 200
    assert _count_pdf_pages(resp.content) == 1

    pages = _extract_pdf_page_texts(resp.content)
    assert len(pages) == 1
    assert "[CONTROL STOP] Katherine" in pages[0]
    assert "Showing " in pages[0]
    assert "of 200 segments" in pages[0]
    assert "Day 1 of 1" in pages[0]


def test_export_handles_empty_segments_plan(client, db_session):
    """A stored plan with zero segments still produces a valid CSV header and 1-page PDF."""
    plan_id = "plan-empty-segs"
    save_plan(
        db_session,
        {
            "id": plan_id,
            "car_profile_hash": "car-hash-empty",
            "start_km": 0.0,
            "start_time": datetime(2025, 8, 24, 0, 0, tzinfo=UTC),
            "start_soc": 1.0,
            "provenance": {"git_sha": "0000001"},
        },
        [],
    )

    csv_resp = client.get(f"/api/v1/plan/{plan_id}/export.csv")
    assert csv_resp.status_code == 200
    assert list(csv.DictReader(io.StringIO(csv_resp.text))) == []

    pdf_resp = client.get(f"/api/v1/plan/{plan_id}/export.pdf")
    assert pdf_resp.status_code == 200
    assert _count_pdf_pages(pdf_resp.content) == 1
    pages = _extract_pdf_page_texts(pdf_resp.content)
    assert "DAY 1" in pages[0]
    assert "Day 1 of 1" in pages[0]
