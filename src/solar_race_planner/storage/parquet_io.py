"""Parquet import and export helpers for local offline work."""

from pathlib import Path

import pandas as pd
from sqlalchemy.orm import Session

from solar_race_planner.storage.access import get_route_segments, insert_route_segments

 # Map from the segments.parquet column names to the ORM / DB column names.
_PARQUET_TO_DB: dict[str, str] = {
    "segment_id": "segment_index",
    "km_start": "km",  # use the segment start as the representative km value
    "lat": "latitude",
    "lon": "longitude",
    "control_stop": "is_control_stop",
    "grade_pct": "slope_pct",
    "z0_m": "roughness_z0",
}

# Columns produced by segments.parquet that have no DB counterpart — drop them.
_PARQUET_DROP = {"km_end"}


def export_route_to_parquet(session: Session, output_path: Path | str) -> int:
    """Export route segments to a Parquet file."""
    segments = get_route_segments(session)
    if not segments:
        return 0
    data = [
        {
            "segment_index": s.segment_index,
            "km": s.km,
            "latitude": s.latitude,
            "longitude": s.longitude,
            "elevation_m": s.elevation_m,
            "slope_pct": s.slope_pct,
            "heading_deg": s.heading_deg,
            "speed_limit_kmh": s.speed_limit_kmh,
            "roughness_z0": s.roughness_z0,
            "is_control_stop": s.is_control_stop,
            "control_stop_name": s.control_stop_name,
        }
        for s in segments
    ]
    df = pd.DataFrame(data)
    df.to_parquet(output_path, index=False)
    return len(df)


def import_route_from_parquet(session: Session, input_path: Path | str) -> int:
    """Load route segments from a DAT-02 segments.parquet file into PostGIS/Postgres.

    Renames columns from the ingest schema (segment_id, km_start, lat, …) to the
    database schema (segment_index, km, latitude, …) and drops columns that have no
    DB counterpart (km_end).  Existing rows with the same segment_index are skipped
    via INSERT … ON CONFLICT DO NOTHING so a second import is safe.
    """
    df = pd.read_parquet(input_path)

    # Drop columns not needed in the DB
    df = df.drop(columns=[c for c in _PARQUET_DROP if c in df.columns])

    # Rename ingest column names to DB column names
    df = df.rename(columns={k: v for k, v in _PARQUET_TO_DB.items() if k in df.columns})

    # Convert pandas NaN / pd.NA to None so SQLAlchemy/DB drivers receive NULL
    records = [
        {k: (None if pd.isna(v) else v) for k, v in row.items()} for row in df.to_dict(orient="records")
    ]
    return insert_route_segments(session, records)
