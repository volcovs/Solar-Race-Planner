"""Surface roughness length z0 and dominant land cover per route segment (DAT-05).

Samples ESA WorldCover 10 m (v200, 2021) via Google Earth Engine (`ESA/WorldCover/v200`)
over a +-50 m corridor on both sides of each segment while masking the +-10 m road centreline
so asphalt/road pixels do not bias roughness. Per-segment pixel mixes are aggregated via a
weighted log-average using the literature lookup table in `solar_race_planner.model.wind`.

Run (reads and updates data/route/segments.parquet; writes data/route/segments_roughness.meta.json):
    python -m solar_race_planner.ingest.roughness
"""

import argparse
import json
import math
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from shapely.geometry import MultiPolygon, Polygon

from solar_race_planner.ingest.gee import init_gee_from_key
from solar_race_planner.ingest.line import GEOD
from solar_race_planner.model.wind import (
    DEFAULT_Z0_M,
    WORLDCOVER_CLASS_NAMES,
    WORLDCOVER_Z0_M,
    dominant_worldcover_class,
    z0_from_class_mix,
)

DATASET_ID = "ESA/WorldCover/v200"
BAND_NAME = "Map"
SCALE_M = 10
CORRIDOR_HALF_WIDTH_M = 50.0
ROAD_MASK_HALF_WIDTH_M = 10.0
DEFAULT_BATCH_SIZE = 500
WORLDCOVER_ATTRIBUTION = (
    "© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) "
    "processed by ESA WorldCover consortium"
)


def _corridor_polygon_coords(
    lon: np.ndarray,
    lat: np.ndarray,
    heading_deg: np.ndarray,
    length_m: np.ndarray,
    inner_m: float = ROAD_MASK_HALF_WIDTH_M,
    outer_m: float = CORRIDOR_HALF_WIDTH_M,
) -> list[list[list[list[float]]]]:
    """Build GeoJSON MultiPolygon coordinates for left and right roadside strips per segment.

    Each segment gets two rectangular strips spanning `inner_m..outer_m` perpendicular to
    `heading_deg` on either side of the road, masking the `-inner_m..+inner_m` road centreline.
    """
    if inner_m < 0 or outer_m <= inner_m:
        raise ValueError(f"Expected 0 <= inner_m < outer_m, got inner_m={inner_m}, outer_m={outer_m}")
    if np.any(length_m <= 0):
        raise ValueError("Segment lengths must be positive")

    half_len = length_m / 2.0
    heading = heading_deg % 360.0
    back_lon, back_lat, _ = GEOD.fwd(lon, lat, (heading + 180.0) % 360.0, half_len)
    front_lon, front_lat, _ = GEOD.fwd(lon, lat, heading, half_len)

    inner_d = np.full_like(half_len, inner_m)
    outer_d = np.full_like(half_len, outer_m)

    def _strip_corners(side_bearing: np.ndarray) -> np.ndarray:
        b_in_lon, b_in_lat, _ = GEOD.fwd(back_lon, back_lat, side_bearing, inner_d)
        b_out_lon, b_out_lat, _ = GEOD.fwd(back_lon, back_lat, side_bearing, outer_d)
        f_out_lon, f_out_lat, _ = GEOD.fwd(front_lon, front_lat, side_bearing, outer_d)
        f_in_lon, f_in_lat, _ = GEOD.fwd(front_lon, front_lat, side_bearing, inner_d)
        # Shape: (N, 5, 2) closed exterior ring in [lon, lat] order.
        return np.stack(
            [
                np.column_stack([b_in_lon, b_in_lat]),
                np.column_stack([b_out_lon, b_out_lat]),
                np.column_stack([f_out_lon, f_out_lat]),
                np.column_stack([f_in_lon, f_in_lat]),
                np.column_stack([b_in_lon, b_in_lat]),
            ],
            axis=1,
        )

    left_rings = _strip_corners((heading - 90.0) % 360.0)
    right_rings = _strip_corners((heading + 90.0) % 360.0)

    return [[[left_rings[i].tolist()], [right_rings[i].tolist()]] for i in range(len(lon))]


def segment_corridor(
    lon: float,
    lat: float,
    heading_deg: float,
    length_m: float,
    inner_m: float = ROAD_MASK_HALF_WIDTH_M,
    outer_m: float = CORRIDOR_HALF_WIDTH_M,
) -> MultiPolygon:
    """Shapely MultiPolygon of the masked two-sided roadside corridor for one segment."""
    coords = _corridor_polygon_coords(
        np.array([lon], dtype=float),
        np.array([lat], dtype=float),
        np.array([heading_deg], dtype=float),
        np.array([length_m], dtype=float),
        inner_m=inner_m,
        outer_m=outer_m,
    )[0]
    return MultiPolygon([Polygon(poly[0]) for poly in coords])


def fetch_worldcover_histograms(
    segments: pd.DataFrame,
    batch_size: int = DEFAULT_BATCH_SIZE,
    inner_m: float = ROAD_MASK_HALF_WIDTH_M,
    outer_m: float = CORRIDOR_HALF_WIDTH_M,
    ee_module: Any | None = None,
) -> dict[int, dict[str | int, float]]:
    """Sample ESA WorldCover class histograms per segment in Earth Engine."""
    if ee_module is None:
        import ee as ee_module  # lazy import so offline callers and tests need no GEE runtime

    if segments.empty:
        return {}

    worldcover = ee_module.ImageCollection(DATASET_ID).first().select(BAND_NAME)
    coords_list = _corridor_polygon_coords(
        segments["lon"].to_numpy(dtype=float),
        segments["lat"].to_numpy(dtype=float),
        segments["heading_deg"].to_numpy(dtype=float),
        np.maximum((segments["km_end"] - segments["km_start"]).to_numpy(dtype=float) * 1000.0, 1.0),
        inner_m=inner_m,
        outer_m=outer_m,
    )
    segment_ids = segments["segment_id"].to_numpy(dtype=int)

    histograms: dict[int, dict[str | int, float]] = {}
    for start in range(0, len(segments), batch_size):
        end = min(start + batch_size, len(segments))
        features = [
            ee_module.Feature(
                ee_module.Geometry.MultiPolygon(coords_list[i]),
                {"segment_id": int(segment_ids[i])},
            )
            for i in range(start, end)
        ]
        fc = ee_module.FeatureCollection(features)
        sampled = worldcover.reduceRegions(
            collection=fc,
            reducer=ee_module.Reducer.frequencyHistogram(),
            scale=SCALE_M,
        ).getInfo()
        for feat in sampled.get("features", []):
            props = feat.get("properties", {})
            seg_id = props.get("segment_id")
            if seg_id is not None:
                histograms[int(seg_id)] = props.get("histogram") or {}
        print(f"Sampled WorldCover for segments {start}..{end - 1}")

    return histograms


def add_roughness(
    segments: pd.DataFrame,
    histograms: Mapping[int, Mapping[str | int, float]],
    default_z0_m: float = DEFAULT_Z0_M,
) -> tuple[pd.DataFrame, int]:
    """Attach `z0_m` (log-averaged) and `dominant_class` to `segments`.

    Segments with no valid WorldCover pixels are interpolated in log(z0) along the route
    (and fall back to `default_z0_m` if every segment is missing).
    """
    if default_z0_m <= 0:
        raise ValueError(f"default_z0_m must be positive, got {default_z0_m}")

    df = segments.sort_values("segment_id").reset_index(drop=True).copy()
    if df.empty:
        df["z0_m"] = pd.Series(dtype="float64")
        df["dominant_class"] = pd.Series(dtype="Int32")
        return df, 0

    z0_values: list[float] = []
    dominant_values: list[int | None] = []
    missing_count = 0

    for seg_id in df["segment_id"].to_numpy(dtype=int):
        counts = histograms.get(int(seg_id), {})
        dom = dominant_worldcover_class(counts)
        if dom is None:
            z0_values.append(math.nan)
            dominant_values.append(None)
            missing_count += 1
        else:
            z0_values.append(z0_from_class_mix(counts))
            dominant_values.append(dom)

    z0_series = pd.Series(z0_values, dtype="float64")
    if z0_series.isna().all():
        z0_series = pd.Series(np.full(len(df), default_z0_m, dtype=float))
    elif z0_series.isna().any():
        log_z0 = np.log(z0_series).interpolate(method="linear").bfill().ffill()
        z0_series = np.exp(log_z0)

    df["z0_m"] = z0_series.astype("float64")
    df["dominant_class"] = pd.Series(dominant_values, dtype="Int32")
    return df, missing_count


def _get_git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Sample ESA WorldCover 10 m roughness (z0_m) along the route segments."
    )
    parser.add_argument("--segments", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--out", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--meta", type=Path, default=Path("data/route/segments_roughness.meta.json"))
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--key-path", type=Path, default=None, help="optional GEE service account JSON key")
    args = parser.parse_args(argv)

    init_gee_from_key(args.key_path)
    segments = pd.read_parquet(args.segments)
    histograms = fetch_worldcover_histograms(segments, batch_size=args.batch_size)
    enriched, missing_count = add_roughness(segments, histograms)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    enriched.to_parquet(args.out, index=False)

    class_counts = {
        WORLDCOVER_CLASS_NAMES.get(int(code), str(code)): int(count)
        for code, count in enriched["dominant_class"].dropna().value_counts().items()
    }
    meta = {
        "dataset": DATASET_ID,
        "band": BAND_NAME,
        "scale_m": SCALE_M,
        "corridor_half_width_m": CORRIDOR_HALF_WIDTH_M,
        "road_mask_half_width_m": ROAD_MASK_HALF_WIDTH_M,
        "attribution": WORLDCOVER_ATTRIBUTION,
        "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": _get_git_sha(),
        "row_count": len(enriched),
        "missing_segments": missing_count,
        "z0_table_m": {str(k): v for k, v in WORLDCOVER_Z0_M.items()},
        "dominant_class_counts": class_counts,
    }
    args.meta.parent.mkdir(parents=True, exist_ok=True)
    args.meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(
        f"Wrote {args.out}: {len(enriched)} segments, z0_m min {enriched['z0_m'].min():.4f} / "
        f"median {enriched['z0_m'].median():.4f} / max {enriched['z0_m'].max():.4f} m "
        f"({missing_count} missing)"
    )
    print(f"Wrote {args.meta}")


if __name__ == "__main__":
    main()
