"""Historical forecasts for the reference race (WX-05): what the forecast said at the time.

A fair back-test must plan with the forecast as it was available before each race day, not with the
weather that happened. Open-Meteo keeps two archives; each gives one folder, so the two are never
read together (each holds, per run, only the hours at its own lead: read together, a run would
seem to cover both ranges and interpolation would invent the hours between):

- `evening_before/forecast.parquet`: the Previous Runs API, `<variable>_previous_day1`: the value
  the model predicted at least 24 h before each valid time. The plan made the night before.
- `morning_of/forecast.parquet`: the Historical Forecast API, which stitches the first hours of
  each model run into one series (each hour from a run started 1-6 h earlier). Those runs are
  published only after a delay, so most of these values became public after the hour they forecast:
  a best case, close to what happened, not a forecast anyone could plan with in advance.

Neither archive says which run a value came from. `model_run_utc` is the run it most likely came
from: the last 00/06/12/18 UTC start at least 24 h (`evening_before`) or 1 h (`morning_of`) before
the hour. `issue_time_utc` is when that run was public: its start plus the model's publish delay
(`PUBLISH_DELAY_H`, conservative). Back-tests that use only forecasts with `issue_time_utc` before
their own time therefore never see a forecast before it was published. Say the lead times in the
back-test report.

Both cover the reference race window (`reference_race` in the race config) at the forecast points
(`data/route/forecast_points.parquet`, WX-02), in the live forecast's columns
(`data/forecasts/forecast.parquet`) plus each point's route `km`, which back-tests match the car's
position on. The archives do not change, so responses are cached for good.

Run (reads the race config and data/route/forecast_points.parquet; writes
data/forecasts/historical/evening_before/forecast.parquet and .../morning_of/forecast.parquet):
    python -m solar_race_planner.ingest.historical_forecasts
"""

import argparse
import hashlib
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import yaml

from solar_race_planner.ingest.open_meteo import OUTPUT_COLUMNS, RETRYABLE_STATUS_CODES, WEATHER_VARIABLES

HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
PREVIOUS_RUNS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
USER_AGENT = "solar-race-planner"
COLUMNS = (*OUTPUT_COLUMNS, "km")
RUN_EVERY = "6h"  # global models start a run every 6 h (00/06/12/18 UTC)
STEP_MINUTES = 60  # hourly values, each the mean over the preceding hour
CHUNK_DAYS = 14  # days per request: a 2-month window for 60 points times out
POINTS_PER_REQUEST = 60
TIMEOUT_SECONDS = 120.0  # archive requests are slower than live ones
MAX_RETRIES = 4
# Hours from a run's start until it is public (GFS and ICON about 3-5 h, ECMWF open data about 6-8 h).
# The upper end, so a back-test never uses a run too early. `best_match` blends models: the slowest.
PUBLISH_DELAY_H = {
    "ecmwf_ifs": 8.0,
    "ecmwf_ifs025": 8.0,
    "gfs_seamless": 5.0,
    "icon_seamless": 5.0,
    "ukmo_seamless": 6.0,
}
DEFAULT_PUBLISH_DELAY_H = max(PUBLISH_DELAY_H.values())  # best_match and any other model


@dataclass(frozen=True)
class Variant:
    name: str  # the output folder's name
    base_url: str
    previous_day: int | None  # Previous Runs API offset in days; None: the Historical Forecast API
    min_lead: pd.Timedelta  # the run started at least this long before the valid time


VARIANTS = (
    Variant("evening_before", PREVIOUS_RUNS_URL, previous_day=1, min_lead=pd.Timedelta(hours=24)),
    Variant("morning_of", HISTORICAL_FORECAST_URL, previous_day=None, min_lead=pd.Timedelta(hours=1)),
)


@dataclass(frozen=True)
class Point:
    point_id: str
    km: float
    lat: float
    lon: float


def load_points(path: Path) -> list[Point]:
    """The forecast points (WX-02): `point_id`, `km`, `lat`, `lon`."""
    points = pd.read_parquet(path, columns=["point_id", "km", "lat", "lon"])
    return [Point(str(p.point_id), float(p.km), float(p.lat), float(p.lon)) for p in points.itertuples()]


def request_params(variant: Variant, points: Sequence[Point], first: date, last: date, model: str) -> dict:
    suffix = suffix_of(variant)
    return {
        "latitude": ",".join(f"{p.lat:.5f}" for p in points),
        "longitude": ",".join(f"{p.lon:.5f}" for p in points),
        "hourly": ",".join(f"{v}{suffix}" for v in WEATHER_VARIABLES),
        "models": model,
        "start_date": first.isoformat(),
        "end_date": last.isoformat(),
        "timezone": "UTC",
        "wind_speed_unit": "ms",
    }


def suffix_of(variant: Variant) -> str:
    return "" if variant.previous_day is None else f"_previous_day{variant.previous_day}"


def publish_delay(model: str) -> pd.Timedelta:
    """How long after its start a run of `model` was public (conservative)."""
    return pd.Timedelta(hours=PUBLISH_DELAY_H.get(model, DEFAULT_PUBLISH_DELAY_H))


def run_times(time_utc: pd.Series, min_lead: pd.Timedelta) -> pd.Series:
    """The last 6-hourly run start at least `min_lead` before each valid time."""
    return (time_utc - min_lead).dt.floor(RUN_EVERY).dt.as_unit("s")


def parse(
    payload: Any,
    variant: Variant,
    points: Sequence[Point],
    model: str,
    url: str,
    delay: pd.Timedelta | None = None,
) -> pd.DataFrame:
    """One row per (point, hour), in the live forecast's columns plus `km`. Missing values stay NaN.
    `issue_time_utc` is the run's start plus `delay` (default: the model's publish delay)."""
    items = payload if isinstance(payload, list) else [payload]  # a list for two or more places
    if len(items) != len(points):
        raise ValueError(f"expected {len(points)} places from Open-Meteo, got {len(items)}")
    suffix = suffix_of(variant)
    frames = []
    for point, item in zip(points, items, strict=True):
        hourly = item["hourly"]
        times = pd.to_datetime(hourly["time"], utc=True).as_unit("s")
        missing = [None] * len(times)  # a variable the archive lacks: keep the hours, NaN values
        frame = pd.DataFrame(
            {
                v: pd.to_numeric(
                    pd.Series(hourly.get(f"{v}{suffix}") or missing, dtype=object), errors="coerce"
                )
                for v in WEATHER_VARIABLES
            }
        )
        frame["time_utc"] = times
        frames.append(frame.assign(point_id=point.point_id, km=point.km))
    out = pd.concat(frames, ignore_index=True)
    run = run_times(out.time_utc, variant.min_lead)
    public = (run + (publish_delay(model) if delay is None else delay)).dt.as_unit("s")
    out = out.assign(
        step_minutes=STEP_MINUTES, model=model, model_run_utc=run, issue_time_utc=public, request_url=url
    )
    return out[list(COLUMNS)]


def date_chunks(first: date, last: date, days: int) -> list[tuple[date, date]]:
    """Consecutive (first, last) day ranges of at most `days`, covering first..last."""
    starts = [first + timedelta(days=d) for d in range(0, (last - first).days + 1, days)]
    return [(s, min(s + timedelta(days=days - 1), last)) for s in starts]


def get_json(
    client: httpx.Client,
    url: str,
    params: dict,
    cache_dir: Path | None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[Any, str]:
    """The JSON answer and the full request URL; from the cache when there, kept for good."""
    request = client.build_request("GET", url, params=params, headers={"User-Agent": USER_AGENT})
    full_url = str(request.url)
    cache = cache_dir / f"{hashlib.sha256(full_url.encode()).hexdigest()[:16]}.json" if cache_dir else None
    if cache is not None and cache.exists():
        return json.loads(cache.read_text()), full_url
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = client.send(request)
            if response.status_code not in RETRYABLE_STATUS_CODES or attempt == MAX_RETRIES:
                response.raise_for_status()
                break
        except httpx.TransportError:
            if attempt == MAX_RETRIES:
                raise
        sleep(min(60.0, 2.0**attempt))
    payload = response.json()
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(payload))
    return payload, full_url


def fetch_variant(
    variant: Variant,
    points: Sequence[Point],
    window: tuple[date, date],
    model: str = "best_match",
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    delay: pd.Timedelta | None = None,
) -> pd.DataFrame:
    """One archive's forecast for the points over the window, `CHUNK_DAYS` and
    `POINTS_PER_REQUEST` at a time, so each request stays small enough to answer."""
    client = http_client or httpx.Client(timeout=TIMEOUT_SECONDS)
    frames = []
    try:
        for first, last in date_chunks(*window, CHUNK_DAYS):
            for i in range(0, len(points), POINTS_PER_REQUEST):
                batch = points[i : i + POINTS_PER_REQUEST]
                params = request_params(variant, batch, first, last, model)
                payload, url = get_json(client, variant.base_url, params, cache_dir, sleep)
                frames.append(parse(payload, variant, batch, model, url, delay))
    finally:
        if http_client is None:
            client.close()
    if not frames:
        return pd.DataFrame(columns=list(COLUMNS))
    forecast = pd.concat(frames, ignore_index=True)
    return forecast.sort_values(["km", "time_utc"], ignore_index=True)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Historical forecasts for the reference race.")
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument("--points", type=Path, default=Path("data/route/forecast_points.parquet"))
    parser.add_argument("--out", type=Path, default=Path("data/forecasts/historical"))
    parser.add_argument("--model", default="best_match", help="one Open-Meteo model")
    parser.add_argument(
        "--publish-delay-hours",
        type=float,
        help=f"hours from a run's start until it is public (default: per model, {DEFAULT_PUBLISH_DELAY_H:g} "
        "for best_match)",
    )
    args = parser.parse_args(argv)

    if not args.points.exists():
        raise SystemExit(
            f"{args.points} is missing: run `python -m solar_race_planner.ingest.forecast_points`"
        )
    # Imported here: stations needs the geo extra, which the API image (and the live forecast
    # refresh, which imports this module) does not install
    from solar_race_planner.ingest.stations import reference_window

    race = yaml.safe_load(args.config.read_text())
    window = reference_window(race["reference_race"])
    points = load_points(args.points)

    args.out.mkdir(parents=True, exist_ok=True)
    print(f"{len(points)} points, {window[0]} to {window[1]}, model {args.model}")
    delay = None if args.publish_delay_hours is None else pd.Timedelta(hours=args.publish_delay_hours)
    for variant in VARIANTS:
        forecast = fetch_variant(variant, points, window, args.model, args.out / "raw", delay=delay)
        run_lead = (forecast.time_utc - forecast.model_run_utc).dt.total_seconds() / 3600
        public_lead = (forecast.time_utc - forecast.issue_time_utc).dt.total_seconds() / 3600
        out = args.out / variant.name / "forecast.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        forecast.to_parquet(out, index=False)
        print(
            f"  {variant.name:<15} {len(forecast):>8} rows, lead from the run's start "
            f"{run_lead.min():.0f}-{run_lead.max():.0f} h, from publication "
            f"{public_lead.min():.0f}-{public_lead.max():.0f} h, "
            f"{int(forecast.shortwave_radiation.isna().sum())} missing GHI -> {out}"
        )


if __name__ == "__main__":
    main()
