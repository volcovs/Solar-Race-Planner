"""Past forecasts at the BoM stations, from the Open-Meteo Previous Runs API (AI-02).

For each hour, `previous_dayN` is the value from the run made N days earlier, so the lead time is
real, not stitched from the first hours of each run. Training data for the bias model (AI-02).

Run (reads the race config and data/stations/stations.parquet; writes
data/forecasts/stations/previous_runs.parquet):
    python -m solar_race_planner.ingest.previous_runs
"""

import argparse
import hashlib
import json
import time
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import httpx
import pandas as pd
import yaml

from solar_race_planner.ingest.open_meteo import RETRYABLE_STATUS_CODES
from solar_race_planner.ingest.stations import reference_window

PREVIOUS_RUNS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
# ACCESS-G (bom_access_global) has no previous runs, so it is not offered here.
MODELS = ("ecmwf_ifs025", "gfs_seamless", "icon_seamless")
LEAD_DAYS = (1, 2, 3)
VARIABLES = ("shortwave_radiation", "cloud_cover")
COLUMNS = ("station_id", "time_utc", "step_minutes", "model", "lead_days", *VARIABLES)


def request_params(
    stations: pd.DataFrame, start: date, end: date, models: Sequence[str], lead_days: Sequence[int]
) -> dict[str, str]:
    hourly = [f"{v}_previous_day{n}" for n in lead_days for v in VARIABLES]
    return {
        "latitude": ",".join(f"{lat:.4f}" for lat in stations.lat),
        "longitude": ",".join(f"{lon:.4f}" for lon in stations.lon),
        "hourly": ",".join(hourly),
        "models": ",".join(models),
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "timezone": "GMT",
    }


def parse(
    payload, station_ids: Sequence[int], models: Sequence[str], lead_days: Sequence[int]
) -> pd.DataFrame:
    """Long table, one row per (station, hour, model, lead); hours a run did not cover are dropped."""
    items = payload if isinstance(payload, list) else [payload]  # a list for two or more places
    if len(items) != len(station_ids):
        raise ValueError(f"expected {len(station_ids)} places from Open-Meteo, got {len(items)}")
    frames = []
    for station_id, item in zip(station_ids, items, strict=True):
        hourly = item["hourly"]
        for model in models:
            suffix = f"_{model}" if len(models) > 1 else ""  # one model: names are not suffixed
            for n in lead_days:
                columns = {v: hourly[f"{v}_previous_day{n}{suffix}"] for v in VARIABLES}
                frames.append(
                    pd.DataFrame({"time_utc": pd.to_datetime(hourly["time"], utc=True), **columns}).assign(
                        station_id=station_id, step_minutes=60, model=model, lead_days=n
                    )
                )
    table = pd.concat(frames, ignore_index=True).dropna(subset=["shortwave_radiation"])
    return table[list(COLUMNS)].astype({"station_id": "int32", "lead_days": "int8"}).reset_index(drop=True)


def send_with_retry(request: httpx.Request, attempts: int = 4) -> httpx.Response:
    """Send, retrying rate limits, server errors and dropped connections after 1, 2, 4 s."""
    with httpx.Client(timeout=120) as client:
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                response = client.send(request)
                if response.status_code not in RETRYABLE_STATUS_CODES or last:
                    return response.raise_for_status()
            except httpx.TransportError:
                if last:
                    raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def fetch(
    stations: pd.DataFrame,
    start: date,
    end: date,
    cache_dir: Path,
    models: Sequence[str] = MODELS,
    lead_days: Sequence[int] = LEAD_DAYS,
    refresh: bool = False,
) -> pd.DataFrame:
    """Past forecasts for all stations in one request; the response is cached, since it never changes."""
    request = httpx.Request(
        "GET", PREVIOUS_RUNS_URL, params=request_params(stations, start, end, models, lead_days)
    )
    cache = cache_dir / f"{hashlib.sha256(str(request.url).encode()).hexdigest()[:16]}.json"
    if cache.exists() and not refresh:
        payload = json.loads(cache.read_text())
    else:
        payload = send_with_retry(request).json()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(payload))
    return parse(payload, stations.station_id.tolist(), models, lead_days)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Past forecasts at the BoM stations (Open-Meteo Previous Runs)."
    )
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument("--stations", type=Path, default=Path("data/stations/stations.parquet"))
    parser.add_argument("--out", type=Path, default=Path("data/forecasts/stations/previous_runs.parquet"))
    parser.add_argument("--refresh", action="store_true", help="download again instead of using the cache")
    args = parser.parse_args(argv)

    race = yaml.safe_load(args.config.read_text())
    start, end = reference_window(race["reference_race"])
    table = fetch(pd.read_parquet(args.stations), start, end, args.out.parent / "raw", refresh=args.refresh)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    table.to_parquet(args.out, index=False)
    counts = table.groupby(["model", "lead_days"]).size().unstack()
    print(f"Wrote {args.out}: {len(table)} rows, {start} to {end}; hours per model and lead day:")
    print(counts.to_string())


if __name__ == "__main__":
    main()
