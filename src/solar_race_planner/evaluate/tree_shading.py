"""Optional low-sun roadside tree shading factor and back-test evaluation.

Computes an optional direct/diffuse irradiance shading factor from per-segment `tree_frac`
at low sun elevation angles (< 20 degrees by default) and measures its effect in the
reference-race back-test without modifying the core energy model (`model/`).

Respects the locked-days rule (QA-07): evaluates exploring days by default and locked days
only with `--open-locked`. Drop tree shading if the back-test shows no improvement.

Run:
    python -m solar_race_planner.evaluate.tree_shading --car configs/car.reference.yaml
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from numpy.typing import ArrayLike
from pydantic import BaseModel, ConfigDict, Field

from solar_race_planner.correct.ghi_bias import day_split
from solar_race_planner.evaluate.baselines import MIN_SPEED_KMH, array_power_w, read_forecasts, route_position
from solar_race_planner.evaluate.metrics import LEAD_TIMES_MIN, bias, mae, rmse, skill_score
from solar_race_planner.model.car import CarConfig

DEFAULT_BEAM_SHADING_K = 0.8
DEFAULT_DIFFUSE_SHADING_K = 0.0
DEFAULT_SHADING_MAX_ELEVATION_DEG = 20.0
DEFAULT_BEAM_FRACTION = 0.75


class ShadingConfig(BaseModel):
    """Config flag and parameters to switch optional roadside tree shading on or off."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    beam_k: float = Field(default=DEFAULT_BEAM_SHADING_K, ge=0.0, le=1.0)
    diffuse_k: float = Field(default=DEFAULT_DIFFUSE_SHADING_K, ge=0.0, le=1.0)
    max_elevation_deg: float = Field(default=DEFAULT_SHADING_MAX_ELEVATION_DEG, gt=0.0, le=90.0)
    default_beam_fraction: float = Field(default=DEFAULT_BEAM_FRACTION, ge=0.0, le=1.0)

    @classmethod
    def from_yaml(cls, path: Path) -> ShadingConfig:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "tree_shading" in data and isinstance(data["tree_shading"], dict):
            data = data["tree_shading"]
        return cls.model_validate(data)


def _validate_unit_interval(name: str, value: float) -> None:
    if not np.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} must be in [0, 1], got {value!r}")


def shaded_irradiance_w_m2(
    ghi_w_m2: ArrayLike,
    tree_frac: ArrayLike,
    sun_elevation_deg: ArrayLike,
    *,
    dhi_w_m2: ArrayLike | None = None,
    dni_w_m2: ArrayLike | None = None,
    beam_shading_k: float = DEFAULT_BEAM_SHADING_K,
    diffuse_shading_k: float = DEFAULT_DIFFUSE_SHADING_K,
    max_elevation_deg: float = DEFAULT_SHADING_MAX_ELEVATION_DEG,
    default_beam_fraction: float = DEFAULT_BEAM_FRACTION,
) -> float | np.ndarray | pd.Series:
    """Effective horizontal irradiance (W/m²) after optional roadside tree shading.

    Direct horizontal irradiance (BHI) is reduced by ``clip(tree_frac * beam_shading_k, 0, 1)``
    when ``0 < sun_elevation_deg < max_elevation_deg``. Diffuse horizontal irradiance (DHI) is
    reduced by ``clip(tree_frac * diffuse_shading_k, 0, 1)`` whenever ``sun_elevation_deg > 0``.

    When neither ``dhi_w_m2`` nor ``dni_w_m2`` is provided, ``ghi_w_m2`` is partitioned using
    ``default_beam_fraction`` while the sun is above the horizon.
    """
    _validate_unit_interval("beam_shading_k", beam_shading_k)
    _validate_unit_interval("diffuse_shading_k", diffuse_shading_k)
    _validate_unit_interval("default_beam_fraction", default_beam_fraction)
    if not np.isfinite(max_elevation_deg) or not 0.0 < max_elevation_deg <= 90.0:
        raise ValueError(f"max_elevation_deg must be in (0, 90], got {max_elevation_deg!r}")

    ghi_arr = np.asarray(ghi_w_m2, dtype=float)
    tree_arr = np.asarray(tree_frac, dtype=float)
    elev_arr = np.asarray(sun_elevation_deg, dtype=float)

    if np.any(~np.isfinite(tree_arr)) or np.any((tree_arr < 0.0) | (tree_arr > 1.0)):
        raise ValueError("tree_frac values must be finite and in [0, 1]")
    if np.any(np.isnan(ghi_arr)) or np.any(np.isnan(elev_arr)):
        raise ValueError("ghi_w_m2 and sun_elevation_deg must not contain NaN")

    ghi = np.maximum(0.0, ghi_arr)
    if dhi_w_m2 is not None:
        dhi_arr = np.asarray(dhi_w_m2, dtype=float)
        if np.any(np.isnan(dhi_arr)):
            raise ValueError("dhi_w_m2 must not contain NaN")
        dhi = np.clip(dhi_arr, 0.0, ghi)
        bhi = ghi - dhi
    elif dni_w_m2 is not None:
        dni_arr = np.asarray(dni_w_m2, dtype=float)
        if np.any(np.isnan(dni_arr)):
            raise ValueError("dni_w_m2 must not contain NaN")
        sin_elev = np.maximum(0.0, np.sin(np.radians(elev_arr)))
        bhi = np.clip(np.maximum(0.0, dni_arr) * sin_elev, 0.0, ghi)
        dhi = ghi - bhi
    else:
        beam_share = np.where(elev_arr > 0.0, default_beam_fraction, 0.0)
        bhi = ghi * beam_share
        dhi = ghi - bhi

    sun_up = elev_arr > 0.0
    low_sun = sun_up & (elev_arr < max_elevation_deg)
    beam_loss = np.where(low_sun, np.clip(tree_arr * beam_shading_k, 0.0, 1.0), 0.0)
    diffuse_loss = np.where(sun_up, np.clip(tree_arr * diffuse_shading_k, 0.0, 1.0), 0.0)
    effective = bhi * (1.0 - beam_loss) + dhi * (1.0 - diffuse_loss)

    if isinstance(ghi_w_m2, pd.Series):
        return pd.Series(effective, index=ghi_w_m2.index, dtype=float)
    if np.ndim(effective) == 0:
        return float(effective)
    return effective


def shaded_array_power_w(
    car: CarConfig,
    ghi_w_m2: ArrayLike,
    temp_c: ArrayLike = 25.0,
    *,
    tree_frac: ArrayLike = 0.0,
    sun_elevation_deg: ArrayLike | None = None,
    dhi_w_m2: ArrayLike | None = None,
    dni_w_m2: ArrayLike | None = None,
    shading: ShadingConfig | None = None,
):
    """Array power (W) via `array_power_w`, applying `shading` when `shading.enabled` is True."""
    irradiance = ghi_w_m2
    if shading is not None and shading.enabled and sun_elevation_deg is not None:
        irradiance = shaded_irradiance_w_m2(
            ghi_w_m2,
            tree_frac,
            sun_elevation_deg,
            dhi_w_m2=dhi_w_m2,
            dni_w_m2=dni_w_m2,
            beam_shading_k=shading.beam_k,
            diffuse_shading_k=shading.diffuse_k,
            max_elevation_deg=shading.max_elevation_deg,
            default_beam_fraction=shading.default_beam_fraction,
        )
    return array_power_w(car, irradiance, temp_c)


def segment_tree_frac(km, segments: pd.DataFrame) -> np.ndarray:
    """Tree-cover fraction at route km from `segments.tree_frac` (zeros if column absent)."""
    km_arr = np.asarray(km, dtype=float)
    if "tree_frac" not in segments.columns:
        return np.zeros(len(km_arr), dtype=float)
    ordered = segments.sort_values("km_start")
    mid = ((ordered.km_start + ordered.km_end) / 2).to_numpy()
    return np.interp(km_arr, mid, ordered.tree_frac.to_numpy(dtype=float))


def _ns(times) -> np.ndarray:
    return pd.DatetimeIndex(times).as_unit("ns").asi8


def clear_sky_components(times: pd.DatetimeIndex, lat, lon, decimals: int = 1) -> pd.DataFrame:
    """pvlib Ineichen clear-sky GHI, DHI, DNI (W/m²) and apparent sun elevation (degrees)."""
    from pvlib.location import Location

    ghi = np.full(len(times), np.nan)
    dhi = np.full(len(times), np.nan)
    dni = np.full(len(times), np.nan)
    elevation = np.full(len(times), np.nan)
    places = pd.DataFrame({"lat": np.round(lat, decimals), "lon": np.round(lon, decimals)})
    for (place_lat, place_lon), rows in places.groupby(["lat", "lon"]).indices.items():
        location = Location(place_lat, place_lon)
        cs = location.get_clearsky(times[rows])
        ghi[rows] = cs.ghi.to_numpy()
        dhi[rows] = cs.dhi.to_numpy()
        dni[rows] = cs.dni.to_numpy()
        elevation[rows] = location.get_solarposition(times[rows]).apparent_elevation.to_numpy()
    return pd.DataFrame(
        {"ghi_w_m2": ghi, "dhi_w_m2": dhi, "dni_w_m2": dni, "elevation_deg": elevation},
        index=times,
    )


def forecast_array_power_pair(
    forecast: pd.DataFrame,
    car: CarConfig,
    issue_times,
    valid_times,
    km,
    tree_frac,
    sun_elevation_deg,
    shading: ShadingConfig,
) -> tuple[np.ndarray, np.ndarray]:
    """Paired `(unshaded_w, shaded_w)` forecast array power at each `(valid_time, km)`."""
    if "model" in forecast and forecast.model.nunique() > 1:
        raise ValueError(f"forecast mixes models {sorted(forecast.model.unique())}; score one at a time")
    forecast = forecast.drop_duplicates(["issue_time_utc", "point_id", "time_utc"])
    mid = forecast.time_utc - pd.to_timedelta(forecast.step_minutes / 2, unit="min")
    fc = forecast.assign(run=_ns(forecast.issue_time_utc), t=_ns(mid)).sort_values("t")

    has_dhi = "diffuse_radiation" in fc.columns
    has_dni = "direct_normal_irradiance" in fc.columns
    series = {}
    for key, g in fc.groupby(["run", "point_id"]):
        series[key] = (
            g.t.to_numpy(),
            g.shortwave_radiation.to_numpy(dtype=float),
            g.temperature_2m.to_numpy(dtype=float),
            g.diffuse_radiation.to_numpy(dtype=float) if has_dhi else None,
            g.direct_normal_irradiance.to_numpy(dtype=float) if has_dni else None,
        )

    runs = np.unique(fc.run)
    points = fc.groupby("point_id").km.first().sort_values()
    point_km = points.to_numpy()

    ghi_vals = np.full(len(valid_times), np.nan)
    temp_vals = np.full(len(valid_times), np.nan)
    dhi_vals = np.full(len(valid_times), np.nan) if has_dhi else None
    dni_vals = np.full(len(valid_times), np.nan) if has_dni else None

    for i, (t0, t, k) in enumerate(zip(_ns(issue_times), _ns(valid_times), np.asarray(km), strict=True)):
        run_index = np.searchsorted(runs, t0, side="right") - 1
        if run_index < 0 or np.isnan(k):
            continue
        point = points.index[np.abs(point_km - k).argmin()]
        key = (runs[run_index], point)
        if key in series:
            times_arr, g_arr, temp_arr, d_arr, n_arr = series[key]
            ghi_vals[i] = np.interp(t, times_arr, g_arr, left=np.nan, right=np.nan)
            temp_vals[i] = np.interp(t, times_arr, temp_arr, left=np.nan, right=np.nan)
            if dhi_vals is not None and d_arr is not None:
                dhi_vals[i] = np.interp(t, times_arr, d_arr, left=np.nan, right=np.nan)
            if dni_vals is not None and n_arr is not None:
                dni_vals[i] = np.interp(t, times_arr, n_arr, left=np.nan, right=np.nan)

    unshaded = np.full(len(valid_times), np.nan)
    shaded = np.full(len(valid_times), np.nan)
    valid_mask = ~np.isnan(ghi_vals) & ~np.isnan(temp_vals)
    if valid_mask.any():
        unshaded[valid_mask] = array_power_w(car, ghi_vals[valid_mask], temp_vals[valid_mask])
        shaded[valid_mask] = shaded_array_power_w(
            car,
            ghi_vals[valid_mask],
            temp_vals[valid_mask],
            tree_frac=np.asarray(tree_frac, dtype=float)[valid_mask],
            sun_elevation_deg=np.asarray(sun_elevation_deg, dtype=float)[valid_mask],
            dhi_w_m2=dhi_vals[valid_mask] if dhi_vals is not None else None,
            dni_w_m2=dni_vals[valid_mask] if dni_vals is not None else None,
            shading=shading,
        )
    return unshaded, shaded


def shading_backtest_table(
    telemetry: pd.DataFrame,
    segments: pd.DataFrame,
    car: CarConfig,
    forecast: pd.DataFrame | None = None,
    *,
    shading: ShadingConfig | None = None,
    issue_every: str = "30min",
    leads: Sequence[int] = LEAD_TIMES_MIN,
    min_speed_kmh: float = MIN_SPEED_KMH,
) -> pd.DataFrame:
    """Build a paired unshaded vs shaded back-test table on daylight driving rows."""
    if "tree_frac" not in segments.columns:
        raise ValueError("segments is missing 'tree_frac': run `solar_race_planner.ingest.tree_cover` first")

    active_shading = shading if shading is not None else ShadingConfig(enabled=True)
    if not active_shading.enabled:
        active_shading = active_shading.model_copy(update={"enabled": True})

    tel = telemetry.assign(time_utc=pd.to_datetime(telemetry.time_utc, utc=True)).set_index("time_utc")
    tel = tel.sort_index()
    sky = clear_sky_components(tel.index, *route_position(tel.km, segments))
    include = (tel.speed_kmh >= min_speed_kmh) & (sky.elevation_deg > 0)
    tel_tree_frac = pd.Series(segment_tree_frac(tel.km, segments), index=tel.index)
    issues = tel.index[tel.index == tel.index.floor(issue_every)]

    frames = []
    for lead in leads:
        valid = issues + pd.Timedelta(minutes=lead)
        valid_obs = tel.array_w.reindex(valid)
        valid_inc = include.reindex(valid, fill_value=False)
        valid_ghi = sky.ghi_w_m2.reindex(valid)
        valid_elev = sky.elevation_deg.reindex(valid)
        valid_tree = tel_tree_frac.reindex(valid)
        keep = valid_obs.notna() & valid_inc & valid_ghi.notna() & valid_elev.notna() & valid_tree.notna()
        keep_arr = keep.to_numpy()
        if not keep_arr.any():
            continue

        kept_issues = issues[keep_arr]
        kept_valid = valid[keep_arr]
        kept_ghi = valid_ghi.to_numpy()[keep_arr]
        kept_elev = valid_elev.to_numpy()[keep_arr]
        kept_tree = valid_tree.to_numpy()[keep_arr]
        kept_dhi = sky.dhi_w_m2.reindex(kept_valid).fillna(0.0).to_numpy()
        kept_dni = sky.dni_w_m2.reindex(kept_valid).fillna(0.0).to_numpy()

        cs_unshaded = array_power_w(car, kept_ghi)
        cs_shaded = shaded_array_power_w(
            car,
            kept_ghi,
            tree_frac=kept_tree,
            sun_elevation_deg=kept_elev,
            dhi_w_m2=kept_dhi,
            dni_w_m2=kept_dni,
            shading=active_shading,
        )
        frames.append(
            pd.DataFrame(
                {
                    "issue_time_utc": kept_issues,
                    "lead_minutes": lead,
                    "time_utc": kept_valid,
                    "km": tel.km.reindex(kept_valid).to_numpy(),
                    "observed_w": valid_obs.to_numpy()[keep_arr],
                    "include": valid_inc.to_numpy()[keep_arr],
                    "elevation_deg": kept_elev,
                    "tree_frac": kept_tree,
                    "clear_sky_unshaded_w": cs_unshaded,
                    "clear_sky_shaded_w": cs_shaded,
                }
            )
        )

    if not frames:
        cols = [
            "issue_time_utc",
            "lead_minutes",
            "time_utc",
            "km",
            "observed_w",
            "include",
            "elevation_deg",
            "tree_frac",
            "clear_sky_unshaded_w",
            "clear_sky_shaded_w",
        ]
        return pd.DataFrame(columns=cols)

    table = pd.concat(frames, ignore_index=True)
    if forecast is not None:
        fc_unshaded, fc_shaded = forecast_array_power_pair(
            forecast,
            car,
            table.issue_time_utc,
            table.time_utc,
            table.km,
            table.tree_frac,
            table.elevation_deg,
            active_shading,
        )
        table["forecast_unshaded_w"] = fc_unshaded
        table["forecast_shaded_w"] = fc_shaded
    return table


def evaluate_shading_effect(
    table: pd.DataFrame,
    max_elevation_deg: float = DEFAULT_SHADING_MAX_ELEVATION_DEG,
) -> pd.DataFrame:
    """Score unshaded vs shaded array power overall, at low sun angles, and on treed low-sun rows."""
    pairs = [("clear_sky", "clear_sky_unshaded_w", "clear_sky_shaded_w")]
    if {"forecast_unshaded_w", "forecast_shaded_w"} <= set(table.columns):
        pairs.append(("forecast", "forecast_unshaded_w", "forecast_shaded_w"))

    subsets = [
        ("all_daylight", np.ones(len(table), dtype=bool)),
        ("low_sun", (table["elevation_deg"] > 0.0) & (table["elevation_deg"] < max_elevation_deg)),
        (
            "shaded_low_sun",
            (table["tree_frac"] > 0.0)
            & (table["elevation_deg"] > 0.0)
            & (table["elevation_deg"] < max_elevation_deg),
        ),
    ]

    rows = []
    for model_name, unshaded_col, shaded_col in pairs:
        for subset_name, mask in subsets:
            sub = table.loc[mask].dropna(subset=["observed_w", unshaded_col, shaded_col])
            if sub.empty:
                continue
            obs = sub["observed_w"]
            u = sub[unshaded_col]
            s = sub[shaded_col]
            u_rmse = rmse(u, obs)
            s_rmse = rmse(s, obs)
            rows.append(
                {
                    "model": model_name,
                    "subset": subset_name,
                    "n": len(sub),
                    "unshaded_mae": mae(u, obs),
                    "shaded_mae": mae(s, obs),
                    "unshaded_rmse": u_rmse,
                    "shaded_rmse": s_rmse,
                    "unshaded_bias": bias(u, obs),
                    "shaded_bias": bias(s, obs),
                    "rmse_delta": s_rmse - u_rmse,
                    "skill": skill_score(s_rmse, u_rmse) if u_rmse > 0 else np.nan,
                }
            )
    return pd.DataFrame(rows)


def should_keep_shading(
    summary: pd.DataFrame,
    model: str = "clear_sky",
    subset: str = "all_daylight",
) -> bool:
    """Return True iff shading strictly reduces RMSE on the target evaluation slice."""
    row = summary[(summary["model"] == model) & (summary["subset"] == subset)]
    if row.empty:
        return False
    return bool(row["shaded_rmse"].iloc[0] < row["unshaded_rmse"].iloc[0])


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Measure the effect of tree shading in the back-test.")
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument("--telemetry", type=Path, default=Path("data/reference/telemetry.parquet"))
    parser.add_argument("--segments", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--forecasts", type=Path, default=Path("data/forecasts/historical"))
    parser.add_argument("--model", help="weather model to score when historical forecasts hold several")
    parser.add_argument("--car", type=Path, required=True, help="profile of the car that drove the telemetry")
    parser.add_argument("--shading-config", type=Path, default=None, help="optional YAML ShadingConfig")
    parser.add_argument("--beam-k", type=float, default=DEFAULT_BEAM_SHADING_K)
    parser.add_argument("--diffuse-k", type=float, default=DEFAULT_DIFFUSE_SHADING_K)
    parser.add_argument("--max-elevation-deg", type=float, default=DEFAULT_SHADING_MAX_ELEVATION_DEG)
    parser.add_argument("--eval-dir", type=Path, default=Path("data/evaluation"))
    parser.add_argument(
        "--open-locked", action="store_true", help="score the locked days too (QA-07: once, week 5)"
    )
    args = parser.parse_args(argv)

    if not args.telemetry.exists():
        raise SystemExit(f"{args.telemetry} not found: build the reference telemetry first (DAT-08)")
    if not args.segments.exists():
        raise SystemExit(f"{args.segments} not found: build route segments first (DAT-02)")

    car = CarConfig.from_yaml(args.car)
    shading = (
        ShadingConfig.from_yaml(args.shading_config).model_copy(update={"enabled": True})
        if args.shading_config is not None
        else ShadingConfig(
            enabled=True,
            beam_k=args.beam_k,
            diffuse_k=args.diffuse_k,
            max_elevation_deg=args.max_elevation_deg,
        )
    )
    segments = pd.read_parquet(args.segments)
    telemetry = pd.read_parquet(args.telemetry)
    forecast = read_forecasts(args.forecasts, args.model)
    reference = yaml.safe_load(args.config.read_text(encoding="utf-8"))["reference_race"]

    table = shading_backtest_table(telemetry, segments, car, forecast=forecast, shading=shading)
    day = table.issue_time_utc.dt.tz_convert(reference["timezone"]).dt.tz_localize(None).dt.normalize()
    table["split"] = day_split(day, reference["locked_days"]).replace({"train": "explore"}).to_numpy()

    explore = table[table.split == "explore"]
    if explore.empty:
        raise SystemExit("No daylight driving rows on the exploring days: nothing to evaluate")

    summary = evaluate_shading_effect(explore, max_elevation_deg=shading.max_elevation_deg)
    print("Tree-shading back-test on exploring days (W):")
    print(summary.to_string(index=False, float_format=lambda x: f"{x:.3f}"))

    eval_model = "forecast" if "forecast_unshaded_w" in explore.columns else "clear_sky"
    keep = should_keep_shading(summary, model=eval_model, subset="all_daylight")
    verdict = "Keep tree shading: back-test RMSE improved." if keep else "Drop tree shading: no improvement."
    print(verdict)

    out_table = explore
    if args.open_locked:
        locked = table[table.split == "locked"]
        if locked.empty:
            raise SystemExit("No daylight driving rows on the locked days: nothing to open")
        locked_summary = evaluate_shading_effect(locked, max_elevation_deg=shading.max_elevation_deg)
        print("\nTree-shading back-test on the LOCKED days (W):")
        print(locked_summary.to_string(index=False, float_format=lambda x: f"{x:.3f}"))
        out_table = pd.concat([explore, locked], ignore_index=True)

    args.eval_dir.mkdir(parents=True, exist_ok=True)
    out_table.to_parquet(args.eval_dir / "tree_shading.parquet", index=False)
    summary.to_csv(args.eval_dir / "tree_shading_summary.csv", index=False)
    print(f"Wrote {args.eval_dir / 'tree_shading.parquet'} and {args.eval_dir / 'tree_shading_summary.csv'}")


if __name__ == "__main__":
    main()
