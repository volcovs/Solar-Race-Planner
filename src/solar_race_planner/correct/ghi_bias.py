"""Learned correction of the forecast's daily GHI (AI-02, Model Output Statistics).

A small LightGBM model learns measured − forecast daily solar exposure at the BoM stations from
the forecast's own daily total, lead time, weather model, daylight cloud cover and noon sun
elevation. BoM gives daily totals only, so there is no hour-of-day feature.

Days are split, never rows: the locked days (QA-07) and `BUFFER_DAYS` either side of them are
never trained or tuned on; the rest are scored by cross-validation over contiguous blocks of
days. The locked days are scored only with `--open-locked`.

Run (reads the race config, data/forecasts/stations/previous_runs.parquet and
data/stations/*.parquet; writes data/models/ghi_bias.* and data/evaluation/ghi_bias*):
    python -m solar_race_planner.correct.ghi_bias
"""

import argparse
import json
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from solar_race_planner.evaluate.baselines import clear_sky
from solar_race_planner.evaluate.metrics import bias, rmse, score_by_lead

FEATURES = ["forecast_mj_m2", "lead_days", "model", "cloud_cover_pct", "noon_elevation_deg"]
TARGET = "correction_mj_m2"
# Small on purpose: one race window of data overfits easily. Not tuned.
PARAMS = {
    "n_estimators": 150,
    "learning_rate": 0.05,
    "num_leaves": 7,
    "max_depth": 3,
    "min_child_samples": 30,
    "reg_lambda": 1.0,
    "random_state": 0,
    "n_jobs": 1,
    "deterministic": True,
    "verbose": -1,
}
N_FOLDS = 5
BUFFER_DAYS = 1  # weather lasts days: the days next to a locked day are not trained on either
SKY_BINS = [0.0, 0.6, 0.9, np.inf]  # forecast ÷ clear-sky daily total
SKY_LABELS = ["cloudy", "partly", "clear"]


def local_midnights(dates, tz: str) -> tuple[pd.DatetimeIndex, pd.DatetimeIndex]:
    """Start and end of each local day as UTC times; 23 or 25 hours apart when the clocks change."""
    days = pd.DatetimeIndex(dates)
    shift = {"nonexistent": "shift_forward", "ambiguous": False}
    start = days.tz_localize(tz, **shift).tz_convert("UTC")
    end = (days + pd.Timedelta(days=1)).tz_localize(tz, **shift).tz_convert("UTC")
    return start, end


def daily_forecast(forecast: pd.DataFrame, tz: str) -> pd.DataFrame:
    """Forecast totals per station, local day, model and lead: GHI summed to MJ/m² and the mean
    cloud cover while the forecast sun is up. Each value is a mean over the preceding step, so it
    counts on the local day of its midpoint. Days with an hour missing are dropped; rows repeated
    across files count once."""
    forecast = forecast.drop_duplicates(["station_id", "time_utc", "model", "lead_days"])
    step = pd.to_timedelta(forecast.step_minutes, unit="min")
    midpoint = (forecast.time_utc - step / 2).dt.tz_convert(tz)
    hours = forecast.assign(
        date=midpoint.dt.tz_localize(None).dt.normalize(),
        energy=forecast.shortwave_radiation * step.dt.total_seconds() / 1e6,
        minutes=forecast.step_minutes,
        daylight_cloud=forecast.cloud_cover.where(forecast.shortwave_radiation > 0),
    )
    daily = (
        hours.groupby(["station_id", "date", "model", "lead_days"])
        .agg(
            forecast_mj_m2=("energy", "sum"),
            cloud_cover_pct=("daylight_cloud", "mean"),
            minutes=("minutes", "sum"),
        )
        .reset_index()
    )
    days = pd.DatetimeIndex(daily.date.unique())
    start, end = local_midnights(days, tz)
    length = pd.Series((end - start).total_seconds() / 60, index=days)
    return daily[daily.minutes == daily.date.map(length)].drop(columns="minutes").reset_index(drop=True)


def sun_by_day(stations: pd.DataFrame, dates: Sequence[pd.Timestamp], tz: str) -> pd.DataFrame:
    """Clear-sky daily exposure (MJ/m², pvlib Ineichen) and the highest sun elevation per station
    and local day, from 10-minute steps."""
    days = pd.DatetimeIndex(dates)
    day_times = [
        (day, pd.date_range(s, e, freq="10min", inclusive="left") + pd.Timedelta("5min"))
        for day, s, e in zip(days, *local_midnights(days, tz), strict=True)
    ]
    one_station = pd.DataFrame(
        {
            "date": np.concatenate([np.repeat(day, len(t)) for day, t in day_times]),
            "time": np.concatenate([t for _, t in day_times]),
        }
    )
    grid = pd.concat([one_station.assign(station_id=s) for s in stations.station_id], ignore_index=True)
    times = pd.DatetimeIndex(pd.to_datetime(grid.time, utc=True))
    place = stations.set_index("station_id").loc[grid.station_id]
    sky = clear_sky(times, place.lat.to_numpy(), place.lon.to_numpy())
    grid["energy"] = sky.ghi_w_m2.to_numpy() * 600 / 1e6
    grid["elevation"] = sky.elevation_deg.to_numpy()
    return (
        grid.groupby(["station_id", "date"])
        .agg(clear_sky_mj_m2=("energy", "sum"), noon_elevation_deg=("elevation", "max"))
        .reset_index()
    )


def training_table(
    forecast: pd.DataFrame, solar: pd.DataFrame, stations: pd.DataFrame, tz: str
) -> pd.DataFrame:
    """One row per (station, local day, model, lead) with a station value: features, target and
    the persistence and clear-sky baselines (AI-01) for the same day."""
    daily = daily_forecast(forecast, tz)
    measured = solar.assign(date=pd.to_datetime(solar.date))[["station_id", "date", "exposure_mj_m2"]]
    measured = measured.rename(columns={"exposure_mj_m2": "measured_mj_m2"})
    sun = sun_by_day(stations, sorted(daily.date.unique()), tz)
    table = daily.merge(sun, on=["station_id", "date"]).merge(measured, on=["station_id", "date"])
    # Persistence: the station's total on the last full day before the run, lead + 1 days earlier.
    table["prior_date"] = table.date - pd.to_timedelta(table.lead_days.astype(int) + 1, unit="D")
    prior = measured.rename(columns={"date": "prior_date", "measured_mj_m2": "persistence_mj_m2"})
    table = table.merge(prior, on=["station_id", "prior_date"], how="left").drop(columns="prior_date")
    table[TARGET] = table.measured_mj_m2 - table.forecast_mj_m2
    return table.sort_values(["date", "station_id", "model", "lead_days"]).reset_index(drop=True)


def day_split(dates: pd.Series, locked_days: Sequence, buffer_days: int = BUFFER_DAYS) -> pd.Series:
    """`locked`, `buffer` (within `buffer_days` of a locked day) or `train`, per row's date."""
    locked = pd.to_datetime(pd.Series(list(locked_days))).to_numpy()
    if len(locked) == 0:
        return pd.Series("train", index=dates.index)
    gap = np.abs(dates.to_numpy()[:, None] - locked[None, :]).min(axis=1) / np.timedelta64(1, "D")
    return pd.Series(
        np.where(gap == 0, "locked", np.where(gap <= buffer_days, "buffer", "train")), index=dates.index
    )


def day_folds(dates: pd.Series, n_folds: int = N_FOLDS) -> pd.Series:
    """Fold number per row: the days in order, cut into `n_folds` contiguous blocks."""
    days = np.sort(dates.unique())
    if len(days) < 2:
        raise ValueError("need at least two days to cross-validate")
    blocks = np.array_split(days, min(n_folds, len(days)))
    return dates.map({day: fold for fold, block in enumerate(blocks) for day in block})


def features(table: pd.DataFrame, models: Sequence[str]) -> pd.DataFrame:
    """The model's inputs; weather models as a category with a fixed list, the same at prediction."""
    return table[FEATURES].assign(model=pd.Categorical(table.model, categories=list(models)))


def fit(table: pd.DataFrame, models: Sequence[str]):
    from lightgbm import LGBMRegressor

    return LGBMRegressor(**PARAMS).fit(features(table, models), table[TARGET])


def cross_validate(
    table: pd.DataFrame, models: Sequence[str], n_folds: int = N_FOLDS, buffer_days: int = BUFFER_DAYS
) -> np.ndarray:
    """Out-of-fold predicted correction: each block of days predicted by a model that never saw it
    nor the `buffer_days` either side of it, like the locked days."""
    folds = day_folds(table.date, n_folds)
    predicted = np.full(len(table), np.nan)
    pad = pd.Timedelta(days=buffer_days)
    for fold in folds.unique():
        held = (folds == fold).to_numpy()
        near = table.date.between(table.date[held].min() - pad, table.date[held].max() + pad).to_numpy()
        predicted[held] = fit(table[~near], models).predict(features(table[held], models))
    return predicted


def by_forecast_sky(table: pd.DataFrame) -> pd.DataFrame:
    """Raw and corrected error by how clear the forecast was (forecast ÷ clear-sky total), which is
    known in advance: shows where the correction helps and where it does not."""
    sky = pd.cut(table.forecast_mj_m2 / table.clear_sky_mj_m2, SKY_BINS, labels=SKY_LABELS)
    rows = []
    for label, g in table.groupby(sky, observed=True):
        rows.append(
            {
                "forecast_sky": label,
                "n": len(g),
                "raw_rmse": rmse(g.forecast_mj_m2, g.measured_mj_m2),
                "raw_bias": bias(g.forecast_mj_m2, g.measured_mj_m2),
                "corrected_rmse": rmse(g.corrected_mj_m2, g.measured_mj_m2),
                "corrected_bias": bias(g.corrected_mj_m2, g.measured_mj_m2),
            }
        )
    return pd.DataFrame(rows)


def print_scores(title: str, table: pd.DataFrame) -> None:
    """The correction against the raw forecast on every row, then with the AI-01 baselines on the
    rows where persistence has a prior day (so a missing day does not shrink the first table)."""
    common = {"baseline": "forecast_mj_m2", "observed": "measured_mj_m2", "lead": "lead_days"}
    baselines = ["corrected_mj_m2", "persistence_mj_m2", "clear_sky_mj_m2"]
    print(f"\nDaily exposure error (MJ/m²) by lead day on {title}; skill on RMSE against the raw forecast:")
    float_format = lambda x: f"{x:.3f}"  # noqa: E731
    for models in (baselines[:1], baselines):
        print(score_by_lead(table, models, **common).to_string(index=False, float_format=float_format))
    print("By how clear the forecast was (forecast ÷ clear sky: cloudy < 0.6 ≤ partly < 0.9 ≤ clear):")
    print(by_forecast_sky(table).to_string(index=False, float_format=float_format))


def git_sha() -> str | None:
    """The commit the code ran from, with `-dirty` for uncommitted changes; None outside git."""
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
        dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return sha.stdout.strip() + ("-dirty" if dirty.stdout.strip() else "")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Train the daily GHI bias correction (LightGBM).")
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument(
        "--forecasts", type=Path, default=Path("data/forecasts/stations/previous_runs.parquet")
    )
    parser.add_argument("--stations", type=Path, default=Path("data/stations"))
    parser.add_argument("--model-dir", type=Path, default=Path("data/models"))
    parser.add_argument("--eval-dir", type=Path, default=Path("data/evaluation"))
    parser.add_argument(
        "--open-locked", action="store_true", help="score the locked days (QA-07: once, week 5)"
    )
    args = parser.parse_args(argv)

    reference = yaml.safe_load(args.config.read_text())["reference_race"]
    solar = pd.read_parquet(args.stations / "solar.parquet")
    if solar.empty:
        raise SystemExit(
            f"{args.stations / 'solar.parquet'} is empty: download the BoM files (ingest.stations)"
        )
    table = training_table(
        pd.read_parquet(args.forecasts),
        solar,
        pd.read_parquet(args.stations / "stations.parquet"),
        reference["timezone"],
    )
    table["split"] = day_split(table.date, reference["locked_days"])
    models = sorted(table.model.unique())
    train = table[table.split == "train"].copy()
    train["corrected_mj_m2"] = train.forecast_mj_m2 + cross_validate(train, models)
    print(
        f"{len(train)} training rows over {train.date.nunique()} days; locked days and their buffer left out"
    )
    print_scores(f"cross-validation over {N_FOLDS} blocks of days", train)

    model = fit(train, models)
    args.model_dir.mkdir(parents=True, exist_ok=True)
    model.booster_.save_model(args.model_dir / "ghi_bias.txt")
    meta = {
        "features": FEATURES,
        "target": TARGET,
        "unit": "MJ/m² per local day",
        "models": models,
        "params": PARAMS,
        "locked_days": [str(d) for d in reference["locked_days"]],
        "buffer_days": BUFFER_DAYS,
        "train_days": [str(train.date.min().date()), str(train.date.max().date())],
        "rows": len(train),
        "inputs": {
            "forecasts": f"{args.forecasts} (Open-Meteo Previous Runs API)",
            "stations": f"{args.stations} (BoM daily global solar exposure, satellite-derived)",
        },
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": git_sha(),
    }
    (args.model_dir / "ghi_bias.json").write_text(json.dumps(meta, indent=2))

    evaluation = train
    if args.open_locked:
        locked = table[table.split == "locked"].copy()
        if locked.empty:
            raise SystemExit("No station values on the locked days: nothing to open")
        locked["corrected_mj_m2"] = locked.forecast_mj_m2 + model.predict(features(locked, models))
        print_scores("the LOCKED days", locked)
        beats = rmse(locked.corrected_mj_m2, locked.measured_mj_m2) < rmse(
            locked.forecast_mj_m2, locked.measured_mj_m2
        )
        print(
            "Keep the model: it beats the raw forecast." if beats else "Drop the model: no better than raw."
        )
        evaluation = pd.concat([train, locked], ignore_index=True)

    args.eval_dir.mkdir(parents=True, exist_ok=True)
    evaluation.to_parquet(args.eval_dir / "ghi_bias.parquet", index=False)
    importance = pd.DataFrame(
        {
            "feature": FEATURES,
            "gain": model.booster_.feature_importance("gain"),
            "splits": model.booster_.feature_importance("split"),
        }
    ).sort_values("gain", ascending=False)
    importance.to_csv(args.eval_dir / "ghi_bias_importance.csv", index=False)
    print(f"\nFeature importance (gain):\n{importance.to_string(index=False)}")
    print(f"Wrote {args.model_dir}/ghi_bias.txt, .json and {args.eval_dir}/ghi_bias.parquet, _importance.csv")


if __name__ == "__main__":
    main()
