"""Daily GHI bias correction: training table, day split and leakage, on small hand-made data"""

import json

import numpy as np
import pandas as pd
import pytest
import yaml

from solar_race_planner.correct.ghi_bias import (
    TARGET,
    by_forecast_sky,
    cross_validate,
    daily_forecast,
    day_folds,
    day_split,
    main,
    sun_by_day,
    training_table,
)

TZ = "Australia/Darwin"  # UTC+9:30
STATIONS = pd.DataFrame({"station_id": [1, 2], "lat": [-20.0, -30.0], "lon": [134.0, 135.0]})


def hourly(days: pd.DatetimeIndex, models=("a", "b"), leads=(1, 2), peak=800.0) -> pd.DataFrame:
    """Hourly forecast with a midday bump, for whole local days; model `a` is 10 % sunnier."""
    rows = []
    for station in STATIONS.station_id:
        for day in days:
            start = pd.Timestamp(day, tz=TZ).tz_convert("UTC")
            for h in range(1, 25):  # value at the end of each local hour
                local_hour = h - 0.5
                ghi = max(0.0, peak * np.sin(np.pi * (local_hour - 6) / 12))
                for model in models:
                    for lead in leads:
                        rows.append(
                            {
                                "station_id": station,
                                "time_utc": start + pd.Timedelta(hours=h),
                                "step_minutes": 60,
                                "model": model,
                                "lead_days": lead,
                                "shortwave_radiation": ghi * (1.1 if model == "a" else 1.0),
                                "cloud_cover": 50.0 if ghi > 0 else 0.0,
                            }
                        )
    return pd.DataFrame(rows)


def test_daily_forecast_sums_whole_local_days_to_mj():
    fc = hourly(pd.date_range("2025-08-24", periods=2), models=("b",), leads=(1,))
    fc.loc[fc.shortwave_radiation == 0, "cloud_cover"] = 100.0  # night cloud must not count
    partial = fc[fc.time_utc > fc.time_utc.min()]  # first local day loses an hour

    daily = daily_forecast(partial, TZ)

    expected = sum(max(0.0, 800 * np.sin(np.pi * (h - 6.5) / 12)) for h in range(1, 25)) * 3600 / 1e6
    assert daily.date.tolist() == [pd.Timestamp("2025-08-25")] * 2  # one per station
    assert daily.forecast_mj_m2.tolist() == pytest.approx([expected, expected])
    assert daily.cloud_cover_pct.tolist() == [50.0, 50.0]


def test_a_day_when_the_clocks_change_is_kept_whole():
    pytest.importorskip("pvlib")
    tz = "Australia/Adelaide"  # 2025-10-05 has 23 hours
    times = pd.date_range("2025-10-04 13:30", "2025-10-06 13:30", freq="1h", tz="UTC")[1:]
    fc = pd.DataFrame(
        {"station_id": 1, "time_utc": times, "step_minutes": 60, "model": "m", "lead_days": 1}
    ).assign(shortwave_radiation=1.0, cloud_cover=0.0)

    daily = daily_forecast(pd.concat([fc, fc]), tz)  # repeated rows count once
    sun = sun_by_day(STATIONS, daily.date, tz)

    assert daily.date.dt.strftime("%m-%d").tolist() == ["10-05", "10-06"]
    assert daily.forecast_mj_m2.tolist() == pytest.approx([23 * 3600 / 1e6, 24 * 3600 / 1e6])
    assert sun.clear_sky_mj_m2.notna().all() and len(sun) == 4


def test_sun_by_day_is_plausible_for_late_august():
    pytest.importorskip("pvlib")

    sun = sun_by_day(STATIONS, [pd.Timestamp("2025-08-24")], TZ).set_index("station_id")

    # Noon sun: 90° − latitude − ~11° declination; further south is lower and darker.
    assert sun.loc[1, "noon_elevation_deg"] == pytest.approx(59, abs=2)
    assert sun.loc[2, "noon_elevation_deg"] == pytest.approx(49, abs=2)
    assert 20 < sun.loc[1, "clear_sky_mj_m2"] < 28
    assert sun.loc[2, "clear_sky_mj_m2"] < sun.loc[1, "clear_sky_mj_m2"]


def test_training_table_targets_and_persistence():
    pytest.importorskip("pvlib")
    days = pd.date_range("2025-08-20", periods=5)
    solar = pd.DataFrame(
        {"station_id": 1, "date": days.date, "exposure_mj_m2": [10.0, 11.0, 12.0, 13.0, 14.0]}
    )

    table = training_table(hourly(days), solar, STATIONS, TZ)

    assert set(table.station_id) == {1}  # only days with a station value
    row = table[(table.date == days[4]) & (table.model == "b") & (table.lead_days == 2)].iloc[0]
    assert row[TARGET] == pytest.approx(14.0 - row.forecast_mj_m2)
    assert row.persistence_mj_m2 == 11.0  # three days earlier: lead 2 + 1
    assert table[(table.date == days[1]) & (table.lead_days == 2)].persistence_mj_m2.isna().all()


def test_day_split_locks_days_and_their_buffer():
    dates = pd.Series(pd.to_datetime(["2025-08-25", "2025-08-27", "2025-08-28", "2025-08-30", "2025-08-31"]))

    split = day_split(dates, ["2025-08-28", "2025-08-29"], buffer_days=1)

    assert split.tolist() == ["train", "buffer", "locked", "buffer", "train"]


def test_day_folds_are_contiguous_blocks_of_whole_days():
    dates = pd.Series(np.repeat(pd.date_range("2025-08-01", periods=10), 3))

    folds = day_folds(dates, n_folds=3)

    assert folds.groupby(dates).nunique().eq(1).all()  # a day never spans two folds
    assert folds.tolist() == sorted(folds.tolist())  # in date order
    assert folds.nunique() == 3


def synthetic_table(n_days=40) -> pd.DataFrame:
    """Model `a` forecasts 2 MJ/m² too much; `b` is unbiased. Noise keeps it honest."""
    rng = np.random.default_rng(0)
    days = pd.date_range("2025-08-01", periods=n_days)
    rows = pd.MultiIndex.from_product(
        [days, [1, 2, 3], ["a", "b"], [1, 2]], names=["date", "station_id", "model", "lead_days"]
    )
    table = rows.to_frame(index=False)
    table["measured_mj_m2"] = rng.uniform(15, 25, len(table))
    table["forecast_mj_m2"] = (
        table.measured_mj_m2 + np.where(table.model == "a", 2.0, 0.0) + rng.normal(0, 0.5, len(table))
    )
    table["cloud_cover_pct"] = rng.uniform(0, 100, len(table))
    table["noon_elevation_deg"] = 55.0
    table[TARGET] = table.measured_mj_m2 - table.forecast_mj_m2
    return table


def test_cross_validation_learns_the_bias():
    pytest.importorskip("lightgbm")
    table = synthetic_table()

    corrected = table.forecast_mj_m2 + cross_validate(table, ["a", "b"])

    raw_error = np.sqrt(np.mean((table.forecast_mj_m2 - table.measured_mj_m2) ** 2))
    corrected_error = np.sqrt(np.mean((corrected - table.measured_mj_m2) ** 2))
    assert corrected_error < 0.6 * raw_error


def test_cross_validation_never_sees_the_held_out_days():
    pytest.importorskip("lightgbm")
    table = synthetic_table()
    held = (day_folds(table.date) == 0).to_numpy()
    tampered = table.copy()
    tampered.loc[held, TARGET] += 100.0  # nonsense targets on the held-out block

    assert cross_validate(tampered, ["a", "b"])[held] == pytest.approx(
        cross_validate(table, ["a", "b"])[held]
    )


def test_cross_validation_never_sees_the_days_next_to_the_held_out_block():
    pytest.importorskip("lightgbm")
    table = synthetic_table()
    folds = day_folds(table.date)
    held = (folds == 2).to_numpy()
    first, last = table.date[held].min(), table.date[held].max()
    neighbours = table.date.isin([first - pd.Timedelta(days=1), last + pd.Timedelta(days=1)]).to_numpy()
    tampered = table.copy()
    tampered.loc[neighbours, TARGET] += 100.0

    assert cross_validate(tampered, ["a", "b"])[held] == pytest.approx(
        cross_validate(table, ["a", "b"])[held]
    )


def test_errors_by_forecast_sky_use_what_the_forecast_said():
    table = pd.DataFrame(
        {
            "clear_sky_mj_m2": 20.0,
            "forecast_mj_m2": [10.0, 10.0, 19.0],  # cloudy, cloudy, clear
            "measured_mj_m2": [14.0, 12.0, 18.0],
            "corrected_mj_m2": [13.0, 13.0, 18.0],
        }
    )

    sky = by_forecast_sky(table).set_index("forecast_sky")

    assert sky.n.to_dict() == {"cloudy": 2, "clear": 1}
    assert sky.loc["cloudy", "raw_bias"] == pytest.approx(-3.0)
    assert sky.loc["cloudy", "corrected_bias"] == pytest.approx(0.0)
    assert sky.loc["clear", "corrected_rmse"] == 0.0


def write_inputs(tmp_path) -> list[str]:
    days = pd.date_range("2025-08-10", "2025-09-10")
    fc = hourly(days)
    stations = tmp_path / "stations"
    stations.mkdir()
    STATIONS.to_parquet(stations / "stations.parquet")
    truth = daily_forecast(fc[(fc.model == "b") & (fc.lead_days == 1)], TZ)
    rng = np.random.default_rng(1)
    pd.DataFrame(
        {
            "station_id": truth.station_id,
            "date": truth.date.dt.date,
            "exposure_mj_m2": truth.forecast_mj_m2 * 0.95 + rng.normal(0, 0.3, len(truth)),
        }
    ).to_parquet(stations / "solar.parquet")
    fc.to_parquet(tmp_path / "forecast.parquet")
    reference = {"locked_days": ["2025-08-28", "2025-08-29"], "timezone": TZ}
    (tmp_path / "race.yaml").write_text(yaml.safe_dump({"reference_race": reference}))
    paths = {
        "config": "race.yaml",
        "forecasts": "forecast.parquet",
        "stations": "stations",
        "model-dir": "models",
    }
    return [x for flag, p in {**paths, "eval-dir": "eval"}.items() for x in (f"--{flag}", str(tmp_path / p))]


def test_command_writes_model_and_keeps_locked_days_closed(tmp_path, capsys):
    pytest.importorskip("lightgbm")
    pytest.importorskip("pvlib")

    main(write_inputs(tmp_path))

    evaluation = pd.read_parquet(tmp_path / "eval" / "ghi_bias.parquet")
    assert set(evaluation.split) == {"train"}
    assert not evaluation.date.isin(
        pd.to_datetime(["2025-08-27", "2025-08-28", "2025-08-29", "2025-08-30"])
    ).any()
    assert (tmp_path / "models" / "ghi_bias.txt").exists()
    meta = json.loads((tmp_path / "models" / "ghi_bias.json").read_text())
    assert {"inputs", "built_at", "git_sha"} <= meta.keys()
    assert (tmp_path / "eval" / "ghi_bias_importance.csv").exists()
    assert "LOCKED" not in capsys.readouterr().out


def test_command_opens_locked_days_only_when_asked(tmp_path, capsys):
    pytest.importorskip("lightgbm")
    pytest.importorskip("pvlib")

    main([*write_inputs(tmp_path), "--open-locked"])

    out = capsys.readouterr().out
    assert "the LOCKED days" in out
    assert "the model" in out  # keep or drop verdict
    evaluation = pd.read_parquet(tmp_path / "eval" / "ghi_bias.parquet")
    assert set(evaluation.split) == {"train", "locked"}
