"""Per-lead weights for several weather models' daily GHI (a stretch goal).

For each lead day, non-negative weights summing to 1 mix the models' daily forecast totals at
the BoM stations (constrained least squares). They only mix, never rescale: correcting a common
bias is the bias model's job. The mix is kept only if it beats the best single model.

Days are split as for the bias correction: the locked days and the day either side are never used; the rest
are scored by cross-validation over contiguous blocks of days, where each block's weights and
best single model are chosen without it or its neighbours. ACCESS-G is not in the mix: Open-Meteo
keeps no previous runs for it.

Run (reads the same files as correct.ghi_bias; writes data/models/model_weights.json and
data/evaluation/model_weights.parquet):
    python -m solar_race_planner.correct.model_weights
"""

import argparse
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from solar_race_planner.correct.ghi_bias import (
    BUFFER_DAYS,
    N_FOLDS,
    day_folds,
    day_split,
    git_sha,
    training_table,
)
from solar_race_planner.evaluate.metrics import rmse, score_by_lead

KEYS = ["station_id", "date", "lead_days"]


def wide_table(table: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """One row per (station, day, lead) with every model's forecast as a column; rows missing a
    model are dropped, so all models are compared on the same days."""
    models = sorted(table.model.unique())
    forecasts = table.pivot_table(index=KEYS, columns="model", values="forecast_mj_m2").dropna()
    measured = table.groupby(KEYS).measured_mj_m2.first()
    wide = forecasts.join(measured).reset_index()
    wide.columns.name = None
    return wide, models


def convex_weights(forecasts: np.ndarray, measured: np.ndarray) -> np.ndarray:
    """Least-squares weights ≥ 0 that sum to 1. The sum is enforced by one extra row, weighted far
    above the data, asking the weights to add up to 1."""
    from scipy.optimize import nnls

    scale = 1e3 * max(1.0, float(np.abs(measured).max()))
    a = np.vstack([forecasts, np.full(forecasts.shape[1], scale)])
    b = np.append(measured, scale)
    weights, _ = nnls(a, b)
    return weights / weights.sum()


def fit(wide: pd.DataFrame, models: Sequence[str]) -> dict[int, dict]:
    """Per lead day: the weights, and the single model with the lowest RMSE on these rows."""
    fitted = {}
    for lead, rows in wide.groupby("lead_days"):
        errors = {m: rmse(rows[m], rows.measured_mj_m2) for m in models}
        fitted[int(lead)] = {
            "weights": dict(
                zip(
                    models,
                    convex_weights(rows[list(models)].to_numpy(), rows.measured_mj_m2.to_numpy()),
                    strict=True,
                )
            ),
            "best_single": min(errors, key=errors.get),
        }
    return fitted


def predict(wide: pd.DataFrame, fitted: dict[int, dict]) -> pd.DataFrame:
    """The weighted mix, the best single model and the plain mean of the models for each row."""
    models = list(next(iter(fitted.values()))["weights"])
    weights = wide.lead_days.map(lambda lead: np.array(list(fitted[lead]["weights"].values())))
    best = wide.lead_days.map(lambda lead: fitted[lead]["best_single"])
    values = wide[models].to_numpy()
    return pd.DataFrame(
        {
            "weighted_mj_m2": np.einsum("ij,ij->i", values, np.vstack(weights.to_numpy())),
            "best_single_mj_m2": values[np.arange(len(wide)), [models.index(m) for m in best]],
            "equal_mj_m2": values.mean(axis=1),
        },
        index=wide.index,
    )


def cross_validate(
    wide: pd.DataFrame, models: Sequence[str], n_folds: int = N_FOLDS, buffer_days: int = BUFFER_DAYS
) -> pd.DataFrame:
    """Out-of-fold predictions: each block of days from weights and a best model chosen without it
    or the `buffer_days` either side of it."""
    folds = day_folds(wide.date, n_folds)
    pad = pd.Timedelta(days=buffer_days)
    parts = []
    for fold in folds.unique():
        held = (folds == fold).to_numpy()
        near = wide.date.between(wide.date[held].min() - pad, wide.date[held].max() + pad).to_numpy()
        parts.append(predict(wide[held], fit(wide[~near], models)))
    return pd.concat(parts).loc[wide.index]


def print_scores(title: str, table: pd.DataFrame, models: Sequence[str]) -> None:
    columns = ["weighted_mj_m2", "equal_mj_m2", *models]
    scores = score_by_lead(
        table, columns, baseline="best_single_mj_m2", observed="measured_mj_m2", lead="lead_days"
    )
    print(
        f"\nDaily exposure error (MJ/m²) by lead day on {title}; skill on RMSE against the best single model:"
    )
    print(scores.to_string(index=False, float_format=lambda x: f"{x:.3f}"))


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Learn per-lead weights for several weather models.")
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument(
        "--forecasts", type=Path, default=Path("data/forecasts/stations/previous_runs.parquet")
    )
    parser.add_argument("--stations", type=Path, default=Path("data/stations"))
    parser.add_argument("--model-dir", type=Path, default=Path("data/models"))
    parser.add_argument("--eval-dir", type=Path, default=Path("data/evaluation"))
    parser.add_argument(
        "--open-locked", action="store_true", help="score the locked days (once, for the final test)"
    )
    args = parser.parse_args(argv)

    reference = yaml.safe_load(args.config.read_text())["reference_race"]
    solar = pd.read_parquet(args.stations / "solar.parquet")
    if solar.empty:
        raise SystemExit(
            f"{args.stations / 'solar.parquet'} is empty: download the BoM files (ingest.stations)"
        )
    daily = training_table(
        pd.read_parquet(args.forecasts),
        solar,
        pd.read_parquet(args.stations / "stations.parquet"),
        reference["timezone"],
    )
    wide, models = wide_table(daily)
    if len(models) < 2:
        raise SystemExit(f"Need forecasts from two or more models, found {models}")
    wide["split"] = day_split(wide.date, reference["locked_days"])
    train = wide[wide.split == "train"].copy()
    train[["weighted_mj_m2", "best_single_mj_m2", "equal_mj_m2"]] = cross_validate(train, models)
    days = train.date.nunique()
    print(f"{len(train)} rows over {days} days, models {', '.join(models)}; locked days and buffer left out")
    print_scores(f"cross-validation over {N_FOLDS} blocks of days", train, models)

    fitted = fit(train, models)
    print("\nWeights per lead day (all training days):")
    for lead, f in fitted.items():
        print(
            f"  {lead} day: "
            + ", ".join(f"{m} {w:.2f}" for m, w in f["weights"].items())
            + f"; best single {f['best_single']}"
        )
    meta = {
        "unit": "MJ/m² per local day",
        "models": models,
        "leads": {str(lead): f for lead, f in fitted.items()},
        "cv_rmse": {
            column: rmse(train[column], train.measured_mj_m2)
            for column in ["weighted_mj_m2", "best_single_mj_m2", "equal_mj_m2"]
        },
        "locked_days": [str(d) for d in reference["locked_days"]],
        "buffer_days": BUFFER_DAYS,
        "train_days": [str(train.date.min().date()), str(train.date.max().date())],
        "inputs": {
            "forecasts": f"{args.forecasts} (Open-Meteo Previous Runs API)",
            "stations": f"{args.stations} (BoM daily global solar exposure, satellite-derived)",
        },
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": git_sha(),
    }
    args.model_dir.mkdir(parents=True, exist_ok=True)
    (args.model_dir / "model_weights.json").write_text(json.dumps(meta, indent=2))

    evaluation = train
    if args.open_locked:
        locked = wide[wide.split == "locked"].copy()
        if locked.empty:
            raise SystemExit("No station values on the locked days: nothing to open")
        locked[["weighted_mj_m2", "best_single_mj_m2", "equal_mj_m2"]] = predict(locked, fitted)
        print_scores("the LOCKED days", locked, models)
        beats = rmse(locked.weighted_mj_m2, locked.measured_mj_m2) < rmse(
            locked.best_single_mj_m2, locked.measured_mj_m2
        )
        print(
            "Keep the weights: they beat the best single model."
            if beats
            else "Drop the weights: no better than the best single model."
        )
        evaluation = pd.concat([train, locked], ignore_index=True)
    args.eval_dir.mkdir(parents=True, exist_ok=True)
    evaluation.to_parquet(args.eval_dir / "model_weights.parquet", index=False)
    print(f"Wrote {args.model_dir / 'model_weights.json'} and {args.eval_dir / 'model_weights.parquet'}")


if __name__ == "__main__":
    main()
