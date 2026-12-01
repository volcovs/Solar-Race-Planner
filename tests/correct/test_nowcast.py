"""Live nowcast: clearness, blend, tuning and the locked days, on small hand-made data"""

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from solar_race_planner.correct.nowcast import blend, clearness, main, nowcast_table, tune
from solar_race_planner.evaluate.baselines import array_power_w, clear_sky, route_position
from solar_race_planner.model.car import CarConfig

CAR_FILE = Path(__file__).parents[2] / "configs" / "car.reference.yaml"
CAR = CarConfig.from_yaml(CAR_FILE)
TZ = "Australia/Darwin"
SEGMENTS = pd.DataFrame(
    {"km_start": [0.0, 100.0], "km_end": [100.0, 200.0], "lat": [-20.0, -21.0], "lon": [134.0, 134.0]}
)


def minutes(n: int) -> pd.DatetimeIndex:
    return pd.date_range("2025-08-24 02:00", periods=n, freq="1min", tz="UTC")


def test_clearness_ignores_short_shading_dips():
    index = minutes(30)
    sky = pd.Series(1000.0, index=index)
    power = sky * 0.8
    power.iloc[-4:-1] = 100.0  # a truck's shadow for three minutes

    known = clearness(power, sky, pd.Series(60.0, index=index), pd.Series(80.0, index=index))

    assert known.iloc[-1] == pytest.approx(0.8)


def test_clearness_skips_low_sun_and_stops_and_is_clipped():
    index = minutes(20)
    sky = pd.Series(1000.0, index=index)
    elevation = pd.Series(60.0, index=index)
    speed = pd.Series(80.0, index=index)

    low_sun = clearness(sky * 0.5, sky, pd.Series(8.0, index=index), speed)
    stopped = clearness(sky * 0.5, sky, elevation, speed * 0)
    bright = clearness(sky * 1.5, sky, elevation, speed)

    assert low_sun.isna().all()
    assert stopped.isna().all()  # a tilted array at a stop would read too bright
    assert bright.iloc[-1] == 1.2


def test_blend_decays_from_the_measurement_to_the_forecast():
    lead = np.array([0.0, 30.0, 120.0, 180.0])

    mixed = blend(
        forecast=np.full(4, 600.0),
        clear_sky=np.full(4, 1000.0),
        clearness=np.full(4, 0.5),
        lead_minutes=lead,
        tau_minutes=30,
    )

    w = np.exp(-lead[:3] / 30)
    assert mixed[:3] == pytest.approx(600 * (1 - w) + 500 * w)
    assert mixed[0] == pytest.approx(500.0)  # now: the measurement
    assert mixed[3] == 600.0  # beyond 2 h: the forecast


def test_blend_keeps_the_forecast_without_a_clearness_and_holds_it_for_tau_inf():
    held = blend(600.0, 1000.0, np.array([np.nan, 0.5]), np.array([30.0, 90.0]), tau_minutes=np.inf)

    assert held.tolist() == [600.0, 500.0]


def test_tune_finds_the_decay_that_made_the_data():
    rng = np.random.default_rng(0)
    n = 400
    table = pd.DataFrame(
        {
            "lead_minutes": rng.choice([15, 30, 60, 90, 120], n),
            "forecast_w": rng.uniform(300, 900, n),
            "clear_sky_w": rng.uniform(800, 1000, n),
            "clearness": rng.uniform(0.2, 1.0, n),
        }
    )
    table["observed_w"] = blend(table.forecast_w, table.clear_sky_w, table.clearness, table.lead_minutes, 45)

    errors = tune(table)

    assert errors.tau_minutes.iloc[0] == 45
    assert errors.rmse.iloc[0] == pytest.approx(0.0, abs=1e-9)


def race(days: pd.DatetimeIndex, clear_fraction: float = 0.7) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Telemetry seeing `clear_fraction` of clear sky, 08:00–17:30 local each day, and a forecast of
    clear sky issued the day before, for points at km 0 and 100."""
    time = pd.DatetimeIndex(
        np.concatenate(
            [
                pd.date_range(pd.Timestamp(d, tz=TZ) + pd.Timedelta("8h"), periods=570, freq="1min")
                for d in days
            ]
        )
    ).tz_convert("UTC")
    km = (np.arange(len(time)) * 80 / 60) % 200
    sky = clear_sky(time, *route_position(km, SEGMENTS))
    telemetry = pd.DataFrame(
        {
            "time_utc": time,
            "km": km,
            "speed_kmh": 80.0,
            "array_w": clear_fraction * array_power_w(CAR, sky.ghi_w_m2).to_numpy(),
        }
    )
    hours = pd.date_range(time.min().floor("h"), time.max().ceil("h") + pd.Timedelta("1h"), freq="1h")
    rows = []
    for point, km_point in [("a", 0.0), ("b", 100.0)]:
        lat, lon = route_position([km_point], SEGMENTS)
        ghi = clear_sky(
            hours - pd.Timedelta("30min"), np.repeat(lat, len(hours)), np.repeat(lon, len(hours))
        ).ghi_w_m2
        rows.append(
            pd.DataFrame(
                {
                    "point_id": point,
                    "km": km_point,
                    "time_utc": hours,
                    "step_minutes": 60,
                    "shortwave_radiation": ghi.to_numpy(),
                }
            ).assign(
                temperature_2m=25.0,
                model="m",
                issue_time_utc=pd.Timestamp(days[0], tz="UTC") - pd.Timedelta("12h"),
            )
        )
    return telemetry, pd.concat(rows, ignore_index=True)


def test_nowcast_table_knows_the_clearness_at_issue_time():
    pytest.importorskip("pvlib")
    telemetry, forecast = race(pd.DatetimeIndex(["2025-08-24"]))

    table = nowcast_table(telemetry, SEGMENTS, CAR, forecast).set_index("issue_time_utc")

    noon = pd.Timestamp("2025-08-24 12:30", tz=TZ).tz_convert("UTC")
    assert table.loc[noon, "clearness"].iloc[0] == pytest.approx(0.7, abs=0.01)
    assert set(table.lead_minutes) == {15, 30, 60, 90, 120}


def write_inputs(tmp_path) -> list[str]:
    telemetry, forecast = race(pd.date_range("2025-08-24", periods=3))
    telemetry.to_parquet(tmp_path / "telemetry.parquet")
    SEGMENTS.to_parquet(tmp_path / "segments.parquet")
    (tmp_path / "fc").mkdir()
    forecast.to_parquet(tmp_path / "fc" / "run.parquet")
    reference = {"locked_days": ["2025-08-26"], "timezone": TZ}  # 24 explore, 25 buffer, 26 locked
    (tmp_path / "race.yaml").write_text(yaml.safe_dump({"reference_race": reference}))
    paths = {"config": "race.yaml", "telemetry": "telemetry.parquet", "segments": "segments.parquet"}
    paths |= {"forecasts": "fc", "model-dir": "models", "eval-dir": "eval"}
    return [
        *(x for flag, p in paths.items() for x in (f"--{flag}", str(tmp_path / p))),
        "--car",
        str(CAR_FILE),
    ]


def test_command_tunes_on_exploring_days_only(tmp_path, capsys):
    pytest.importorskip("pvlib")

    main(write_inputs(tmp_path))

    meta = json.loads((tmp_path / "models" / "nowcast.json").read_text())
    assert meta["exploring_days"] == ["2025-08-24"]
    assert meta["tau_minutes"] is None  # the clearness never changes: hold it for the whole horizon
    evaluation = pd.read_parquet(tmp_path / "eval" / "nowcast.parquet")
    assert set(evaluation.split) == {"explore"}
    assert (
        np.abs(evaluation.nowcast_w - evaluation.observed_w)
        < np.abs(evaluation.forecast_w - evaluation.observed_w)
    ).mean() > 0.9
    assert "LOCKED" not in capsys.readouterr().out


def test_command_opens_locked_days_only_when_asked(tmp_path, capsys):
    pytest.importorskip("pvlib")

    main([*write_inputs(tmp_path), "--open-locked"])

    assert "the LOCKED days" in capsys.readouterr().out
    assert set(pd.read_parquet(tmp_path / "eval" / "nowcast.parquet").split) == {"explore", "locked"}
