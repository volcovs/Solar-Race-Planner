"""Per-lead model weights: solver, alignment, leakage and the locked days, on small hand-made data"""

import json

import numpy as np
import pandas as pd
import pytest
import yaml

from solar_race_planner.correct.ghi_bias import day_folds
from solar_race_planner.correct.model_weights import (
    convex_weights,
    cross_validate,
    fit,
    main,
    predict,
    wide_table,
)

MODELS = ["a", "b", "c"]


def test_weights_recover_a_mix_and_stay_non_negative_summing_to_one():
    pytest.importorskip("scipy")
    rng = np.random.default_rng(0)
    x = rng.uniform(10, 25, (200, 3))

    mixed = convex_weights(x, 0.7 * x[:, 0] + 0.3 * x[:, 1])
    clamped = convex_weights(x, 2 * x[:, 2] - x[:, 0])  # would need a negative weight

    assert mixed == pytest.approx([0.7, 0.3, 0.0], abs=1e-6)
    assert clamped == pytest.approx([0.0, 0.0, 1.0], abs=1e-6)


def test_wide_table_keeps_only_days_every_model_has():
    day = pd.Timestamp("2025-08-01")
    long = pd.DataFrame(
        {
            "station_id": 1,
            "date": [day, day, day + pd.Timedelta(days=1)],
            "lead_days": 1,
            "model": ["a", "b", "a"],  # model b is missing on the second day
            "forecast_mj_m2": [20.0, 22.0, 18.0],
            "measured_mj_m2": [21.0, 21.0, 17.0],
        }
    )

    wide, models = wide_table(long)

    assert models == ["a", "b"]
    assert wide[["date", "a", "b", "measured_mj_m2"]].values.tolist() == [[day, 20.0, 22.0, 21.0]]


def synthetic_wide(n_days: int = 40) -> pd.DataFrame:
    """Models a and b err in opposite directions; c is noisy. The truth is close to their mean."""
    rng = np.random.default_rng(1)
    rows = pd.MultiIndex.from_product(
        [pd.date_range("2025-08-01", periods=n_days), [1, 2, 3], [1, 2]],
        names=["date", "station_id", "lead_days"],
    ).to_frame(index=False)
    truth = rng.uniform(12, 25, len(rows))
    common = rng.normal(0, 1.0, len(rows))
    rows["a"] = truth + 1.5 + common + rng.normal(0, 0.5, len(rows))
    rows["b"] = truth - 1.5 - common + rng.normal(0, 0.5, len(rows))
    rows["c"] = truth + rng.normal(0, 3.0, len(rows))
    rows["measured_mj_m2"] = truth
    return rows


def test_fit_mixes_the_models_that_cancel_and_names_the_best_single():
    pytest.importorskip("scipy")
    wide = synthetic_wide()

    fitted = fit(wide, MODELS)
    predicted = predict(wide, fitted)

    weights = fitted[1]["weights"]
    assert weights["a"] == pytest.approx(0.5, abs=0.05) and weights["b"] == pytest.approx(0.5, abs=0.05)
    assert fitted[1]["best_single"] in {"a", "b"}
    error = lambda column: np.sqrt(np.mean((predicted[column] - wide.measured_mj_m2) ** 2))  # noqa: E731
    assert error("weighted_mj_m2") < 0.5 * error("best_single_mj_m2")


def test_cross_validation_never_sees_the_held_out_days_or_their_neighbours():
    pytest.importorskip("scipy")
    wide = synthetic_wide()
    folds = day_folds(wide.date)
    held = (folds == 2).to_numpy()
    first, last = wide.date[held].min(), wide.date[held].max()
    near = wide.date.between(first - pd.Timedelta(days=1), last + pd.Timedelta(days=1)).to_numpy()
    tampered = wide.copy()
    tampered.loc[near, "measured_mj_m2"] += 50.0  # nonsense truth on the block and its neighbours

    clean, dirty = cross_validate(wide, MODELS), cross_validate(tampered, MODELS)

    assert dirty[held].to_numpy() == pytest.approx(clean[held].to_numpy())


def hourly(days: pd.DatetimeIndex, tz: str, scale: dict[str, np.ndarray]) -> pd.DataFrame:
    """Hourly forecasts with a midday bump per model and day: `scale[model][day]` times the same shape."""
    frames = []
    for i, day in enumerate(days):
        start = pd.Timestamp(day, tz=tz).tz_convert("UTC")
        hours = start + pd.to_timedelta(np.arange(1, 25), unit="h")
        shape = np.maximum(0, 800 * np.sin(np.pi * (np.arange(1, 25) - 0.5 - 6) / 12))
        for model, s in scale.items():
            for station in (1, 2):
                frames.append(
                    pd.DataFrame({"time_utc": hours, "shortwave_radiation": shape * s[i]}).assign(
                        station_id=station, step_minutes=60, model=model, lead_days=1, cloud_cover=0.0
                    )
                )
    return pd.concat(frames, ignore_index=True)


def write_inputs(tmp_path) -> list[str]:
    tz = "Australia/Darwin"
    days = pd.date_range("2025-08-10", "2025-09-10")
    rng = np.random.default_rng(2)
    error = rng.normal(0, 0.1, len(days))  # a and b err in opposite directions each day; c is noisy
    fc = hourly(days, tz, {"a": 1 + error, "b": 1 - error, "c": 1 + rng.normal(0, 0.3, len(days))})
    stations = tmp_path / "stations"
    stations.mkdir()
    pd.DataFrame({"station_id": [1, 2], "lat": [-20.0, -30.0], "lon": [134.0, 135.0]}).to_parquet(
        stations / "stations.parquet"
    )
    truth = hourly(days, tz, {"truth": np.ones(len(days))})  # the mean of a and b
    truth["day"] = (truth.time_utc - pd.Timedelta("30min")).dt.tz_convert(tz).dt.date
    total = truth.groupby(["station_id", "day"]).shortwave_radiation.sum() * 3600 / 1e6
    pd.DataFrame(
        {
            "station_id": total.index.get_level_values(0),
            "date": total.index.get_level_values(1),
            "exposure_mj_m2": total.to_numpy() * (1 + rng.normal(0, 0.01, len(total))),
        }
    ).to_parquet(stations / "solar.parquet")
    fc.to_parquet(tmp_path / "forecast.parquet")
    reference = {"locked_days": ["2025-08-28", "2025-08-29"], "timezone": tz}
    (tmp_path / "race.yaml").write_text(yaml.safe_dump({"reference_race": reference}))
    paths = {"config": "race.yaml", "forecasts": "forecast.parquet", "stations": "stations"}
    paths |= {"model-dir": "models", "eval-dir": "eval"}
    return [x for flag, p in paths.items() for x in (f"--{flag}", str(tmp_path / p))]


def test_command_learns_weights_and_keeps_locked_days_closed(tmp_path, capsys):
    pytest.importorskip("scipy")
    pytest.importorskip("pvlib")

    main(write_inputs(tmp_path))

    meta = json.loads((tmp_path / "models" / "model_weights.json").read_text())
    weights = meta["leads"]["1"]["weights"]
    assert weights["a"] == pytest.approx(0.5, abs=0.05) and weights["b"] == pytest.approx(0.5, abs=0.05)
    assert weights["c"] == pytest.approx(0.0, abs=0.05)
    assert {"inputs", "built_at", "git_sha"} <= meta.keys()
    evaluation = pd.read_parquet(tmp_path / "eval" / "model_weights.parquet")
    assert set(evaluation.split) == {"train"}
    assert "LOCKED" not in capsys.readouterr().out


def test_command_opens_locked_days_only_when_asked(tmp_path, capsys):
    pytest.importorskip("scipy")
    pytest.importorskip("pvlib")

    main([*write_inputs(tmp_path), "--open-locked"])

    out = capsys.readouterr().out
    assert "the LOCKED days" in out
    assert "the weights" in out  # keep or drop verdict
    assert set(pd.read_parquet(tmp_path / "eval" / "model_weights.parquet").split) == {"train", "locked"}
