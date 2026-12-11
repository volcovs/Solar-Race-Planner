"""Forecast refresh: the last good forecast is always kept, a new one replaces it only when complete"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import geoalchemy2.admin.dialects.sqlite as sqlite_admin
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from geoalchemy2 import Geometry
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from solar_race_planner.ingest.forecast_contract import sample_forecast, validate_file
from solar_race_planner.ingest.forecast_refresh import (
    POINTER,
    Result,
    database_rows,
    ensemble_points,
    ensure_route,
    issued_at,
    main,
    next_refresh,
    plan_if_due,
    read_pointer,
    refresh,
    spread_quantiles,
)
from solar_race_planner.serve.app import app
from solar_race_planner.storage import access
from solar_race_planner.storage.db import Base, get_db
from solar_race_planner.storage.models import WeatherForecast

sqlite_admin.after_create = lambda *args, **kwargs: None
sqlite_admin.before_create = lambda *args, **kwargs: None


@compiles(Geometry, "sqlite")
def _compile_geom_sqlite(type_, compiler, **kw):
    return "BLOB"


POINTS = pd.DataFrame({"point_id": ["km_0000.0", "km_0015.0"], "km": [0.0, 15.0]})
RUN = pd.Timestamp("2025-08-24T00:00", tz="UTC")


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


def forecast(run: pd.Timestamp = RUN, model: str = "ecmwf_ifs") -> pd.DataFrame:
    """A valid forecast table from a model run, fetched 8 h after it started."""
    table = sample_forecast(run + pd.Timedelta(hours=8))
    table = table[table.model == "ecmwf_ifs"].assign(model=model, model_run_utc=run)
    table["model_run_utc"] = table.model_run_utc.astype("datetime64[s, UTC]")
    return table.reset_index(drop=True)


def stored(sessions) -> list[datetime]:
    with sessions() as session:
        return sorted(session.execute(select(WeatherForecast.issued_at).distinct()).scalars())


def test_a_new_forecast_is_written_stored_and_pointed_to(tmp_path, sessions):
    result = refresh(lambda: forecast(), POINTS, tmp_path, sessions)

    assert result.status == "new" and result.rows == 12  # 2 points × 6 hours
    assert validate_file(result.path) == []
    assert read_pointer(tmp_path)["file"] == result.path.name
    assert pd.Timestamp(read_pointer(tmp_path)["issued_at"]) == RUN
    with sessions() as session:
        assert session.execute(select(func.count(WeatherForecast.id))).scalar() == 12


def test_the_same_model_run_again_stores_nothing(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)

    result = refresh(lambda: forecast(), POINTS, tmp_path, sessions)

    assert result.status == "unchanged" and result.issued_at == RUN
    assert len(list(tmp_path.glob("forecast_*.parquet"))) == 1
    assert len(stored(sessions)) == 1


def test_a_failed_fetch_keeps_serving_the_last_good_forecast(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)
    before = (tmp_path / POINTER).read_text()

    def no_signal():
        raise ConnectionError("no signal")

    result = refresh(no_signal, POINTS, tmp_path, sessions)

    assert result.status == "failed" and "no signal" in result.error
    assert result.issued_at == RUN  # still served
    assert (tmp_path / POINTER).read_text() == before
    assert len(stored(sessions)) == 1


def test_an_invalid_forecast_never_replaces_the_good_one(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)
    broken = forecast(RUN + pd.Timedelta(hours=6)).assign(temperature_2m=300.0)  # Kelvin

    result = refresh(lambda: broken, POINTS, tmp_path, sessions)

    assert result.status == "failed" and "temperature_2m" in result.error
    assert pd.Timestamp(read_pointer(tmp_path)["issued_at"]) == RUN
    assert len(list(tmp_path.glob("forecast_*.parquet"))) == 1
    assert len(stored(sessions)) == 1


def test_a_partial_forecast_is_refused(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)
    partial = forecast(RUN + pd.Timedelta(hours=6)).drop(columns="shortwave_radiation")

    assert refresh(lambda: partial, POINTS, tmp_path, sessions).status == "failed"
    assert pd.Timestamp(read_pointer(tmp_path)["issued_at"]) == RUN


def test_if_the_database_fails_nothing_half_stored_is_served(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)

    def disk_full(rows):
        raise RuntimeError("disk full")

    def broken_sessions():
        session = sessions()
        session.add_all = disk_full
        return session

    result = refresh(lambda: forecast(RUN + pd.Timedelta(hours=6)), POINTS, tmp_path, broken_sessions)

    assert result.status == "failed" and "disk full" in result.error
    assert pd.Timestamp(read_pointer(tmp_path)["issued_at"]) == RUN  # the pointer did not move
    assert len(stored(sessions)) == 1


def test_a_newer_run_replaces_the_old_and_old_issues_are_pruned(tmp_path, sessions):
    for i in range(4):
        result = refresh(lambda i=i: forecast(RUN + pd.Timedelta(hours=6 * i)), POINTS, tmp_path, sessions, 3)

    assert result.status == "new"
    assert pd.Timestamp(read_pointer(tmp_path)["issued_at"]) == RUN + pd.Timedelta(hours=18)
    assert len(stored(sessions)) == 3  # the oldest of 4 issues pruned
    assert len(list(tmp_path.glob("forecast_*.parquet"))) == 4  # files are kept


def test_a_reset_database_gets_the_last_good_forecast_back(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)
    with sessions() as session:  # the database is emptied (a new container, a reset addon)
        session.execute(WeatherForecast.__table__.delete())
        session.commit()

    result = refresh(lambda: forecast(), POINTS, tmp_path, sessions)  # no new run yet

    assert result.status == "unchanged"
    assert stored(sessions) == [RUN.to_pydatetime().replace(tzinfo=None)]  # served again


def test_a_lost_pointer_does_not_duplicate_the_forecast(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)
    (tmp_path / POINTER).unlink()  # an empty data folder, the database kept

    assert refresh(lambda: forecast(), POINTS, tmp_path, sessions).status == "new"
    with sessions() as session:
        assert session.execute(select(func.count(WeatherForecast.id))).scalar() == 12  # not 24


def test_database_rows_are_at_route_km_and_never_nan():
    table = forecast()
    table.loc[0, "shortwave_radiation"] = float("nan")  # the planner can't use this hour: left out

    rows = database_rows(table, POINTS, RUN)

    assert len(rows) == 11
    assert {r["km"] for r in rows} == {0.0, 15.0}
    assert all(r["issued_at"] == RUN.to_pydatetime() for r in rows)
    assert all(v == v for r in rows for v in r.values() if isinstance(v, float))  # no NaN
    assert {r["source"] for r in rows} == {"open-meteo ecmwf_ifs"}


def test_quantile_bands_go_to_the_database():
    table = forecast().assign(ghi_p10=50.0, ghi_p50=100.0, ghi_p90=150.0)

    row = database_rows(table, POINTS, RUN)[0]

    assert (row["ghi_p10"], row["ghi_p50"], row["ghi_p90"]) == (50.0, 100.0, 150.0)


def test_issued_at_is_the_model_run_or_the_fetch_time():
    assert issued_at(forecast()) == RUN
    unknown = forecast()
    unknown["model_run_utc"] = pd.Series(pd.NaT, index=unknown.index, dtype="datetime64[s, UTC]")
    assert issued_at(unknown) == RUN + pd.Timedelta(hours=8)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2025-08-24T07:59", "2025-08-24T08:00"),  # the 00 UTC run, public 8 h later
        ("2025-08-24T08:00", "2025-08-24T14:00"),
        ("2025-08-24T21:00", "2025-08-25T02:00"),  # the 18 UTC run, after midnight
    ],
)
def test_refreshes_come_after_each_model_run(now, expected):
    when = next_refresh(datetime.fromisoformat(now).replace(tzinfo=UTC), timedelta(hours=8))

    assert when == datetime.fromisoformat(expected).replace(tzinfo=UTC)


def test_the_loop_retries_soon_after_a_failure(tmp_path, monkeypatch):
    points = tmp_path / "points.parquet"
    POINTS.assign(lat=-12.4, lon=130.8).to_parquet(points)
    segments = tmp_path / "segments.parquet"
    pd.DataFrame({"segment_id": [0], "km_start": [0.0], "km_end": [0.1], "heading_deg": [180.0]}).to_parquet(
        segments
    )

    def failing_fetch(*_args):
        def fetch():
            raise ConnectionError("no signal")

        return fetch

    monkeypatch.setattr("solar_race_planner.ingest.forecast_refresh.live_fetch", failing_fetch)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        main(
            [
                "--points",
                str(points),
                "--segments",
                str(segments),
                "--out",
                str(tmp_path),
                "--no-db",
                "--loop",
            ],
            sleep,
        )

    assert all(0 < s <= 30 * 60 for s in sleeps)  # at most 30 min, not the next run 6 h away


def test_one_refresh_exits_non_zero_when_it_fails(tmp_path, monkeypatch):
    points = tmp_path / "points.parquet"
    POINTS.assign(lat=-12.4, lon=130.8).to_parquet(points)
    segments = tmp_path / "segments.parquet"
    pd.DataFrame({"segment_id": [0], "km_start": [0.0], "km_end": [0.1], "heading_deg": [180.0]}).to_parquet(
        segments
    )
    monkeypatch.setattr(
        "solar_race_planner.ingest.forecast_refresh.live_fetch",
        lambda *_: lambda: (_ for _ in ()).throw(ConnectionError("no signal")),
    )

    with pytest.raises(SystemExit) as stopped:
        main(["--points", str(points), "--segments", str(segments), "--out", str(tmp_path), "--no-db"])

    assert stopped.value.code == 1


def test_the_api_says_how_old_the_forecast_is(sessions):
    session = sessions()
    app.dependency_overrides[get_db] = lambda: session
    try:
        client = TestClient(app)
        assert client.get("/forecast/status").json() == {"issue_time_utc": None, "age_hours": None}

        issued = datetime.now(UTC) - timedelta(hours=5)
        session.add(WeatherForecast(issued_at=issued, valid_time=issued, km=0.0))
        session.commit()
        status = client.get("/forecast/status").json()
    finally:
        app.dependency_overrides.clear()
        session.close()

    assert status["issue_time_utc"].endswith("Z")
    assert status["age_hours"] == pytest.approx(5, abs=0.05)


def test_the_pointer_is_plain_json(tmp_path, sessions):
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)

    info = json.loads((tmp_path / POINTER).read_text())

    assert set(info) == {"file", "issued_at", "rows", "written_at"}


# ---------------------------------------------------------------- planning after a refresh


def test_a_new_forecast_plans_the_race_from_the_start(tmp_path, sessions, monkeypatch):
    # After a new forecast the race is planned from km 0 at SRP_RACE_START, as a stored plan job,
    # so GET /plan shows a plan on the latest forecast. (No route stored: the race config's corridor.)
    monkeypatch.setenv("SRP_RACE_START", "2025-08-24T08:00+09:30")
    refresh(lambda: forecast(), POINTS, tmp_path, sessions)

    job_id = plan_if_due(Result("new", RUN), sessions)

    with sessions() as session:
        job = access.get_job(session, job_id)
        assert job.status == "completed" and job.plan_id == access.latest_plan_id(session)
        assert job.result["start_time"] == "2025-08-23T22:30:00Z"
        assert job.result["inputs"]["start_km"] == 0.0


def test_planning_waits_for_a_new_forecast_unless_there_is_no_plan(sessions, monkeypatch):
    planned = []
    monkeypatch.setattr(
        "solar_race_planner.serve.job_runner.plan_from_start", lambda _f: planned.append(1) or "j"
    )

    assert plan_if_due(Result("failed"), sessions) is None  # no forecast at all: nothing to plan on
    assert plan_if_due(Result("unchanged", RUN), sessions) == "j"  # a forecast but no plan yet
    with sessions() as session:
        tomorrow = datetime.now(UTC) + timedelta(days=1)  # the current race's plan (not an archived race's)
        plan = {"car_profile_hash": "x", "start_km": 0.0, "start_time": tomorrow, "status": "completed"}
        access.save_plan(session, plan, [])
    assert plan_if_due(Result("unchanged", RUN), sessions) is None  # same forecast, plan exists
    assert plan_if_due(Result("new", RUN), sessions) == "j"
    assert len(planned) == 2


def test_a_failed_plan_does_not_stop_the_refresh(sessions, monkeypatch, caplog):
    def broken(_factory):
        raise RuntimeError("planner down")

    monkeypatch.setattr("solar_race_planner.serve.job_runner.plan_from_start", broken)
    assert plan_if_due(Result("new", RUN), sessions) is None
    assert "planning after the refresh failed" in caplog.text


def test_the_race_start_is_srp_race_start_else_the_next_race_morning(monkeypatch):
    from solar_race_planner.serve.job_runner import race_start

    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)  # 21:30 in Darwin
    monkeypatch.delenv("SRP_RACE_START", raising=False)
    assert race_start(now) == datetime(2026, 12, 10, 22, 30, tzinfo=UTC)  # 08:00 next morning
    monkeypatch.setenv("SRP_RACE_START", "2026-12-14T08:00+09:30")
    assert race_start(now) == datetime(2026, 12, 13, 22, 30, tzinfo=UTC)
    monkeypatch.setenv("SRP_RACE_START", "2026-12-14T08:00")
    with pytest.raises(ValueError, match="needs a zone"):
        race_start(now)


def test_a_new_database_gets_the_route_from_the_committed_segments(tmp_path, sessions):
    # A fresh deployment has no route: the refresh loads it from data/route/segments.parquet (in the
    # image), once. The first 20 segments stand in for the route here.
    segments = tmp_path / "segments.parquet"
    pd.read_parquet("data/route/segments.parquet").head(20).to_parquet(segments)

    assert ensure_route(sessions, segments) == 20
    assert ensure_route(sessions, segments) == 0  # already there: nothing loaded again
    with sessions() as session:
        assert len(access.get_route_segments(session)) == 20


def test_the_ensemble_is_fetched_at_every_other_regular_point_and_every_named_one():
    points = pd.DataFrame(
        {
            "point_id": [f"p{i}" for i in range(7)],
            "km": [0.0, 15.0, 30.0, 45.0, 60.0, 75.0, 90.0],
            "kind": ["start", "regular", "regular", "town", "regular", "regular", "finish"],
        }
    )
    assert ensemble_points(points).point_id.tolist() == ["p0", "p1", "p3", "p4", "p6"]


def test_each_point_gets_the_quantiles_of_the_nearest_fetched_point():
    points = pd.DataFrame({"point_id": ["a", "b", "c"], "km": [0.0, 14.0, 30.0]})
    fetched = points.iloc[[0, 2]]
    quantiles = pd.DataFrame(
        {"point_id": ["a", "c"], "time_utc": [RUN, RUN], "model": ["ens", "ens"], "ghi_p10": [100.0, 300.0]}
    )
    spread = spread_quantiles(quantiles, points, fetched).set_index("point_id").ghi_p10
    assert spread.to_dict() == {"a": 100.0, "b": 100.0, "c": 300.0}  # b is 14 km from a, 16 from c
