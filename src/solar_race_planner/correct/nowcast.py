"""Live nowcast: the car's measured sunlight blended into the next two hours (AI-03).

Clearness is measured array power ÷ modelled clear-sky array power, as a 15-minute rolling median
(so short dips from shading do not drag it down), only while driving with the sun above 10°. For a
lead time L up to 2 h:

    nowcast = forecast × (1 − w) + clearness × clear sky × w,   w = exp(−L / τ)

and the forecast alone beyond 2 h. τ is tuned on the back-test's exploring days: the race days
that are neither locked nor next to a locked day (docs/test-plan.md).

Run (reads the race config, data/reference/telemetry.parquet, data/route/segments.parquet and
data/forecasts/historical/; writes data/models/nowcast.json and data/evaluation/nowcast.parquet):
    python -m solar_race_planner.correct.nowcast --car <car.yaml>
"""

import argparse
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from solar_race_planner.correct.ghi_bias import day_split, git_sha
from solar_race_planner.evaluate.baselines import (
    MIN_SPEED_KMH,
    array_power_w,
    baseline_table,
    clear_sky,
    read_forecasts,
    route_position,
)
from solar_race_planner.evaluate.metrics import rmse, score_by_lead
from solar_race_planner.model.car import CarConfig

WINDOW = "15min"
MIN_ELEVATION_DEG = 10.0  # below this the ratio is noise
MAX_CLEARNESS = 1.2  # cloud-edge brightening rarely holds above this for 15 min
HORIZON_MIN = 120
LEADS_MIN = (15, 30, 60, 90, 120)
TAUS_MIN = (10, 15, 20, 30, 45, 60, 90, 120, 180, np.inf)  # inf: hold the clearness for 2 h


def clearness(
    array_w: pd.Series,
    clear_sky_w: pd.Series,
    elevation_deg: pd.Series,
    speed_kmh: pd.Series,
    window: str = WINDOW,
) -> pd.Series:
    """Rolling median of measured ÷ clear-sky array power over the samples that count (driving,
    sun ≥ `MIN_ELEVATION_DEG`); NaN where the window holds none, clipped to [0, `MAX_CLEARNESS`]."""
    counts = (speed_kmh >= MIN_SPEED_KMH) & (elevation_deg >= MIN_ELEVATION_DEG) & (clear_sky_w > 0)
    ratio = (array_w / clear_sky_w).where(counts)
    return ratio.sort_index().rolling(window).median().clip(0, MAX_CLEARNESS)


def blend(
    forecast, clear_sky, clearness, lead_minutes, tau_minutes: float, horizon_minutes: float = HORIZON_MIN
):
    """Forecast with the measured clearness blended in, weight exp(−lead / τ) up to the horizon.
    Works on irradiance or array power alike; the forecast is kept where clearness is unknown."""
    lead = np.asarray(lead_minutes, dtype=float)
    weight = np.where(lead <= horizon_minutes, np.exp(-lead / tau_minutes), 0.0)
    weight = np.where(np.isnan(clearness), 0.0, weight)
    observed = np.nan_to_num(np.asarray(clearness, dtype=float) * np.asarray(clear_sky, dtype=float))
    return np.asarray(forecast, dtype=float) * (1 - weight) + observed * weight


def nowcast_table(
    telemetry: pd.DataFrame,
    segments: pd.DataFrame,
    car: CarConfig,
    forecast: pd.DataFrame,
    issue_every: str = "15min",
    leads: Sequence[int] = LEADS_MIN,
) -> pd.DataFrame:
    """The AI-01 baseline table for leads up to 2 h, plus the clearness known at each issue time."""
    table = baseline_table(telemetry, segments, car, forecast, issue_every=issue_every, leads=leads)
    tel = telemetry.assign(time_utc=pd.to_datetime(telemetry.time_utc, utc=True)).set_index("time_utc")
    tel = tel.sort_index()
    sky = clear_sky(tel.index, *route_position(tel.km, segments))
    known = clearness(tel.array_w, array_power_w(car, sky.ghi_w_m2), sky.elevation_deg, tel.speed_kmh)
    table["clearness"] = known.reindex(table.issue_time_utc).to_numpy()
    return table


def tune(table: pd.DataFrame, taus: Sequence[float] = TAUS_MIN) -> pd.DataFrame:
    """RMSE of the nowcast for each τ, over the rows the forecast covers; lowest first."""
    rows = table.dropna(subset=["observed_w", "forecast_w", "clear_sky_w"])
    if rows.empty:
        raise ValueError("no rows with an observation, a forecast and clear sky to tune on")
    errors = [
        {
            "tau_minutes": tau,
            "rmse": rmse(
                blend(rows.forecast_w, rows.clear_sky_w, rows.clearness, rows.lead_minutes, tau),
                rows.observed_w,
            ),
        }
        for tau in taus
    ]
    return pd.DataFrame(errors).sort_values("rmse", kind="stable").reset_index(drop=True)


def with_nowcast(table: pd.DataFrame, tau: float) -> pd.DataFrame:
    return table.assign(
        nowcast_w=blend(table.forecast_w, table.clear_sky_w, table.clearness, table.lead_minutes, tau)
    )


def print_scores(title: str, table: pd.DataFrame) -> None:
    models = ["nowcast_w", "persistence_w", "clear_sky_w"]
    scores = score_by_lead(table, models, baseline="forecast_w")
    print(f"\nArray power error (W) by lead time on {title}; skill on RMSE against the raw forecast:")
    print(scores.to_string(index=False, float_format=lambda x: f"{x:.3f}"))


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Tune the live nowcast blend on the back-test.")
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument("--telemetry", type=Path, default=Path("data/reference/telemetry.parquet"))
    parser.add_argument("--segments", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--forecasts", type=Path, default=Path("data/forecasts/historical"))
    parser.add_argument("--model", help="weather model to use when the forecasts hold several")
    parser.add_argument(
        "--car", type=Path, required=True, help="profile of the car that produced the telemetry"
    )
    parser.add_argument("--model-dir", type=Path, default=Path("data/models"))
    parser.add_argument("--eval-dir", type=Path, default=Path("data/evaluation"))
    parser.add_argument(
        "--open-locked", action="store_true", help="score the locked days (QA-07: once, week 5)"
    )
    args = parser.parse_args(argv)
    if not args.telemetry.exists():
        raise SystemExit(f"{args.telemetry} not found: build the reference telemetry first (DAT-08)")
    forecast = read_forecasts(args.forecasts, args.model)
    if forecast is None:
        raise SystemExit(f"No forecasts in {args.forecasts}: fetch the historical forecasts first (WX-05)")

    reference = yaml.safe_load(args.config.read_text())["reference_race"]
    table = nowcast_table(
        pd.read_parquet(args.telemetry),
        pd.read_parquet(args.segments),
        CarConfig.from_yaml(args.car),
        forecast,
    )
    table = table[table.include].copy()
    day = table.issue_time_utc.dt.tz_convert(reference["timezone"]).dt.tz_localize(None).dt.normalize()
    table["split"] = day_split(day, reference["locked_days"]).replace({"train": "explore"}).to_numpy()
    explore = table[table.split == "explore"]
    if explore.empty:
        raise SystemExit("No daylight driving rows on the exploring days: nothing to tune on")
    explore_days = sorted({d.date().isoformat() for d in day[table.split == "explore"]})

    errors = tune(explore)
    tau = float(errors.tau_minutes.iloc[0])
    print(f"RMSE (W) by decay constant τ on {len(explore_days)} exploring days ({', '.join(explore_days)}):")
    print(errors.to_string(index=False, float_format=lambda x: f"{x:.1f}"))
    print(f"Chosen τ = {tau:g} min")
    explore = with_nowcast(explore, tau)
    print_scores("the exploring days", explore)

    args.model_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "tau_minutes": None if np.isinf(tau) else tau,  # null: hold the clearness for the whole horizon
        "horizon_minutes": HORIZON_MIN,
        "window": WINDOW,
        "min_elevation_deg": MIN_ELEVATION_DEG,
        "max_clearness": MAX_CLEARNESS,
        "rmse_by_tau": {f"{t:g}": e for t, e in zip(errors.tau_minutes, errors.rmse, strict=True)},
        "exploring_days": explore_days,
        "locked_days": [str(d) for d in reference["locked_days"]],
        "inputs": {"telemetry": str(args.telemetry), "forecasts": str(args.forecasts), "car": str(args.car)},
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": git_sha(),
    }
    (args.model_dir / "nowcast.json").write_text(json.dumps(meta, indent=2))

    evaluation = explore
    if args.open_locked:
        locked = with_nowcast(table[table.split == "locked"], tau)
        if locked.empty:
            raise SystemExit("No daylight driving rows on the locked days: nothing to open")
        print_scores("the LOCKED days", locked)
        evaluation = pd.concat([explore, locked], ignore_index=True)
    args.eval_dir.mkdir(parents=True, exist_ok=True)
    evaluation.to_parquet(args.eval_dir / "nowcast.parquet", index=False)
    print(f"Wrote {args.model_dir / 'nowcast.json'} and {args.eval_dir / 'nowcast.parquet'}")


if __name__ == "__main__":
    main()
