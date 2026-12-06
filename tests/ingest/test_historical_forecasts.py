"""Historical forecasts for the reference race, against a mocked Open-Meteo"""

from datetime import date, timedelta
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from solar_race_planner.ingest.historical_forecasts import (
    COLUMNS,
    HISTORICAL_FORECAST_URL,
    PREVIOUS_RUNS_URL,
    VARIANTS,
    Point,
    date_chunks,
    fetch_variant,
    load_points,
    main,
    publish_delay,
    run_times,
)
from solar_race_planner.ingest.open_meteo import OUTPUT_COLUMNS, WEATHER_VARIABLES

POINTS = [Point("km_0000.0", 0.0, -12.46, 130.84), Point("km_0985.8", 985.8, -19.65, 134.19)]
EVENING, MORNING = VARIANTS
RACE_DAYS = (date(2025, 8, 24), date(2025, 8, 25))


class FakeArchive:
    """Answers like Open-Meteo's archives: hourly values for every asked variable and day.
    `status` lists the HTTP codes to answer with first; `drop` names a variable to leave out."""

    def __init__(self, status: list[int] | None = None, drop: str | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status = list(status or [])
        self.drop = drop

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status:
            return httpx.Response(self.status.pop(0))
        params = request.url.params
        first, last = date.fromisoformat(params["start_date"]), date.fromisoformat(params["end_date"])
        hours = pd.date_range(f"{first}T00:00", f"{last}T23:00", freq="h").strftime("%Y-%m-%dT%H:%M")
        variables = [v for v in params["hourly"].split(",") if not (self.drop and v.startswith(self.drop))]
        items = [
            {"hourly": {"time": list(hours), **{v: [float(i)] * len(hours) for i, v in enumerate(variables)}}}
            for _ in params["latitude"].split(",")
        ]
        return httpx.Response(200, json=items[0] if len(items) == 1 else items)


def fetch(variant, window=RACE_DAYS, tmp_path=None, archive=None, points=POINTS):
    archive = archive or FakeArchive()
    client = httpx.Client(transport=httpx.MockTransport(archive))
    forecast = fetch_variant(
        variant, points, window, cache_dir=tmp_path, http_client=client, sleep=lambda _: None
    )
    return forecast, archive


def test_evening_before_asks_the_previous_runs_api_for_day1_values():
    forecast, archive = fetch(EVENING)

    url = archive.requests[0].url
    assert str(url).startswith(PREVIOUS_RUNS_URL)
    assert url.params["hourly"].split(",") == [f"{v}_previous_day1" for v in WEATHER_VARIABLES]
    assert url.params["start_date"] == "2025-08-24" and url.params["end_date"] == "2025-08-25"
    assert url.params["wind_speed_unit"] == "ms" and url.params["timezone"] == "UTC"
    assert url.params["models"] == "best_match"
    assert forecast.shortwave_radiation.eq(0.0).all()  # the suffix is gone from the names


def test_morning_of_asks_the_historical_forecast_api_with_plain_names():
    _, archive = fetch(MORNING)

    url = archive.requests[0].url
    assert str(url).startswith(HISTORICAL_FORECAST_URL)
    assert url.params["hourly"].split(",") == list(WEATHER_VARIABLES)


def test_the_files_have_the_live_forecast_columns_plus_km():
    forecast, _ = fetch(EVENING)

    assert list(forecast.columns) == [*OUTPUT_COLUMNS, "km"]
    assert list(COLUMNS) == [*OUTPUT_COLUMNS, "km"]
    assert set(forecast.km) == {0.0, 985.8}
    assert (forecast.step_minutes == 60).all() and (forecast.model == "best_match").all()
    assert str(forecast.time_utc.dtype) == "datetime64[s, UTC]"


def test_evening_before_runs_started_at_least_24_hours_ahead_on_the_6_hour_cycle():
    forecast, _ = fetch(EVENING)

    lead_h = (forecast.time_utc - forecast.model_run_utc).dt.total_seconds() / 3600
    assert lead_h.between(24, 29).all()
    assert (forecast.model_run_utc.dt.hour % 6 == 0).all()


def test_issue_time_is_when_the_run_was_published_not_when_it_started():
    forecast, _ = fetch(EVENING)  # best_match: the slowest model's delay, 8 h

    assert ((forecast.issue_time_utc - forecast.model_run_utc) == pd.Timedelta(hours=8)).all()
    public_lead_h = (forecast.time_utc - forecast.issue_time_utc).dt.total_seconds() / 3600
    assert public_lead_h.between(16, 21).all()  # still known well before the hour: a day-ahead plan


def test_morning_of_values_were_mostly_public_only_after_their_hour():
    forecast, _ = fetch(MORNING)

    public_lead_h = (forecast.time_utc - forecast.issue_time_utc).dt.total_seconds() / 3600
    assert (public_lead_h < 0).all()  # runs 1-6 h ahead, published 8 h after their start


def test_each_model_has_its_publish_delay_and_it_can_be_set():
    assert publish_delay("gfs_seamless") == pd.Timedelta(hours=5)
    assert publish_delay("ecmwf_ifs") == pd.Timedelta(hours=8)
    assert publish_delay("best_match") == publish_delay("some_new_model") == pd.Timedelta(hours=8)

    client = httpx.Client(transport=httpx.MockTransport(FakeArchive()))
    forecast = fetch_variant(EVENING, POINTS, RACE_DAYS, http_client=client, delay=pd.Timedelta(hours=3))
    assert ((forecast.issue_time_utc - forecast.model_run_utc) == pd.Timedelta(hours=3)).all()


def test_each_variant_gets_its_own_folder_so_readers_never_mix_them(tmp_path, monkeypatch):
    from solar_race_planner.evaluate.baselines import read_forecasts

    points = tmp_path / "forecast_points.parquet"
    pd.DataFrame({"point_id": ["a"], "km": [0.0], "lat": [-12.4], "lon": [130.8]}).to_parquet(points)
    config = tmp_path / "race.yaml"
    config.write_text("reference_race: {first_day: 2025-08-24, last_day: 2025-08-24, window_days: 0}\n")
    archive = FakeArchive()
    real_client = httpx.Client
    monkeypatch.setattr(
        "solar_race_planner.ingest.historical_forecasts.httpx.Client",
        lambda **_: real_client(transport=httpx.MockTransport(archive)),
    )
    out = tmp_path / "historical"

    main(["--config", str(config), "--points", str(points), "--out", str(out)])

    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*.parquet")) == [
        "evening_before/forecast.parquet",
        "morning_of/forecast.parquet",
    ]
    assert read_forecasts(out, None) is None  # the default folder no longer mixes the two
    assert len(read_forecasts(out / "evening_before", None)) == 24


def test_morning_of_runs_started_1_to_6_hours_ahead():
    forecast, _ = fetch(MORNING)

    lead_h = (forecast.time_utc - forecast.model_run_utc).dt.total_seconds() / 3600
    assert lead_h.between(1, 6).all()


def test_run_times_never_fall_after_the_valid_time_minus_the_lead():
    times = pd.Series(pd.to_datetime(["2025-08-24T00:00", "2025-08-24T06:00", "2025-08-24T07:00"], utc=True))

    runs = run_times(times, pd.Timedelta(hours=1))

    expected = pd.to_datetime(["2025-08-23T18:00", "2025-08-24T00:00", "2025-08-24T06:00"], utc=True)
    assert runs.tolist() == list(expected)


def test_one_run_holds_several_hours_so_back_tests_can_interpolate():
    forecast, _ = fetch(EVENING)

    hours_per_run = forecast.groupby(["model_run_utc", "point_id"]).size()
    assert (hours_per_run == 6).sum() > 0


def test_every_hour_of_the_window_comes_back_once_per_point():
    window = (date(2025, 7, 27), date(2025, 9, 26))  # 62 days, asked in chunks

    forecast, archive = fetch(EVENING, window)

    assert len(archive.requests) == len(date_chunks(*window, 14)) == 5
    assert len(forecast) == 62 * 24 * len(POINTS)
    assert not forecast.duplicated(["point_id", "time_utc"]).any()
    assert forecast.time_utc.min() == pd.Timestamp("2025-07-27T00:00", tz="UTC")
    assert forecast.time_utc.max() == pd.Timestamp("2025-09-26T23:00", tz="UTC")


def test_many_points_are_split_into_requests_of_60():
    points = [Point(f"p{i:03d}", float(i), -20.0, 134.0) for i in range(130)]

    forecast, archive = fetch(MORNING, points=points)

    assert len(archive.requests) == 3
    assert forecast.point_id.nunique() == 130


def test_date_chunks_cover_the_window_without_gaps():
    chunks = date_chunks(date(2025, 7, 27), date(2025, 9, 26), 14)

    assert chunks[0][0] == date(2025, 7, 27) and chunks[-1][1] == date(2025, 9, 26)
    for (_, end), (start, _) in zip(chunks, chunks[1:], strict=False):
        assert start == end + timedelta(days=1)
    assert all((b - a).days < 14 for a, b in chunks)


def test_archive_responses_are_cached_for_good(tmp_path):
    archive = FakeArchive()
    fetch(EVENING, tmp_path=tmp_path, archive=archive)
    fetch(EVENING, tmp_path=tmp_path, archive=archive)

    assert len(archive.requests) == 1


def test_busy_servers_are_retried():
    forecast, archive = fetch(EVENING, archive=FakeArchive(status=[429, 503]))

    assert len(archive.requests) == 3
    assert len(forecast) == 2 * 24 * len(POINTS)


def test_a_variable_the_archive_lacks_is_nan_not_zero():
    forecast, _ = fetch(EVENING, archive=FakeArchive(drop="wind_gusts_10m"))

    assert forecast.wind_gusts_10m.isna().all()
    assert forecast.shortwave_radiation.notna().all()


def test_one_point_answers_are_read_too():
    forecast, _ = fetch(EVENING, points=POINTS[:1])

    assert len(forecast) == 2 * 24
    assert np.isclose(forecast.km.unique(), [0.0]).all()


def test_points_are_read_from_the_forecast_points_file(tmp_path: Path):
    path = tmp_path / "forecast_points.parquet"
    frame = {
        "point_id": ["km_0000.0", "km_0015.0"],
        "km": [0.0, 15.0],
        "lat": [-12.4, -12.5],
        "lon": [130.8, 130.9],
    }
    pd.DataFrame(frame).to_parquet(path)

    assert load_points(path) == [
        Point("km_0000.0", 0.0, -12.4, 130.8),
        Point("km_0015.0", 15.0, -12.5, 130.9),
    ]


@pytest.mark.live
def test_live_archives_have_the_reference_race():
    point = [Point("tennant", 985.8, -19.65, 134.19)]
    for variant in VARIANTS:
        forecast = fetch_variant(variant, point, (date(2025, 8, 24), date(2025, 8, 24)))
        assert len(forecast) == 24
        assert forecast[list(WEATHER_VARIABLES)].notna().all().all()
