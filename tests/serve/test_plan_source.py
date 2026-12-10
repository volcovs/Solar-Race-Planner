"""The assistant on real data: answers from the latest stored plan, what-ifs from the planner."""

import sqlite3

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
import pytest
from fastapi.testclient import TestClient
from geoalchemy2 import Geometry
from sqlalchemy import create_engine, event
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from solar_race_planner.assistant.assistant import offline
from solar_race_planner.assistant.sample import Scenario
from solar_race_planner.assistant.tools import ToolError
from solar_race_planner.serve import app as app_module
from solar_race_planner.serve.job_runner import plan_from_start
from solar_race_planner.serve.plan_source import StoredPlanSource
from solar_race_planner.storage import access
from solar_race_planner.storage.db import Base, get_db

sqlite_admin.after_create = lambda *args, **kwargs: None
sqlite_admin.before_create = lambda *args, **kwargs: None


@compiles(Geometry, "sqlite")
def _compile_geom_sqlite(type_, compiler, **kw):
    return "BLOB"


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


@pytest.fixture(scope="module")
def planned():
    # One real plan (the race config's corridor under a clear sky: no route or forecast stored),
    # made the way the forecast service makes it, shared by the tests below
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection, _):
        if isinstance(dbapi_connection, sqlite3.Connection):
            for name in ("GeomFromEWKT", "GeomFromWKB", "AsEWKB", "AsBinary"):
                dbapi_connection.create_function(name, 1, lambda x: x)

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SRP_RACE_START", "2025-08-24T08:00+09:30")
        plan_from_start(factory)
    with factory() as session:
        plan = access.get_plan_job_result(session, access.latest_plan_id(session))
    return factory, plan


def test_without_a_plan_the_tools_say_so(sessions):
    with sessions() as session:
        source = StoredPlanSource(session)
        for call in (source.summary, lambda: source.conditions_at(100.0)):
            with pytest.raises(ToolError, match="no plan yet"):
                call()


def test_the_summary_is_the_latest_plans(planned):
    factory, plan = planned
    with factory() as session:
        summary = StoredPlanSource(session).summary()

    assert summary["sample"] is False
    assert summary["race_days"] == len(plan["days"])
    assert summary["average_speed_kmh"] == round(plan["cruise_kmh"], 1)
    assert summary["finish_soc_pct"] == round(100 * plan["soc"][-1], 1)
    assert summary["lowest_soc_pct"] == round(100 * min(plan["soc"]), 1)
    assert summary["safe_under_p10"] == plan["safe_under_p10"]
    assert summary["start_local"] == "2025-08-24 08:00"


def test_conditions_at_a_km_are_the_plans_there(planned):
    factory, plan = planned
    with factory() as session:
        c = StoredPlanSource(session).conditions_at(1200.4)
        with pytest.raises(ToolError, match="between"):
            StoredPlanSource(session).conditions_at(99_999.0)

    i = max(i for i, km in enumerate(plan["km"]) if km <= 1200.4)
    assert c["km"] == plan["km"][i]
    assert c["planned_speed_kmh"] == round(plan["speed_kmh"][i], 1)
    assert c["battery_soc_pct"] == round(100 * plan["soc"][i], 1)
    assert c["battery_soc_p10_pct"] == round(100 * plan["soc_p10"][i], 1)
    assert "sunlight_w_m2" not in c  # no forecast stored: no sunlight to quote


def test_a_what_if_is_planned_again_and_compared(planned):
    factory, plan = planned
    with factory() as session:
        result = StoredPlanSource(session).scenario(Scenario(start_soc=0.6), at_km=[500.0])

    assert result["sample"] is False
    assert result["current_plan"]["finish_soc_pct"] == round(100 * plan["soc"][-1], 1)
    after = result["scenario_plan"]
    assert after["finish_local"] >= result["current_plan"]["finish_local"]  # less battery: not sooner
    assert result["at_km"][0]["scenario_soc_pct"] < result["at_km"][0]["current_soc_pct"]


def test_the_offline_answer_quotes_the_real_plan(planned):
    factory, plan = planned
    with factory() as session:
        reply = offline("Give me a summary of the plan", StoredPlanSource(session), "test")
    assert reply.grounded and not reply.sample
    assert f"{len(plan['days'])} days" in reply.answer


def test_the_endpoint_answers_from_the_database(planned, monkeypatch):
    factory, _ = planned
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    session = factory()
    app_module.app.dependency_overrides[get_db] = lambda: session
    try:
        body = TestClient(app_module.app).post("/assistant", json={"question": "Why at km 1200?"}).json()
    finally:
        app_module.app.dependency_overrides.clear()
        session.close()
    assert body["mode"] == "offline" and body["grounded"] and not body["sample"]
    assert body["tool_calls"][0]["tool"] == "get_conditions_at_km"
