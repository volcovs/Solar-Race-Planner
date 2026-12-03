"""CSV-drop folder ingestion for live vehicle telemetry."""

import argparse
import csv
import logging
import os
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from solar_race_planner.serve.schemas.telemetry import TelemetryIn
from solar_race_planner.storage.access import _as_utc, save_telemetry_reading
from solar_race_planner.storage.db import SessionLocal
from solar_race_planner.storage.models import TelemetryReading

logger = logging.getLogger(__name__)

_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "timestamp": ("timestamp", "recorded_at", "time_utc"),
    "km": ("km", "route_km"),
    "lat": ("lat", "latitude"),
    "lon": ("lon", "longitude"),
    "soc": ("soc", "battery_soc"),
    "array_power_w": ("array_power_w", "array_w"),
    "speed_kmh": ("speed_kmh",),
    "motor_power_w": ("motor_power_w",),
}


def _normalize_row(raw_row: dict[str | None, str | None]) -> dict[str, object]:
    """Map CSV header aliases to TelemetryIn field names, converting blanks to None."""
    cleaned = {
        k.strip().lower(): (v.strip() if isinstance(v, str) else v)
        for k, v in raw_row.items()
        if k is not None
    }
    mapped: dict[str, object] = {}
    for field, aliases in _COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in cleaned:
                val = cleaned[alias]
                mapped[field] = None if val in ("", None) else val
                break
    return mapped


def _reading_exists(session: Session, payload: TelemetryIn) -> bool:
    """Check whether an identical telemetry reading is already persisted."""
    candidates = (
        session.execute(
            select(TelemetryReading).where(
                TelemetryReading.battery_soc == payload.soc,
                TelemetryReading.array_power_w == payload.array_power_w,
            )
        )
        .scalars()
        .all()
    )
    for row in candidates:
        if _as_utc(row.recorded_at) != payload.timestamp:
            continue
        if payload.km is not None and row.km != payload.km:
            continue
        if payload.lat is not None and (row.latitude != payload.lat or row.longitude != payload.lon):
            continue
        return True
    return False


def ingest_telemetry_csv(session: Session, csv_path: Path | str) -> int:
    """Parse, validate, deduplicate, and persist telemetry rows from a CSV file."""
    path = Path(csv_path)
    if not path.is_file():
        logger.warning("Telemetry CSV file not found: %s", path)
        return 0

    inserted = 0
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for line_num, raw_row in enumerate(reader, start=2):
            normalized = _normalize_row(raw_row)
            if not normalized:
                continue
            try:
                payload = TelemetryIn.model_validate(normalized)
            except ValidationError as exc:
                logger.warning("Skipping invalid telemetry row %s:%d: %s", path.name, line_num, exc)
                continue

            if _reading_exists(session, payload):
                continue

            save_telemetry_reading(session, payload.to_storage_dict())
            inserted += 1

    return inserted


def ingest_telemetry_drop_dir(session: Session, drop_dir: Path | str | None = None) -> int:
    """Ingest all CSV files from `drop_dir` (or TELEMETRY_DROP_DIR / SRP_TELEMETRY_DROP_DIR).

    Missing, unset, or empty folders are handled gracefully and return 0.
    """
    raw_dir = (
        str(drop_dir)
        if drop_dir is not None
        else (os.environ.get("TELEMETRY_DROP_DIR") or os.environ.get("SRP_TELEMETRY_DROP_DIR") or "").strip()
    )
    if not raw_dir:
        logger.debug("TELEMETRY_DROP_DIR is unset; skipping CSV-drop telemetry ingestion.")
        return 0

    folder = Path(raw_dir)
    if not folder.exists() or not folder.is_dir():
        logger.info("Telemetry drop directory does not exist: %s", folder)
        return 0

    total = 0
    for csv_file in sorted(folder.glob("*.csv")):
        total += ingest_telemetry_csv(session, csv_file)
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest live telemetry CSV files from drop folder.")
    parser.add_argument(
        "--drop-dir",
        type=Path,
        default=None,
        help="Path to CSV drop folder (defaults to TELEMETRY_DROP_DIR env var).",
    )
    args = parser.parse_args()

    session = SessionLocal()
    try:
        count = ingest_telemetry_drop_dir(session, args.drop_dir)
        print(f"Ingested {count} new telemetry reading(s).")
    finally:
        session.close()


if __name__ == "__main__":
    main()
