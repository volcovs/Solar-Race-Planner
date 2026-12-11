"""Forecast refresh after each model run, and the last good forecast kept for offline use (WX-07).

In the outback there is little signal: the app must always have the last good forecast and say how
old it is. Each refresh:

1. fetches the forecast along the route (one deterministic model, default ECMWF IFS, with the
   P10/P50/P90 bands of its ensemble: `OpenMeteoClient.fetch_forecast_with_quantiles`);
2. validates it against the forecast file contract (WX-08) and stops on any error;
3. writes it as a new `forecast_<issue_time>.parquet` (`write_forecast`: a temporary file renamed
   only once complete);
4. stores it in the database (BE-02, `weather_forecasts`), all rows in one transaction, which the
   API and the planner read (`/forecast`, `/forecast/status`);
5. only then moves the `latest.json` pointer to the new file.

If any step fails, nothing already stored changes: the last good forecast stays in the files, the
pointer and the database, and the API keeps serving it with its age. A refresh that finds the same
model run as the last good forecast stores nothing, but puts it back into a database that lost it.

`--loop` runs it shortly after each model run: the runs start at 00/06/12/18 UTC and are public
after the model's publish delay (`historical_forecasts.PUBLISH_DELAY_H`, ECMWF 8 h), so it refreshes
at 08/14/20/02 UTC, and retries every 30 min until a new run arrives.

Run (reads data/route/forecast_points.parquet and segments.parquet; writes data/forecasts/live/ and
the database in SRP_DATABASE_URL; SRP_DATA_DIR moves `data/`):
    python -m solar_race_planner.ingest.forecast_refresh            # once
    python -m solar_race_planner.ingest.forecast_refresh --loop     # after every model run
"""

import argparse
import json
import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from solar_race_planner.ingest.forecast_contract import validate, write_forecast
from solar_race_planner.ingest.historical_forecasts import publish_delay
from solar_race_planner.ingest.open_meteo import OpenMeteoClient, RoutePoint
from solar_race_planner.ingest.open_meteo_ensemble import (
    ENSEMBLE_FOR_DETERMINISTIC,
    attach_quantiles,
    point_headings,
)
from solar_race_planner.storage.models import RouteSegment, WeatherForecast

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "ecmwf_ifs"
RUN_START_HOURS = (0, 6, 12, 18)  # UTC
RETRY = timedelta(minutes=30)
ARCHIVE_AFTER = timedelta(days=30)  # an issue this much older than the newest is an archived race's
KEEP_ISSUES = 8  # forecast issues kept in the database (2 days of 6-hourly runs); older ones are pruned
POINTER = "latest.json"


def data_dir() -> Path:
    """`data/`, or SRP_DATA_DIR (the containers mount it at /data)."""
    return Path(os.environ.get("SRP_DATA_DIR", "data"))


@dataclass(frozen=True)
class Result:
    status: str  # "new", "unchanged" or "failed"
    issued_at: pd.Timestamp | None = None  # the forecast now served (new, or the last good one)
    path: Path | None = None
    rows: int = 0
    error: str = ""


def issued_at(forecast: pd.DataFrame) -> pd.Timestamp:
    """When the forecast was made: its model run (the newest), or when it was fetched if unknown."""
    run = forecast["model_run_utc"].dropna() if "model_run_utc" in forecast else pd.Series(dtype=object)
    stamp = run.max() if len(run) else forecast["issue_time_utc"].min()
    return pd.Timestamp(stamp).tz_convert("UTC").as_unit("s")


def read_pointer(out_dir: Path) -> dict | None:
    """The last good forecast: `file`, `issued_at`, `rows`, `written_at`; None before the first one."""
    try:
        return json.loads((out_dir / POINTER).read_text())
    except (OSError, ValueError):
        return None


def write_pointer(out_dir: Path, path: Path, issued: pd.Timestamp, rows: int) -> None:
    """Move the pointer in one rename, so a reader sees the old one or the new one, never half."""
    info = {
        "file": path.name,
        "issued_at": issued.isoformat(),
        "rows": rows,
        "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    tmp = out_dir / f".{POINTER}.tmp"
    tmp.write_text(json.dumps(info, indent=2))
    os.replace(tmp, out_dir / POINTER)


def database_rows(forecast: pd.DataFrame, points: pd.DataFrame, issued: pd.Timestamp) -> list[dict]:
    """`weather_forecasts` rows: one per (point, hour) of the forecast, at the point's route km.

    Rows missing the values the planner needs (GHI, wind, temperature) are left out, so it falls back
    to its neighbours or to clear sky rather than reading NaN. A band the ensemble lacks is 0, which
    the planner reads as "no band" (it then derives one from GHI).
    """
    km = points.set_index(points.point_id.astype(str)).km
    table = forecast.assign(km=forecast.point_id.astype(str).map(km))
    needed = ["km", "shortwave_radiation", "wind_speed_10m", "wind_direction_10m", "temperature_2m"]
    table = table.dropna(subset=needed)

    def column(name: str) -> np.ndarray:
        values = table[name] if name in table else pd.Series(np.nan, index=table.index)
        return pd.to_numeric(values, errors="coerce").fillna(0.0).to_numpy(dtype=float)

    source = f"open-meteo {table.model.iloc[0]}" if len(table) else "open-meteo"
    columns = {
        "km": column("km"),
        "ghi_w_m2": column("shortwave_radiation"),
        "dni_w_m2": column("direct_normal_irradiance"),
        "dhi_w_m2": column("diffuse_radiation"),
        "wind_speed_ms": column("wind_speed_10m"),
        "wind_dir_deg": column("wind_direction_10m"),
        "temp_c": column("temperature_2m"),
        "ghi_p10": column("ghi_p10"),
        "ghi_p50": column("ghi_p50"),
        "ghi_p90": column("ghi_p90"),
    }
    valid = pd.to_datetime(table.time_utc, utc=True).dt.to_pydatetime()
    when = issued.to_pydatetime()
    return [
        {"issued_at": when, "valid_time": t, "source": source, **{k: float(v[i]) for k, v in columns.items()}}
        for i, t in enumerate(valid)
    ]


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def store(session: Session, rows: list[dict], keep_issues: int = KEEP_ISSUES) -> None:
    """Put the issue's rows in, replacing any rows of the same issue, in one transaction; then drop
    all but the newest `keep_issues` issues. Storing the same issue twice never duplicates it.

    Issues more than ARCHIVE_AFTER older than the newest are archived races' forecasts
    (`ingest.archived_forecast`), never pruned here."""
    issues_in = {row["issued_at"] for row in rows}
    try:
        if issues_in:
            session.execute(delete(WeatherForecast).where(WeatherForecast.issued_at.in_(issues_in)))
        session.add_all(WeatherForecast(**row) for row in rows)
        session.commit()
    except Exception:
        session.rollback()
        raise
    issues = session.execute(
        select(WeatherForecast.issued_at).distinct().order_by(WeatherForecast.issued_at.desc())
    ).scalars()
    issues = list(issues)
    live = [i for i in issues if _utc(i) >= _utc(issues[0]) - ARCHIVE_AFTER] if issues else []
    old = live[keep_issues:]
    if old:
        session.execute(delete(WeatherForecast).where(WeatherForecast.issued_at.in_(old)))
        session.commit()


def stored_issue(session: Session, issued: pd.Timestamp) -> bool:
    """Whether the database holds rows of this forecast issue."""
    when = issued.to_pydatetime()
    found = session.execute(select(WeatherForecast.id).where(WeatherForecast.issued_at == when).limit(1))
    return found.first() is not None


def restore_last_good(
    out_dir: Path, points: pd.DataFrame, session_factory: Callable[[], Session], keep_issues: int
) -> None:
    """Put the last good forecast back in the database if it is missing there (a new or reset
    database), from the file the pointer names, so it is served until the next model run."""
    last = read_pointer(out_dir)
    if not last:
        return
    issued = pd.Timestamp(last["issued_at"])
    with session_factory() as session:
        if stored_issue(session, issued):
            return
        forecast = pd.read_parquet(out_dir / last["file"])
        store(session, database_rows(forecast, points, issued), keep_issues)


def refresh(
    fetch: Callable[[], pd.DataFrame],
    points: pd.DataFrame,
    out_dir: Path,
    session_factory: Callable[[], Session] | None = None,
    keep_issues: int = KEEP_ISSUES,
) -> Result:
    """One refresh. Any failure leaves the last good forecast (files, pointer, database) as it was."""
    last = read_pointer(out_dir)
    last_issued = pd.Timestamp(last["issued_at"]) if last else None
    try:
        forecast = fetch()
    except Exception as error:  # no signal, a busy server: keep serving the last good forecast
        return Result("failed", last_issued, error=f"fetch failed: {error}")
    errors = validate(forecast)
    if errors:
        return Result("failed", last_issued, error="invalid forecast: " + "; ".join(errors[:5]))

    issued = issued_at(forecast)
    if last_issued is not None and issued <= last_issued:
        if session_factory is not None:
            try:
                restore_last_good(out_dir, points, session_factory, keep_issues)
            except Exception as error:
                return Result(
                    "failed", last_issued, error=f"restoring the last good forecast failed: {error}"
                )
        return Result("unchanged", last_issued)
    try:
        path = write_forecast(forecast, out_dir)
        rows = database_rows(forecast, points, issued)
        if session_factory is not None:
            with session_factory() as session:
                store(session, rows, keep_issues)
    except Exception as error:
        return Result("failed", last_issued, error=f"storing failed: {error}")
    write_pointer(out_dir, path, issued, len(rows))
    return Result("new", issued, path, len(rows))


def next_refresh(now: datetime, delay: timedelta) -> datetime:
    """The next time a model run becomes public: a run start (00/06/12/18 UTC) plus `delay`."""
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    slots = [day + timedelta(days=d, hours=h) + delay for d in (-1, 0, 1) for h in RUN_START_HOURS]
    return min(s for s in slots if s > now)


def ensemble_points(points: pd.DataFrame) -> pd.DataFrame:
    """The forecast points the ensemble is fetched at: every other regular point, and every named one.

    The ensembles' grid is about 25 km and the points are about 15 km apart, so a point next to a
    fetched one would get nearly the same members; fetching half of them halves the slowest, heaviest
    part of a refresh (Open-Meteo weighs an ensemble call at about 25 deterministic ones).
    """
    regular = points.kind == "regular"
    every_other = regular.cumsum() % 2 == 1
    return points[~regular | every_other]


def spread_quantiles(quantiles: pd.DataFrame, points: pd.DataFrame, fetched: pd.DataFrame) -> pd.DataFrame:
    """Every point gets the ensemble quantiles of the fetched point nearest to it along the route."""
    if quantiles.empty:
        return quantiles
    km = fetched.km.to_numpy(dtype=float)
    nearest = np.abs(points.km.to_numpy(dtype=float)[:, None] - km[None, :]).argmin(axis=1)
    source = pd.DataFrame(
        {
            "point_id": points.point_id.astype(str).to_numpy(),
            "source": fetched.point_id.astype(str).to_numpy()[nearest],
        }
    )
    spread = source.merge(quantiles.rename(columns={"point_id": "source"}), on="source", how="inner")
    return spread.drop(columns="source")[quantiles.columns]


def live_fetch(points: pd.DataFrame, segments: pd.DataFrame, model: str, forecast_days: int, cache: Path):
    """The fetch a refresh uses: the model at every forecast point, with the bands of its own ensemble
    (fetched at `ensemble_points` and spread to the rest)."""

    def as_route(frame: pd.DataFrame) -> list[RoutePoint]:
        return [RoutePoint(str(p.point_id), float(p.lat), float(p.lon)) for p in frame.itertuples()]

    headings = point_headings(points, segments)
    fetched = ensemble_points(points)
    ensemble = ENSEMBLE_FOR_DETERMINISTIC.get(model)

    def fetch() -> pd.DataFrame:
        with OpenMeteoClient(cache_dir=cache) as client:
            forecast = client.fetch_forecast(
                as_route(points), models=[model], forecast_days=forecast_days, use_cache=False
            )
            if ensemble is None:  # no ensemble for this model: the band columns stay NaN
                return attach_quantiles(forecast, pd.DataFrame())
            quantiles = client.fetch_ensemble_quantiles(
                as_route(fetched),
                models=[ensemble],
                headings=headings,
                forecast_days=forecast_days,
                use_cache=False,
            )
        return attach_quantiles(forecast, spread_quantiles(quantiles, points, fetched))

    return fetch


def ensure_route(session_factory: Callable[[], Session], segments_path: Path) -> int:
    """Load the route into `route_segments` from segments.parquet when the database has none (a new
    deployment), so one refresh gives the API its route, forecast and plan. Returns the rows loaded.
    """
    from solar_race_planner.storage.parquet_io import import_route_from_parquet

    with session_factory() as session:
        if session.execute(select(RouteSegment.id).limit(1)).first() is not None:
            return 0
        rows = import_route_from_parquet(session, segments_path)
        session.commit()
    logger.info("loaded the route: %s segments from %s", rows, segments_path)
    return rows


def plan_if_due(result: Result, session_factory: Callable[[], Session]) -> str | None:
    """Plan the race (serve.job_runner.plan_from_start) after a new forecast, or when there is a
    forecast but no plan yet, so the web app always shows a plan on the latest forecast. A failed plan
    is logged and the refresh goes on. Returns the plan job's id, None when nothing was planned.
    """
    from solar_race_planner.serve.job_runner import plan_from_start
    from solar_race_planner.storage import access

    if result.issued_at is None:
        return None
    try:
        if result.status != "new":
            with session_factory() as session:
                plan = access.current_plan(session)
                if plan is not None and not access.is_archived(plan):  # an archived race's plan isn't today's
                    return None
        job_id = plan_from_start(session_factory)
        with session_factory() as session:
            job = access.get_job(session, job_id)
        if job is not None:
            logger.info("plan job %s %s %s", job_id, job.status, job.error or "")
        return job_id
    except Exception:
        logger.exception("planning after the refresh failed; the forecast is stored")
        return None


def main(argv: Sequence[str] | None = None, sleep: Callable[[float], None] = time.sleep) -> None:
    root = data_dir()
    parser = argparse.ArgumentParser(description="Refresh the forecast after each model run.")
    parser.add_argument("--points", type=Path, default=root / "route/forecast_points.parquet")
    parser.add_argument("--segments", type=Path, default=root / "route/segments.parquet")
    parser.add_argument("--out", type=Path, default=root / "forecasts/live")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--days", type=int, default=7, help="forecast days to fetch")
    parser.add_argument("--keep-issues", type=int, default=KEEP_ISSUES)
    parser.add_argument("--no-db", action="store_true", help="write the files only")
    parser.add_argument("--loop", action="store_true", help="refresh after every model run, forever")
    parser.add_argument("--no-plan", action="store_true", help="don't plan the race after a new forecast")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    if not args.points.exists():
        raise SystemExit(
            f"{args.points} is missing: run `python -m solar_race_planner.ingest.forecast_points`"
        )
    points, segments = pd.read_parquet(args.points), pd.read_parquet(args.segments)
    session_factory = None
    if not args.no_db:
        from solar_race_planner.storage.db import SessionLocal

        session_factory = SessionLocal
        ensure_route(session_factory, args.segments)
    fetch = live_fetch(points, segments, args.model, args.days, args.out / "raw")
    delay = publish_delay(args.model)

    while True:
        result = refresh(fetch, points, args.out, session_factory, args.keep_issues)
        age = f"issued {result.issued_at:%Y-%m-%d %H:%M} UTC" if result.issued_at is not None else "none yet"
        logger.info(
            "refresh %s: %s rows, serving forecast %s %s", result.status, result.rows, age, result.error
        )
        if session_factory is not None and not args.no_plan:
            plan_if_due(result, session_factory)
        if not args.loop:
            if result.status == "failed":
                raise SystemExit(1)
            return
        now = datetime.now(UTC)
        wake = next_refresh(now, delay)
        if result.status != "new":
            wake = min(wake, now + RETRY)  # the run is late or the signal gone: try again soon
        logger.info("next refresh at %s UTC", f"{wake:%Y-%m-%d %H:%M}")
        sleep((wake - now).total_seconds())


if __name__ == "__main__":
    main()
