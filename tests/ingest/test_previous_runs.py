"""Past forecasts at the stations: request, parsing and cache"""

import hashlib
import json
from datetime import date

import httpx
import pandas as pd
import pytest

from solar_race_planner.ingest import previous_runs
from solar_race_planner.ingest.previous_runs import (
    PREVIOUS_RUNS_URL,
    fetch,
    parse,
    request_params,
    send_with_retry,
)

STATIONS = pd.DataFrame({"station_id": [14015, 23090], "lat": [-12.42, -34.92], "lon": [130.89, 138.6]})
TIMES = ["2025-08-24T00:00", "2025-08-24T01:00"]


def place(models: list[str], suffixed: bool = True) -> dict:
    hourly = {"time": TIMES}
    for i, model in enumerate(models):
        suffix = f"_{model}" if suffixed else ""
        for n in (1, 2):
            hourly[f"shortwave_radiation_previous_day{n}{suffix}"] = [100.0 * n + i, None]
            hourly[f"cloud_cover_previous_day{n}{suffix}"] = [10.0 * n, None]
    return {"hourly": hourly}


def test_request_asks_every_lead_for_every_station():
    params = request_params(STATIONS, date(2025, 8, 1), date(2025, 8, 31), ["a", "b"], [1, 2])

    assert params["latitude"] == "-12.4200,-34.9200"
    assert params["hourly"].split(",") == [
        "shortwave_radiation_previous_day1",
        "cloud_cover_previous_day1",
        "shortwave_radiation_previous_day2",
        "cloud_cover_previous_day2",
    ]
    assert params["models"] == "a,b"
    assert (params["start_date"], params["end_date"]) == ("2025-08-01", "2025-08-31")


def test_parse_makes_one_row_per_station_hour_model_and_lead():
    table = parse([place(["a", "b"]), place(["a", "b"])], [14015, 23090], ["a", "b"], [1, 2])

    # The second hour has no value (not covered by the run) and is dropped.
    assert len(table) == 2 * 2 * 2
    row = table[(table.station_id == 23090) & (table.model == "b") & (table.lead_days == 2)].iloc[0]
    assert row.shortwave_radiation == 201.0
    assert row.cloud_cover == 20.0
    assert row.time_utc == pd.Timestamp("2025-08-24 00:00", tz="UTC")
    assert row.step_minutes == 60


def test_parse_reads_unsuffixed_names_for_one_model_and_one_place():
    table = parse(place(["a"], suffixed=False), [14015], ["a"], [1, 2])

    assert table.shortwave_radiation.tolist() == [100.0, 200.0]


def test_parse_refuses_a_wrong_number_of_places():
    with pytest.raises(ValueError, match="expected 2 places"):
        parse([place(["a"], suffixed=False)], [14015, 23090], ["a"], [1, 2])


def test_fetch_reads_the_cache_without_the_network(tmp_path, monkeypatch):
    start, end = date(2025, 8, 24), date(2025, 8, 24)
    params = request_params(STATIONS, start, end, ["a", "b"], [1, 2])
    url = str(httpx.Request("GET", PREVIOUS_RUNS_URL, params=params).url)
    cache = tmp_path / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.json"
    cache.write_text(json.dumps([place(["a", "b"]), place(["a", "b"])]))
    monkeypatch.setattr(httpx.Client, "send", lambda *_: pytest.fail("used the network"))

    table = fetch(STATIONS, start, end, tmp_path, models=["a", "b"], lead_days=[1, 2])

    assert len(table) == 8


def test_send_retries_rate_limits_then_succeeds(monkeypatch):
    request = httpx.Request("GET", PREVIOUS_RUNS_URL)
    replies = iter([httpx.Response(429, request=request), httpx.Response(200, request=request, json={})])
    waits = []
    monkeypatch.setattr(httpx.Client, "send", lambda *_: next(replies))
    monkeypatch.setattr(previous_runs.time, "sleep", waits.append)

    assert send_with_retry(request).status_code == 200
    assert waits == [1]


def test_send_gives_up_after_the_last_attempt(monkeypatch):
    request = httpx.Request("GET", PREVIOUS_RUNS_URL)
    monkeypatch.setattr(httpx.Client, "send", lambda *_: httpx.Response(503, request=request))
    monkeypatch.setattr(previous_runs.time, "sleep", lambda _: None)

    with pytest.raises(httpx.HTTPStatusError):
        send_with_retry(request, attempts=3)
