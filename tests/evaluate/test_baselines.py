"""Persistence, clear-sky and forecast baselines on small hand-made series"""

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from solar_race_planner.evaluate.baselines import (
    baseline_table,
    clear_sky,
    forecast_array_w,
    main,
    persistence,
    route_position,
)
from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import array_power_w

CAR_FILE = Path(__file__).parents[2] / "configs" / "car.reference.yaml"
CAR = CarConfig.from_yaml(CAR_FILE)

# A straight 200 km stretch heading south in central Australia, as two segments.
SEGMENTS = pd.DataFrame(
    {"km_start": [0.0, 100.0], "km_end": [100.0, 200.0], "lat": [-20.0, -21.0], "lon": [134.0, 134.0]}
)


def ts(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC")


def telemetry() -> pd.DataFrame:
    """1-min telemetry from early morning to after sunset (local time is UTC+9:30), stopped 02:00–02:29."""
    time = pd.date_range("2025-08-23 21:00", "2025-08-24 10:00", freq="1min", tz="UTC")
    stopped = (time >= ts("2025-08-24 02:00")) & (time < ts("2025-08-24 02:30"))
    speed = np.where(stopped, 0.0, 80.0)
    km = np.concatenate([[0.0], np.cumsum(speed[:-1] / 60)]) % 200
    return pd.DataFrame({"time_utc": time, "km": km, "speed_kmh": speed, "array_w": 800.0})


def test_persistence_is_the_mean_of_the_last_hour():
    time = pd.date_range("2025-08-24 00:00", periods=120, freq="1min", tz="UTC")
    power = pd.Series(np.arange(120, dtype=float), index=time)

    persisted = persistence(power)

    assert persisted[time[90]] == pytest.approx(np.mean(np.arange(31, 91)))  # 00:31 to 01:30
    assert persisted[time[0]] == 0.0


def test_route_position_interpolates_between_segment_midpoints():
    lat, lon = route_position([50.0, 100.0, 150.0], SEGMENTS)

    assert lat == pytest.approx([-20.0, -20.5, -21.0])
    assert lon == pytest.approx([134.0, 134.0, 134.0])


def test_clear_sky_is_bright_at_noon_and_zero_at_night():
    pytest.importorskip("pvlib")
    times = pd.DatetimeIndex([ts("2025-08-24 03:00"), ts("2025-08-24 15:00")])

    sky = clear_sky(times, [-20.0, -20.0], [134.0, 134.0])

    assert sky.ghi_w_m2.iloc[0] > 700
    assert sky.elevation_deg.iloc[0] > 50
    assert sky.ghi_w_m2.iloc[1] == 0
    assert sky.elevation_deg.iloc[1] < 0


def test_baseline_table_issues_every_30_min_for_each_lead():
    pytest.importorskip("pvlib")
    table = baseline_table(telemetry(), SEGMENTS, CAR)

    assert sorted(table.lead_minutes.unique()) == [30, 60, 180, 360]
    assert (table.issue_time_utc.dt.minute % 30 == 0).all()
    assert (table.time_utc - table.issue_time_utc == pd.to_timedelta(table.lead_minutes, unit="min")).all()
    # Only valid times with a measurement: nothing past the last telemetry row.
    assert table.time_utc.max() == ts("2025-08-24 10:00")
    assert table.observed_w.notna().all()


def test_baseline_table_excludes_stopped_and_night():
    pytest.importorskip("pvlib")
    table = baseline_table(telemetry(), SEGMENTS, CAR).set_index("time_utc")

    assert not table.loc[ts("2025-08-24 02:00"), "include"].any()  # stopped
    assert not table.loc[ts("2025-08-24 10:00"), "include"].any()  # after sunset
    assert table.loc[ts("2025-08-24 03:00"), "include"].all()


def test_baselines_use_only_what_was_known_at_issue():
    pytest.importorskip("pvlib")
    table = baseline_table(telemetry(), SEGMENTS, CAR)

    # Persistence repeats the last hour for every lead; clear sky depends only on the valid time.
    assert (table.groupby("issue_time_utc").persistence_w.nunique() == 1).all()
    assert (table.groupby("time_utc").clear_sky_w.nunique() == 1).all()
    noon = table[table.time_utc == ts("2025-08-24 03:00")].iloc[0]
    sky = clear_sky(pd.DatetimeIndex([noon.time_utc]), *route_position([noon.km], SEGMENTS))
    assert noon.clear_sky_w == pytest.approx(array_power_w(CAR, sky.ghi_w_m2.iloc[0]))


def forecast() -> pd.DataFrame:
    """Two runs for two points (km 0 and 100), hourly means; the later run is 100 W/m² brighter."""
    rows = []
    for issued, extra in [("2025-08-23 12:00", 0.0), ("2025-08-24 00:00", 100.0)]:
        for point_id, km, ghi in [("a", 0.0, 400.0), ("b", 100.0, 800.0)]:
            for hour, step_ghi in [(1, ghi), (2, ghi + 200.0)]:
                rows.append(
                    {
                        "point_id": point_id,
                        "km": km,
                        "time_utc": ts(f"2025-08-24 0{hour}:00"),
                        "step_minutes": 60,
                        "shortwave_radiation": step_ghi + extra,
                        "temperature_2m": 25.0,
                        "issue_time_utc": pd.Timestamp(issued, tz="UTC").as_unit("s"),
                    }
                )
    return pd.DataFrame(rows)


def test_forecast_uses_the_latest_run_issued_and_the_nearest_point():
    valid = [ts("2025-08-24 01:00")] * 3
    issued = [ts("2025-08-23 23:00"), ts("2025-08-24 00:30"), ts("2025-08-24 00:30")]

    power = forecast_array_w(forecast(), CAR, issued, valid, km=[10.0, 10.0, 90.0])

    # 01:00 is halfway between the step midpoints 00:30 and 01:30.
    assert power == pytest.approx(array_power_w(CAR, np.array([500.0, 600.0, 1000.0])))


def test_forecast_refuses_mixed_models_and_counts_repeated_rows_once():
    valid, issued = [ts("2025-08-24 01:00")], [ts("2025-08-24 00:30")]
    one = forecast().assign(model="a")

    repeated = forecast_array_w(pd.concat([one, one]), CAR, issued, valid, km=[0.0])

    assert repeated == pytest.approx(forecast_array_w(one, CAR, issued, valid, km=[0.0]))
    with pytest.raises(ValueError, match="mixes models"):
        forecast_array_w(pd.concat([one, one.assign(model="b")]), CAR, issued, valid, km=[0.0])


def test_forecast_is_missing_before_any_run_and_outside_the_run():
    valid = [ts("2025-08-24 01:00"), ts("2025-08-24 03:00")]
    issued = [ts("2025-08-23 11:00"), ts("2025-08-24 00:30")]

    power = forecast_array_w(forecast(), CAR, issued, valid, km=[0.0, 0.0])

    assert np.isnan(power).all()


def command_args(tmp_path, forecast_rows: pd.DataFrame) -> list[str]:
    (tmp_path / "fc").mkdir()
    forecast_rows.to_parquet(tmp_path / "fc" / "run.parquet")
    telemetry().to_parquet(tmp_path / "telemetry.parquet")
    SEGMENTS.to_parquet(tmp_path / "segments.parquet")
    files = {"telemetry": "telemetry.parquet", "segments": "segments.parquet", "forecasts": "fc"}
    args = [x for name, file in files.items() for x in (f"--{name}", str(tmp_path / file))]
    return [*args, "--car", str(CAR_FILE), "--out", str(tmp_path / "out.parquet")]


def test_command_scores_baselines_on_all_rows_and_the_forecast_on_its_rows(tmp_path, capsys):
    pytest.importorskip("pvlib")

    main(command_args(tmp_path, forecast()))

    out = capsys.readouterr().out
    assert "on all daylight driving rows" in out
    assert "on rows the forecast covers" in out
    driving = int(pd.read_parquet(tmp_path / "out.parquet").include.sum())
    assert f"of {driving} daylight driving rows" in out


def test_command_explains_a_forecast_issued_after_the_race(tmp_path, capsys):
    pytest.importorskip("pvlib")
    late = forecast().assign(issue_time_utc=ts("2026-01-01 00:00"))

    with pytest.raises(SystemExit, match="issue_time_utc"):
        main(command_args(tmp_path, late))
    assert "on all daylight driving rows" in capsys.readouterr().out  # the other baselines still scored
