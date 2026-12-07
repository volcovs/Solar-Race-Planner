"""Pure helpers that reduce Open-Meteo ensemble members to P10/P50/P90 (SCRUM ensemble ticket).

No network and no HTTP client here, so everything can be tested offline. The client method
``OpenMeteoClient.fetch_ensemble_quantiles`` (``open_meteo.py``) does the I/O and calls these.
"""

import re
import warnings
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

OPEN_METEO_ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"

# Names as used in the Open-Meteo docs' generated URLs (verify with the live test).
DEFAULT_ENSEMBLE_MODELS: tuple[str, ...] = ("ecmwf_ifs025_ensemble", "ncep_gefs_seamless")
OPTIONAL_ENSEMBLE_MODELS: tuple[str, ...] = ("dwd_icon_seamless_eps",)

# Open-Meteo may suffix response columns with a different name than the one requested.
DEFAULT_KEY_ALIASES: dict[str, str] = {"icon_seamless_eps": "dwd_icon_seamless_eps"}

ENSEMBLE_VARIABLES: tuple[str, ...] = ("shortwave_radiation", "wind_speed_10m", "wind_direction_10m")

# Measured once: 1 point x 3 models x 3 variables x 7 days = "36.6 calls" -> 12.2 per point and model.
# Assumed to scale linearly with variables and days; models differ in member count, so it is an average.
WEIGHT_PER_POINT_MODEL = 36.6 / 3
_REFERENCE_VARIABLES = 3
_REFERENCE_DAYS = 7

QUANTILES: tuple[float, float, float] = (0.1, 0.5, 0.9)

# Which ensemble sits next to which deterministic model (same model family). Models without an
# ensemble here (e.g. ukmo_seamless) keep NaN quantile columns.
ENSEMBLE_FOR_DETERMINISTIC: dict[str, str] = {
    "ecmwf_ifs": "ecmwf_ifs025_ensemble",
    "ecmwf_ifs025": "ecmwf_ifs025_ensemble",
    "gfs_seamless": "ncep_gefs_seamless",
    "icon_seamless": "dwd_icon_seamless_eps",
}

OUTPUT_COLUMNS: tuple[str, ...] = (
    "point_id",
    "time_utc",
    "step_minutes",
    "model",
    "n_members_ghi",
    "n_members_wind",
    "ghi_p10",
    "ghi_p50",
    "ghi_p90",
    "wind_speed_p10",
    "wind_speed_p50",
    "wind_speed_p90",
    "headwind_p10",
    "headwind_p50",
    "headwind_p90",
    "issue_time_utc",
    "request_url",
)

# Columns attached to the deterministic forecast table (forecast.parquet v3), after its own columns.
ATTACHED_COLUMNS: tuple[str, ...] = (
    "ensemble_model",
    "ensemble_issue_time_utc",
    *(c for c in OUTPUT_COLUMNS if c.startswith(("n_members", "ghi_p", "wind_speed_p", "headwind_p"))),
)

_REMAINDER = re.compile(r"^(?:_member(\d+))?(?:_(.+))?$")


def estimate_ensemble_weight(*, n_points: int, n_models: int, n_variables: int, forecast_days: int) -> float:
    """Estimated Open-Meteo "calls" of one ensemble request (calibrated on a single measurement)."""
    return (
        n_points
        * n_models
        * WEIGHT_PER_POINT_MODEL
        * (n_variables / _REFERENCE_VARIABLES)
        * (forecast_days / _REFERENCE_DAYS)
    )


def split_member_columns(
    block: Mapping[str, Any],
    variables: Sequence[str],
) -> dict[str, dict[str | None, dict[int, Any]]]:
    """Group the columns of an ensemble ``hourly`` block as ``{variable: {model_suffix: {member: values}}}``.

    Column names look like ``wind_speed_10m`` (control run, member 0), ``wind_speed_10m_member07``
    (one model requested) or ``wind_speed_10m_member07_ncep_gefs_seamless`` (several models; the
    control run is then ``wind_speed_10m_ncep_gefs_seamless``). ``model_suffix`` is None when absent.
    """
    grouped: dict[str, dict[str | None, dict[int, Any]]] = {v: {} for v in variables}
    for key, values in block.items():
        if key == "time":
            continue
        for var in variables:
            if key != var and not key.startswith(var + "_"):
                continue
            match = _REMAINDER.match(key[len(var) :])
            if match is None:
                continue
            member = int(match.group(1)) if match.group(1) is not None else 0
            grouped[var].setdefault(match.group(2), {})[member] = values
            break
    return grouped


def resolve_model_suffixes(
    suffixes: set[str | None],
    requested: Sequence[str],
    aliases: Mapping[str, str] | None = None,
) -> dict[str | None, str]:
    """Map response column suffixes to requested model names; fail loudly on an unknown suffix."""
    alias_map = {**DEFAULT_KEY_ALIASES, **(aliases or {})}
    mapping: dict[str | None, str] = {}
    unknown: list[str] = []
    for suffix in suffixes:
        if suffix is None or len(requested) == 1:
            if len(requested) != 1:
                unknown.append("<no suffix>")
            else:
                mapping[suffix] = requested[0]
        elif suffix in requested:
            mapping[suffix] = suffix
        elif alias_map.get(suffix) in requested:
            mapping[suffix] = alias_map[suffix]
        else:
            unknown.append(suffix)
    if unknown:
        raise ValueError(
            f"Cannot match response columns {sorted(unknown)} to the requested models {list(requested)}; "
            "pass `key_aliases={response_suffix: requested_model}`."
        )
    return mapping


def members_matrix(members: Mapping[int, Any], n_steps: int, ids: Sequence[int] | None = None) -> np.ndarray:
    """Stack member series into an array (n_members, n_steps); None and bad values become NaN.

    Pass the same ``ids`` for speed and direction so row ``i`` is the same member in both; a member
    missing from ``members`` becomes an all-NaN row.
    """
    ids = sorted(members) if ids is None else list(ids)
    if not ids:
        return np.full((0, n_steps), np.nan)
    rows = [
        pd.to_numeric(pd.Series(members[m]), errors="coerce").to_numpy(dtype="float64")
        if m in members
        else np.full(n_steps, np.nan)
        for m in ids
    ]
    return np.vstack(rows)


def headwind_ms(speed_ms: np.ndarray, direction_from_deg: np.ndarray, heading_deg: float) -> np.ndarray:
    """Wind component along the car's travel, m/s: positive against the car, negative behind it.

    ``direction_from_deg`` is where the wind blows from (as Open-Meteo reports it); a wind from the
    direction the car faces is a headwind.
    """
    return speed_ms * np.cos(np.radians(direction_from_deg - heading_deg))


def reduce_members(values: np.ndarray, *, min_members: int = 10) -> tuple[np.ndarray, np.ndarray]:
    """P10/P50/P90 over axis 0 (members), linear interpolation, ignoring NaN members.

    Returns ``(quantiles, n_valid)``: quantiles has shape (3, n_steps) and is NaN at steps with fewer
    than ``min_members`` valid members; ``n_valid`` has shape (n_steps,).
    """
    if values.ndim != 2:
        raise ValueError("values must be 2-D: (members, steps)")
    n_valid = np.sum(~np.isnan(values), axis=0)
    if values.shape[0] == 0:
        return np.full((len(QUANTILES), values.shape[1]), np.nan), n_valid
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN slices -> NaN, handled below
        quantiles = np.nanquantile(values, QUANTILES, axis=0)
    quantiles[:, n_valid < min_members] = np.nan
    return quantiles, n_valid


def point_headings(forecast_points: pd.DataFrame, segments: pd.DataFrame) -> dict[str, float]:
    """Travel direction per forecast point: circular mean of ``heading_deg`` over the segments it serves.

    Uses ``first_segment_id..last_segment_id`` of ``forecast_points.parquet`` and ``heading_deg`` of
    ``segments.parquet``. Keys are ``str(point_id)``, as in the forecast tables. A point serves up to
    ~15 km, so on a bend this is an average direction.
    """
    heading = segments.set_index("segment_id")["heading_deg"].sort_index()
    result: dict[str, float] = {}
    for row in forecast_points.itertuples(index=False):
        part = np.radians(heading.loc[row.first_segment_id : row.last_segment_id].to_numpy(dtype="float64"))
        if part.size == 0:
            continue
        mean = np.degrees(np.arctan2(np.sin(part).mean(), np.cos(part).mean()))
        result[str(row.point_id)] = float(round(mean, 9) % 360.0)
    return result


def quantile_frame(
    *,
    point_id: str,
    times: pd.DatetimeIndex,
    model: str,
    ghi: np.ndarray,
    speed: np.ndarray,
    direction: np.ndarray,
    heading_deg: float | None,
    min_members: int,
    issue_time_utc: pd.Timestamp,
    request_url: str,
) -> pd.DataFrame:
    """One model at one point -> one row per time step in ``OUTPUT_COLUMNS`` order."""
    n_steps = len(times)
    ghi_q, n_ghi = reduce_members(ghi, min_members=min_members)

    # Row i of `speed` and `direction` must be the same member (see `members_matrix(ids=...)`).
    if speed.shape != direction.shape:
        raise ValueError("speed and direction must have the same shape")
    speed_q, _ = reduce_members(speed, min_members=min_members)
    n_wind = np.sum(~np.isnan(speed) & ~np.isnan(direction), axis=0)  # members with speed and direction
    if heading_deg is None:
        head_q = np.full((3, n_steps), np.nan)
    else:
        head = headwind_ms(speed, direction, heading_deg)  # NaN if either input is NaN
        head_q, _ = reduce_members(head, min_members=min_members)

    data: dict[str, Any] = {
        "point_id": point_id,
        "time_utc": times,
        "step_minutes": 60,
        "model": model,
        "n_members_ghi": n_ghi.astype("int32"),
        "n_members_wind": np.asarray(n_wind).astype("int32"),
    }
    for name, arr in (("ghi", ghi_q), ("wind_speed", speed_q), ("headwind", head_q)):
        for i, label in enumerate(("p10", "p50", "p90")):
            data[f"{name}_{label}"] = arr[i]
    data["issue_time_utc"] = issue_time_utc
    data["request_url"] = request_url
    return pd.DataFrame(data)[list(OUTPUT_COLUMNS)]


def attach_quantiles(
    forecast: pd.DataFrame,
    quantiles: pd.DataFrame,
    mapping: Mapping[str, str] | None = None,
) -> pd.DataFrame:
    """Put the ensemble quantiles next to the deterministic values (forecast.parquet v3).

    Every deterministic row is kept, in order. Rows whose model has an ensemble in ``mapping``
    (default ``ENSEMBLE_FOR_DETERMINISTIC``) get that ensemble's quantiles at the same
    ``(point_id, time_utc)``, with ``ensemble_model`` and ``ensemble_issue_time_utc`` saying where
    they came from; all other rows keep NaN, never 0: models without an ensemble, times the ensemble
    does not cover, and every 15-minute row (ensemble values are hourly means, so they are not attached
    to a 15-minute mean even at the full hour). Member counts are nullable ``Int32``.
    """
    mapping = {**ENSEMBLE_FOR_DETERMINISTIC, **(mapping or {})}
    out = forecast.assign(ensemble_model=forecast["model"].map(mapping))
    if "step_minutes" in forecast.columns:
        # Ensemble values are hourly means; they do not describe a 15-minute mean, even at the full hour.
        out["ensemble_model"] = out["ensemble_model"].where(forecast["step_minutes"] == 60)
    if forecast.empty or quantiles.empty:
        return out.reindex(columns=[*forecast.columns, *ATTACHED_COLUMNS])

    key = ["point_id", "time_utc", "model"]
    if quantiles.duplicated(key).any():
        raise ValueError("quantiles must have one row per (point_id, time_utc, model)")
    unused = sorted(set(quantiles["model"]) - set(out["ensemble_model"].dropna()))
    if unused:
        warnings.warn(
            f"Ensemble(s) {unused} have no deterministic model in the forecast to sit next to; skipped.",
            UserWarning,
            stacklevel=2,
        )
    side = quantiles.drop(columns=["step_minutes", "request_url"]).rename(
        columns={"model": "ensemble_model", "issue_time_utc": "ensemble_issue_time_utc"}
    )
    join = ["point_id", "time_utc", "ensemble_model"]
    merged = out.merge(side, on=join, how="left", validate="many_to_one")
    for col in ("n_members_ghi", "n_members_wind"):
        merged[col] = merged[col].astype("Int32")
    # `ensemble_model` names a source only where its quantiles were actually found.
    merged["ensemble_model"] = merged["ensemble_model"].where(merged["ensemble_issue_time_utc"].notna())
    return merged[[*forecast.columns, *ATTACHED_COLUMNS]]
