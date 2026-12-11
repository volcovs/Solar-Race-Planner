"""Past races next to the current one: an archived race's plan is shown only when asked for."""

import sqlite3
from datetime import UTC, datetime, timedelta

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
import pytest
from fastapi.testclient import TestClient
from geoalchemy2 import Geometry
from sqlalchemy import create_engine, event, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from solar_race_planner.ingest.forecast_refresh import Result, plan_if_due, store
from solar_race_planner.serve.app import app
from solar_race_planner.storage import access
from solar_race_planner.storage.db import Base, get_db
from solar_race_planner.storage.models import WeatherForecast

sqlite_admin.after_create = lambda *args, **kwargs: None
sqlite_admin.before_create = lambda *args, **kwargs: None


@compiles(Geometry, "sqlite")
def _compile_geom_sqlite(type_, compiler, **kw):
    return "BLOB"


NOW = datetime.now(UTC)
ARCHIVED_START = datetime(2025, 8, 23, 22, 30, tzinfo=UTC)
ARCHIVED_ISSUE = datetime(2025, 8, 22, 8, 0, tzinfo=UTC)


@pytest.fixture
def sessions():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection, _):
        if isinstance(dbapi_connection, sqlite3.Connection):
            for name in ("GeomFromEWKT", "GeomFromWKB", "AsEWKB", "AsBinary"):
                dbapi_connection.create_function(name, 1, lambda x: x)

    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def plan(session, start, created):
    row = {"car_profile_hash": "x", "start_km": 0.0, "start_time": start, "created_at": created}
    return access.save_plan(session, row, []).id


def forecast_row(issued, valid):
    return {"issued_at": issued, "valid_time": valid, "km": 0.0, "source": "test", "ghi_w_m2": 500.0}


def test_an_archived_race_never_replaces_the_current_one(sessions):
    with sessions() as session:
        current = plan(session, NOW + timedelta(days=1), created=NOW - timedelta(hours=2))
        archived = plan(session, ARCHIVED_START, created=NOW)  # made later, for a race long past

        assert access.current_plan(session).id == current
        assert access.select_plan(session, archived).id == archived
        assert access.is_archived(access.get_plan(session, archived))
        assert not access.is_archived(access.get_plan(session, current))
        assert [p.id for p in access.race_plans(session)] == [current, archived]


def test_with_only_an_archived_race_that_is_what_is_shown(sessions):
    with sessions() as session:
        archived = plan(session, ARCHIVED_START, created=NOW)
        assert access.current_plan(session).id == archived


def test_a_plan_is_shown_with_the_forecast_it_was_made_on(sessions):
    with sessions() as session:
        today = NOW.replace(minute=0, second=0, microsecond=0) - timedelta(hours=10)
        store(session, [forecast_row(ARCHIVED_ISSUE, ARCHIVED_START)])
        store(session, [forecast_row(today, NOW)])
        current = access.get_plan(session, plan(session, NOW + timedelta(days=1), created=NOW))
        archived = access.get_plan(session, plan(session, ARCHIVED_START, created=NOW))

        assert access.plan_forecast_issue(session, current) == today
        assert access.plan_forecast_issue(session, archived) == ARCHIVED_ISSUE


def test_the_live_refresh_never_prunes_an_archived_race_forecast(sessions):
    with sessions() as session:
        store(session, [forecast_row(ARCHIVED_ISSUE, ARCHIVED_START)])
        for i in range(10):  # more live issues than are kept
            issued = NOW - timedelta(hours=6 * (10 - i))
            store(session, [forecast_row(issued, issued)], keep_issues=3)
        issues = {access._as_utc(i) for i in session.execute(select(WeatherForecast.issued_at)).scalars()}
    assert ARCHIVED_ISSUE in issues
    assert len(issues) == 3 + 1


def test_an_archived_race_plan_does_not_stop_the_refresh_planning_today(sessions, monkeypatch):
    planned = []
    monkeypatch.setattr(
        "solar_race_planner.serve.job_runner.plan_from_start", lambda _f: planned.append(1) or "j"
    )
    with sessions() as session:
        plan(session, ARCHIVED_START, created=NOW)
    assert plan_if_due(Result("unchanged", NOW), sessions) == "j"
    assert planned == [1]


def test_the_endpoints_take_a_plan_id_and_list_the_races(sessions):
    with sessions() as session:
        current = plan(session, NOW + timedelta(days=1), created=NOW - timedelta(hours=2))
        archived = plan(session, ARCHIVED_START, created=NOW)
    session = sessions()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        races = client.get("/plans").json()
        unknown = client.get("/plan", params={"plan_id": "no-such-plan"})
    finally:
        app.dependency_overrides.clear()
        session.close()

    assert [(r["plan_id"], r["archived"]) for r in races] == [(current, False), (archived, True)]
    assert races[1]["start_time"] == "2025-08-23T22:30:00Z"
    assert unknown.status_code == 404 and unknown.json()["detail"] == "No plan no-such-plan."
