"""Error metrics shared by every forecast evaluation (AI-01).

Callers filter out rows that must not count (night, stopped) before scoring; `score_by_lead`
then keeps only the time steps where every model has a value, so models are compared like for like.
"""

from collections.abc import Sequence

import numpy as np
import pandas as pd

LEAD_TIMES_MIN = (30, 60, 180, 360)


def _pairs(predicted, observed) -> tuple[np.ndarray, np.ndarray]:
    p = np.asarray(predicted, dtype=float)
    o = np.asarray(observed, dtype=float)
    if p.shape != o.shape:
        raise ValueError(f"predicted and observed differ in shape: {p.shape} vs {o.shape}")
    if p.size == 0:
        raise ValueError("no values to score")
    if not (np.isfinite(p).all() and np.isfinite(o).all()):
        raise ValueError("NaN or inf in the values; align and drop them first")
    return p, o


def mae(predicted, observed) -> float:
    p, o = _pairs(predicted, observed)
    return float(np.mean(np.abs(p - o)))


def rmse(predicted, observed) -> float:
    p, o = _pairs(predicted, observed)
    return float(np.sqrt(np.mean((p - o) ** 2)))


def bias(predicted, observed) -> float:
    """Mean of predicted − observed: positive means the model predicts too much."""
    p, o = _pairs(predicted, observed)
    return float(np.mean(p - o))


def skill_score(error_model: float, error_baseline: float) -> float:
    """1 − error_model / error_baseline: 1 is perfect, 0 is no better than the baseline, < 0 worse."""
    if error_baseline <= 0:
        raise ValueError("baseline error must be positive")
    return 1.0 - error_model / error_baseline


ERRORS = {"mae": mae, "rmse": rmse}


def score_by_lead(
    table: pd.DataFrame,
    models: Sequence[str],
    baseline: str,
    observed: str = "observed_w",
    lead: str = "lead_minutes",
    error: str = "rmse",
) -> pd.DataFrame:
    """MAE, RMSE, bias and skill (on `error`, against `baseline`) per lead time and model.

    `table` has one row per (issue time, lead) with the observation and one column per model.
    Rows where the observation or any model is missing are dropped, so all models share time steps.
    """
    if error not in ERRORS:
        raise ValueError(f"error must be one of {sorted(ERRORS)}, not {error!r}")
    columns = list(dict.fromkeys([*models, baseline]))
    scored = table.dropna(subset=[observed, *columns])
    rows = []
    for lead_value, group in scored.groupby(lead, sort=True):
        obs = group[observed]
        reference = ERRORS[error](group[baseline], obs)
        for model in columns:
            row = {
                lead: lead_value,
                "model": model,
                "n": len(group),
                "mae": mae(group[model], obs),
                "rmse": rmse(group[model], obs),
                "bias": bias(group[model], obs),
            }
            row["skill"] = skill_score(row[error], reference) if reference > 0 else np.nan
            rows.append(row)
    return pd.DataFrame(rows, columns=[lead, "model", "n", "mae", "rmse", "bias", "skill"])
