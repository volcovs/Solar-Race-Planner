"""A past race in the app: its forecasts as they were issued, and a plan made on them.

Fetches Open-Meteo's Previous Runs archive (the `evening_before` variant of
`ingest.historical_forecasts`: each hour as forecast at least 24 h before it) along the route for the
race week, stores it in `weather_forecasts` as one issue dated when its first value was public, and
plans the race from the start line on it. The web app then offers that race in its race-date picker
(GET /plans) next to the current one. Archived issues are never pruned by the live refresh.

The archive has no ensemble, so the plan's P10/P90 bands are derived from the forecast GHI, as the
planner does for any forecast without bands.

Run once per past race (defaults: the race config's `reference_race`, 08:00 race time on its first day):
    python -m solar_race_planner.ingest.archived_forecast
    python -m solar_race_planner.ingest.archived_forecast --start 2025-08-24T08:00+09:30
"""

import argparse
import logging
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

from solar_race_planner.ingest.forecast_contract import validate
from solar_race_planner.ingest.forecast_refresh import data_dir, database_rows, ensure_route, store
from solar_race_planner.ingest.historical_forecasts import VARIANTS, fetch_variant, load_points

logger = logging.getLogger(__name__)

MODEL = "ecmwf_ifs025"  # the live refresh's model family (ECMWF IFS)
RACE_DAYS = 7  # fetched from the day before the start: a race week and a day to spare
START_CLOCK = time(8, 0)  # race time


def reference_start(config: Path) -> datetime:
    """08:00 race time on the race config's reference race's first day."""
    reference = yaml.safe_load(config.read_text())["reference_race"]
    first = date.fromisoformat(str(reference["first_day"]))
    return datetime.combine(first, START_CLOCK, ZoneInfo(reference["timezone"]))


def fetch(start: datetime, points_path: Path, cache: Path) -> pd.DataFrame:
    """The race week's forecasts as issued a day ahead, at the forecast points."""
    variant = next(v for v in VARIANTS if v.name == "evening_before")
    first = start.date() - timedelta(days=1)
    return fetch_variant(
        variant, load_points(points_path), (first, first + timedelta(days=RACE_DAYS)), MODEL, cache
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Load a past race's forecasts as issued and plan it.")
    root = data_dir()
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument("--start", help="race start, ISO 8601 with a zone (default: the reference race)")
    parser.add_argument("--points", type=Path, default=root / "route/forecast_points.parquet")
    parser.add_argument("--segments", type=Path, default=root / "route/segments.parquet")
    parser.add_argument("--cache", type=Path, default=root / "forecasts/historical/raw")
    parser.add_argument("--no-plan", action="store_true", help="store the forecast only")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    start = datetime.fromisoformat(args.start) if args.start else reference_start(args.config)
    if start.tzinfo is None:
        raise SystemExit(f"--start needs a zone, e.g. 2025-08-24T08:00+09:30; got {args.start!r}")

    from solar_race_planner.serve.job_runner import plan_from_start
    from solar_race_planner.storage import access
    from solar_race_planner.storage.db import SessionLocal

    ensure_route(SessionLocal, args.segments)
    forecast = fetch(start, args.points, args.cache)
    problems = validate(forecast)
    if problems:
        raise SystemExit(f"the archived forecast is invalid: {problems[:3]}")
    issued = pd.Timestamp(forecast.issue_time_utc.min())
    rows = database_rows(forecast, pd.read_parquet(args.points), issued)
    with SessionLocal() as session:
        store(session, rows)
    logger.info(
        "stored %s rows of the forecast issued %s, for the race starting %s", len(rows), issued, start
    )

    if not args.no_plan:
        job_id = plan_from_start(SessionLocal, start=start)
        with SessionLocal() as session:
            job = access.get_job(session, job_id)
        logger.info("plan job %s %s %s", job_id, job.status if job else "?", (job.error or "") if job else "")


if __name__ == "__main__":
    main()
