"""Baseline array-power forecasts for the reference race (AI-01).

Every few minutes ("issue time") each baseline predicts the array power 30 min, 1 h, 3 h and 6 h
ahead, using only what was known then:

- persistence: the mean measured array power over the last hour;
- clear sky: pvlib clear-sky GHI where the car is at the valid time, through the energy model;
- forecast: the latest Open-Meteo run issued by the issue time, through the energy model.

The car's position at the valid time comes from the telemetry, the same for every baseline.
"""

import argparse
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd

from solar_race_planner.evaluate.metrics import LEAD_TIMES_MIN, score_by_lead
from solar_race_planner.model.car import CarConfig
from solar_race_planner.model.model import solar_energy_wh

MIN_SPEED_KMH = 5.0  # below this the car counts as stopped


def _ns(times) -> np.ndarray:
    """UTC times as int64 nanoseconds, whatever the stored unit."""
    return pd.DatetimeIndex(times).as_unit("ns").asi8


def array_power_w(car: CarConfig, ghi_w_m2, temp_c=25.0):
    """Array power in W from the energy model (MOD-02): its energy over 1 h in Wh is the mean power in W."""
    return solar_energy_wh(car, ghi_w_m2, 3600.0, temp_c)


def persistence(array_w: pd.Series, window: str = "60min") -> pd.Series:
    """Mean measured array power over the window ending at each time; the forecast for every lead."""
    return array_w.sort_index().rolling(window).mean()


def route_position(km, segments: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Latitude and longitude at route km, interpolated between segment midpoints."""
    mid = ((segments.km_start + segments.km_end) / 2).to_numpy()
    km = np.asarray(km, dtype=float)
    return np.interp(km, mid, segments.lat), np.interp(km, mid, segments.lon)


def clear_sky(times: pd.DatetimeIndex, lat, lon, decimals: int = 1) -> pd.DataFrame:
    """Ineichen clear-sky GHI (W/m²) and apparent sun elevation (degrees) at each time and position.

    Positions are rounded to `decimals` degrees (0.1° ≈ 11 km) so pvlib runs once per place.
    """
    from pvlib.location import Location

    ghi = np.full(len(times), np.nan)
    elevation = np.full(len(times), np.nan)
    places = pd.DataFrame({"lat": np.round(lat, decimals), "lon": np.round(lon, decimals)})
    for (place_lat, place_lon), rows in places.groupby(["lat", "lon"]).indices.items():
        location = Location(place_lat, place_lon)
        ghi[rows] = location.get_clearsky(times[rows]).ghi.to_numpy()
        elevation[rows] = location.get_solarposition(times[rows]).apparent_elevation.to_numpy()
    return pd.DataFrame({"ghi_w_m2": ghi, "elevation_deg": elevation}, index=times)


def forecast_array_w(forecast: pd.DataFrame, car: CarConfig, issue_times, valid_times, km) -> np.ndarray:
    """Array power from the forecast as available at each issue time, for each (valid time, km).

    Uses the latest run with `issue_time_utc` ≤ the issue time and the forecast point nearest in km
    (`forecast` needs a `km` column per point), interpolated linearly in time. Irradiance is a mean
    over the preceding `step_minutes`, so each value sits at the middle of its step. One weather
    model at a time; rows repeated across files count once.
    NaN where no run was issued yet or the run does not cover the valid time.
    """
    if "model" in forecast and forecast.model.nunique() > 1:
        raise ValueError(f"forecast mixes models {sorted(forecast.model.unique())}; score one at a time")
    forecast = forecast.drop_duplicates(["issue_time_utc", "point_id", "time_utc"])
    mid = forecast.time_utc - pd.to_timedelta(forecast.step_minutes / 2, unit="min")
    fc = forecast.assign(
        run=_ns(forecast.issue_time_utc),
        t=_ns(mid),
        power_w=array_power_w(car, forecast.shortwave_radiation, forecast.temperature_2m),
    ).sort_values("t")
    series = {key: (g.t.to_numpy(), g.power_w.to_numpy()) for key, g in fc.groupby(["run", "point_id"])}
    runs = np.unique(fc.run)
    points = fc.groupby("point_id").km.first().sort_values()
    point_km = points.to_numpy()

    out = np.full(len(valid_times), np.nan)
    for i, (t0, t, k) in enumerate(zip(_ns(issue_times), _ns(valid_times), np.asarray(km), strict=True)):
        run_index = np.searchsorted(runs, t0, side="right") - 1
        if run_index < 0 or np.isnan(k):
            continue
        point = points.index[np.abs(point_km - k).argmin()]
        key = (runs[run_index], point)
        if key in series:
            out[i] = np.interp(t, *series[key], left=np.nan, right=np.nan)
    return out


def baseline_table(
    telemetry: pd.DataFrame,
    segments: pd.DataFrame,
    car: CarConfig,
    forecast: pd.DataFrame | None = None,
    issue_every: str = "30min",
    leads: Sequence[int] = LEAD_TIMES_MIN,
    min_speed_kmh: float = MIN_SPEED_KMH,
) -> pd.DataFrame:
    """One row per (issue time, lead) with a measurement at the valid time; see docs/data-contracts.md."""
    tel = telemetry.assign(time_utc=pd.to_datetime(telemetry.time_utc, utc=True)).set_index("time_utc")
    tel = tel.sort_index()
    sky = clear_sky(tel.index, *route_position(tel.km, segments))
    include = (tel.speed_kmh >= min_speed_kmh) & (sky.elevation_deg > 0)
    persisted = persistence(tel.array_w)
    issues = tel.index[tel.index == tel.index.floor(issue_every)]

    frames = []
    for lead in leads:
        valid = issues + pd.Timedelta(minutes=lead)
        frames.append(
            pd.DataFrame(
                {
                    "issue_time_utc": issues,
                    "lead_minutes": lead,
                    "time_utc": valid,
                    "km": tel.km.reindex(valid).to_numpy(),
                    "observed_w": tel.array_w.reindex(valid).to_numpy(),
                    "include": include.reindex(valid, fill_value=False).to_numpy(),
                    "persistence_w": persisted.reindex(issues).to_numpy(),
                    "clear_sky_w": array_power_w(car, sky.ghi_w_m2.reindex(valid)).to_numpy(),
                }
            )
        )
    table = pd.concat(frames, ignore_index=True)
    table = table[table.observed_w.notna()].reset_index(drop=True)
    if forecast is not None:
        table["forecast_w"] = forecast_array_w(forecast, car, table.issue_time_utc, table.time_utc, table.km)
    return table


def read_forecasts(folder: Path, model: str | None) -> pd.DataFrame | None:
    files = sorted(folder.glob("*.parquet")) if folder.is_dir() else []
    if not files:
        return None
    forecast = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    if "km" not in forecast.columns:
        raise SystemExit(f"{folder}: forecasts need a `km` column per point to match the car's position")
    if model is not None:
        forecast = forecast[forecast.model == model]
        if forecast.empty:
            raise SystemExit(f"{folder}: no forecasts from model {model!r}")
    elif "model" in forecast and forecast.model.nunique() > 1:
        raise SystemExit(f"{folder} holds models {sorted(forecast.model.unique())}: pick one with --model")
    return forecast


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Baseline array-power forecasts and their errors.")
    parser.add_argument("--telemetry", type=Path, default=Path("data/reference/telemetry.parquet"))
    parser.add_argument("--segments", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--forecasts", type=Path, default=Path("data/forecasts/historical"))
    parser.add_argument("--model", help="weather model to score when the forecasts hold several")
    parser.add_argument(
        "--car", type=Path, required=True, help="profile of the car that produced the telemetry (YAML)"
    )
    parser.add_argument("--out", type=Path, default=Path("data/evaluation/baselines.parquet"))
    args = parser.parse_args(argv)
    if not args.telemetry.exists():
        raise SystemExit(f"{args.telemetry} not found: build the reference telemetry first (DAT-08)")

    forecast = read_forecasts(args.forecasts, args.model)
    table = baseline_table(
        pd.read_parquet(args.telemetry),
        pd.read_parquet(args.segments),
        CarConfig.from_yaml(args.car),
        forecast,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    table.to_parquet(args.out, index=False)
    print(f"Wrote {args.out}: {len(table)} rows, {int(table.include.sum())} in daylight while driving")
    if forecast is None:
        print(f"No forecasts in {args.forecasts}: forecast baseline skipped")

    driving = table[table.include]
    if driving.empty:
        raise SystemExit("No daylight driving rows: nothing to score")
    _print_scores("all daylight driving rows", driving, ["persistence_w", "clear_sky_w"])
    if forecast is None:
        return
    # Scored apart so a short forecast does not shrink the other baselines' sample.
    covered = driving[driving.forecast_w.notna()]
    print(f"Forecast covers {len(covered)} of {len(driving)} daylight driving rows")
    if covered.empty:
        raise SystemExit("No forecast run issued before these times: is issue_time_utc the run time?")
    _print_scores("rows the forecast covers", covered, ["persistence_w", "clear_sky_w", "forecast_w"])


def _print_scores(title: str, table: pd.DataFrame, models: list[str]) -> None:
    scores = score_by_lead(table, models, baseline="persistence_w")
    print(f"Array power error (W) by lead time on {title}; skill on RMSE against persistence:")
    print(scores.to_string(index=False, float_format=lambda x: f"{x:.3f}"))


if __name__ == "__main__":
    main()
