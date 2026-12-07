"""Roadside tree-cover fraction per route segment from ESA WorldCover (and optional Sentinel-2 NDVI).

Samples ESA WorldCover 10 m (`ESA/WorldCover/v200`) over a narrow ±20 m corridor around each
segment (and optionally Sentinel-2 L2A race-window NDVI) via Google Earth Engine, producing a
per-segment `tree_frac` column in [0, 1] for optional low-sun shading in the energy model.

Run (reads and updates data/route/segments.parquet; writes data/route/segments_tree_cover.meta.json):
    python -m solar_race_planner.ingest.tree_cover
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml
from shapely.geometry import MultiPolygon, Polygon

WORLDCOVER_DATASET_ID = "ESA/WorldCover/v200"
WORLDCOVER_BAND = "Map"
S2_DATASET_ID = "COPERNICUS/S2_SR_HARMONIZED"
SCALE_M = 10
CORRIDOR_HALF_WIDTH_M = 20.0
ROAD_MASK_HALF_WIDTH_M = 0.0
DEFAULT_BATCH_SIZE = 500

# WorldCover codes: 10 = Tree cover, 95 = Mangroves (coastal woody canopy).
TREE_COVER_CLASSES = frozenset({10, 95})
WORLDCOVER_VALID_CLASSES = frozenset({10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100})

# Sentinel-2 SCL classes to mask out (no-data, saturated, cloud shadow, cloud, cirrus, snow).
S2_MASKED_SCL_CLASSES = (0, 1, 3, 8, 9, 10, 11)
DEFAULT_MAX_CLOUD_PCT = 20.0
DEFAULT_NDVI_MIN = 0.2
DEFAULT_NDVI_FULL = 0.6
DEFAULT_NDVI_WEIGHT = 0.25

WORLDCOVER_ATTRIBUTION = (
    "© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) "
    "processed by ESA WorldCover consortium"
)

# WGS84 ellipsoid constants for geodesic forward offsets when pyproj is unavailable.
_WGS84_A = 6378137.0
_WGS84_F = 1.0 / 298.257223563
_WGS84_E2 = _WGS84_F * (2.0 - _WGS84_F)


def _fwd_wgs84(
    lon: np.ndarray, lat: np.ndarray, bearing_deg: np.ndarray | float, distance_m: np.ndarray | float
) -> tuple[np.ndarray, np.ndarray]:
    """Advance `(lon, lat)` along `bearing_deg` by `distance_m` on WGS84."""
    lon_b, lat_b, bear_b, dist_b = np.broadcast_arrays(
        np.asarray(lon, dtype=float),
        np.asarray(lat, dtype=float),
        np.asarray(bearing_deg, dtype=float),
        np.asarray(distance_m, dtype=float),
    )
    if lon_b.size == 0:
        return np.empty_like(lon_b, dtype=float), np.empty_like(lat_b, dtype=float)

    try:
        from pyproj import Geod

        out_lon, out_lat, _ = Geod(ellps="WGS84").fwd(
            lon_b.ravel(), lat_b.ravel(), bear_b.ravel(), dist_b.ravel()
        )
        return (
            np.asarray(out_lon, dtype=float).reshape(lon_b.shape),
            np.asarray(out_lat, dtype=float).reshape(lat_b.shape),
        )
    except ImportError:
        phi = np.radians(lat_b)
        az = np.radians(bear_b)
        sin_phi = np.sin(phi)
        denom = 1.0 - _WGS84_E2 * sin_phi * sin_phi
        m_radius = _WGS84_A * (1.0 - _WGS84_E2) / (denom**1.5)
        n_radius = _WGS84_A / np.sqrt(denom)

        d_north = dist_b * np.cos(az)
        d_east = dist_b * np.sin(az)
        new_lat = lat_b + np.degrees(d_north / m_radius)
        new_lon = lon_b + np.degrees(d_east / (n_radius * np.cos(phi)))
        return new_lon, new_lat


def _segment_lengths_m(segments: pd.DataFrame) -> np.ndarray:
    if "length_m" in segments.columns:
        lengths = segments["length_m"].to_numpy(dtype=float)
    elif {"km_start", "km_end"} <= set(segments.columns):
        lengths = (
            segments["km_end"].to_numpy(dtype=float) - segments["km_start"].to_numpy(dtype=float)
        ) * 1000.0
    else:
        raise ValueError("segments must provide either 'length_m' or ('km_start', 'km_end')")
    if np.any(~np.isfinite(lengths)) or np.any(lengths <= 0):
        raise ValueError("Segment lengths must be positive and finite")
    return lengths


def corridor_polygon_coords(
    lon: np.ndarray,
    lat: np.ndarray,
    heading_deg: np.ndarray,
    length_m: np.ndarray,
    inner_m: float = ROAD_MASK_HALF_WIDTH_M,
    outer_m: float = CORRIDOR_HALF_WIDTH_M,
) -> list[list[list[list[float]]]]:
    """GeoJSON MultiPolygon coordinates for each segment's ±`outer_m` corridor.

    When `inner_m == 0`, returns one rectangular strip spanning `-outer_m .. +outer_m` around the
    segment centerline. When `inner_m > 0`, returns two roadside strips spanning `inner_m .. outer_m`
    on left and right sides so the road centerline is masked.
    """
    if inner_m < 0 or outer_m <= inner_m:
        raise ValueError(f"Expected 0 <= inner_m < outer_m, got inner_m={inner_m}, outer_m={outer_m}")
    if np.any(length_m <= 0):
        raise ValueError("Segment lengths must be positive")

    half_len = length_m / 2.0
    heading = np.asarray(heading_deg, dtype=float) % 360.0
    lon_arr = np.asarray(lon, dtype=float)
    lat_arr = np.asarray(lat, dtype=float)

    back_lon, back_lat = _fwd_wgs84(lon_arr, lat_arr, (heading + 180.0) % 360.0, half_len)
    front_lon, front_lat = _fwd_wgs84(lon_arr, lat_arr, heading, half_len)

    def _strip_corners(
        left_bear: np.ndarray, left_dist: float, right_bear: np.ndarray, right_dist: float
    ) -> np.ndarray:
        b_l_lon, b_l_lat = _fwd_wgs84(back_lon, back_lat, left_bear, left_dist)
        b_r_lon, b_r_lat = _fwd_wgs84(back_lon, back_lat, right_bear, right_dist)
        f_r_lon, f_r_lat = _fwd_wgs84(front_lon, front_lat, right_bear, right_dist)
        f_l_lon, f_l_lat = _fwd_wgs84(front_lon, front_lat, left_bear, left_dist)
        return np.stack(
            [
                np.column_stack([b_l_lon, b_l_lat]),
                np.column_stack([b_r_lon, b_r_lat]),
                np.column_stack([f_r_lon, f_r_lat]),
                np.column_stack([f_l_lon, f_l_lat]),
                np.column_stack([b_l_lon, b_l_lat]),
            ],
            axis=1,
        )

    left_bear = (heading - 90.0) % 360.0
    right_bear = (heading + 90.0) % 360.0

    if inner_m == 0.0:
        full_rings = _strip_corners(left_bear, outer_m, right_bear, outer_m)
        return [[[full_rings[i].tolist()]] for i in range(len(lon_arr))]

    left_rings = _strip_corners(left_bear, outer_m, left_bear, inner_m)
    right_rings = _strip_corners(right_bear, inner_m, right_bear, outer_m)
    return [[[left_rings[i].tolist()], [right_rings[i].tolist()]] for i in range(len(lon_arr))]


def segment_corridor(
    lon: float,
    lat: float,
    heading_deg: float,
    length_m: float,
    inner_m: float = ROAD_MASK_HALF_WIDTH_M,
    outer_m: float = CORRIDOR_HALF_WIDTH_M,
) -> Polygon | MultiPolygon:
    """Shapely Polygon (or MultiPolygon when masked) of the corridor for one segment."""
    coords = corridor_polygon_coords(
        np.array([lon], dtype=float),
        np.array([lat], dtype=float),
        np.array([heading_deg], dtype=float),
        np.array([length_m], dtype=float),
        inner_m=inner_m,
        outer_m=outer_m,
    )[0]
    if len(coords) == 1:
        return Polygon(coords[0][0])
    return MultiPolygon([Polygon(poly[0]) for poly in coords])


def tree_fraction_from_histogram(
    class_counts: Mapping[int | str, float],
    tree_classes: Iterable[int] = TREE_COVER_CLASSES,
) -> float | None:
    """Compute tree-cover fraction in [0, 1] from a WorldCover pixel histogram, or None if empty."""
    tree_set = frozenset(tree_classes)
    tree_weight = 0.0
    total_weight = 0.0
    for raw_code, raw_weight in class_counts.items():
        try:
            code = int(raw_code)
            weight = float(raw_weight)
        except (TypeError, ValueError):
            continue
        if code in WORLDCOVER_VALID_CLASSES and math.isfinite(weight) and weight > 0.0:
            total_weight += weight
            if code in tree_set:
                tree_weight += weight
    if total_weight <= 0.0:
        return None
    return float(np.clip(tree_weight / total_weight, 0.0, 1.0))


def ndvi_to_tree_proxy(
    ndvi: float,
    ndvi_min: float = DEFAULT_NDVI_MIN,
    ndvi_full: float = DEFAULT_NDVI_FULL,
) -> float:
    """Map Sentinel-2 NDVI linearly onto a [0, 1] canopy-density proxy."""
    if ndvi_full <= ndvi_min:
        raise ValueError(f"Expected ndvi_full > ndvi_min, got {ndvi_min} .. {ndvi_full}")
    return float(np.clip((ndvi - ndvi_min) / (ndvi_full - ndvi_min), 0.0, 1.0))


def combine_worldcover_and_ndvi(
    wc_tree_frac: float,
    ndvi: float | None,
    ndvi_weight: float = DEFAULT_NDVI_WEIGHT,
    ndvi_min: float = DEFAULT_NDVI_MIN,
    ndvi_full: float = DEFAULT_NDVI_FULL,
) -> float:
    """Blend WorldCover tree fraction with an optional Sentinel-2 NDVI canopy proxy."""
    if not 0.0 <= ndvi_weight <= 1.0:
        raise ValueError(f"ndvi_weight must be in [0, 1], got {ndvi_weight}")
    wc = float(np.clip(wc_tree_frac, 0.0, 1.0))
    if ndvi is None or not math.isfinite(ndvi) or ndvi_weight == 0.0:
        return wc
    proxy = ndvi_to_tree_proxy(ndvi, ndvi_min=ndvi_min, ndvi_full=ndvi_full)
    return float(np.clip((1.0 - ndvi_weight) * wc + ndvi_weight * proxy, 0.0, 1.0))


def _corridor_features(
    segments: pd.DataFrame,
    inner_m: float,
    outer_m: float,
    ee_module: Any,
) -> list[Any]:
    lengths = _segment_lengths_m(segments)
    coords = corridor_polygon_coords(
        segments["lon"].to_numpy(dtype=float),
        segments["lat"].to_numpy(dtype=float),
        segments["heading_deg"].to_numpy(dtype=float),
        lengths,
        inner_m=inner_m,
        outer_m=outer_m,
    )
    seg_ids = segments["segment_id"].to_numpy(dtype=int)
    features = []
    for seg_id, multi_coords in zip(seg_ids, coords, strict=True):
        geom = (
            ee_module.Geometry.Polygon(multi_coords[0])
            if len(multi_coords) == 1
            else ee_module.Geometry.MultiPolygon(multi_coords)
        )
        features.append(ee_module.Feature(geom, {"segment_id": int(seg_id)}))
    return features


def fetch_worldcover_histograms(
    segments: pd.DataFrame,
    batch_size: int = DEFAULT_BATCH_SIZE,
    inner_m: float = ROAD_MASK_HALF_WIDTH_M,
    outer_m: float = CORRIDOR_HALF_WIDTH_M,
    ee_module: Any | None = None,
) -> dict[int, dict[str | int, float]]:
    """Sample ESA WorldCover class histograms per segment corridor in Google Earth Engine."""
    if ee_module is None:
        import ee as ee_module

    if segments.empty:
        return {}

    worldcover = ee_module.ImageCollection(WORLDCOVER_DATASET_ID).first().select(WORLDCOVER_BAND)
    features = _corridor_features(segments, inner_m=inner_m, outer_m=outer_m, ee_module=ee_module)

    histograms: dict[int, dict[str | int, float]] = {}
    for start in range(0, len(features), batch_size):
        batch = ee_module.FeatureCollection(features[start : start + batch_size])
        reduced = worldcover.reduceRegions(
            collection=batch,
            reducer=ee_module.Reducer.frequencyHistogram(),
            scale=SCALE_M,
        ).getInfo()
        for feat in reduced.get("features", []):
            props = feat.get("properties", {})
            seg_id = int(props["segment_id"])
            histograms[seg_id] = props.get("histogram") or {}
    return histograms


def fetch_sentinel2_ndvi(
    segments: pd.DataFrame,
    start_date: str,
    end_date: str,
    max_cloud_pct: float = DEFAULT_MAX_CLOUD_PCT,
    batch_size: int = DEFAULT_BATCH_SIZE,
    inner_m: float = ROAD_MASK_HALF_WIDTH_M,
    outer_m: float = CORRIDOR_HALF_WIDTH_M,
    ee_module: Any | None = None,
) -> dict[int, float]:
    """Sample cloud-masked Sentinel-2 L2A median NDVI per segment corridor in Earth Engine."""
    if ee_module is None:
        import ee as ee_module

    if segments.empty:
        return {}

    def _mask_and_ndvi(image: Any) -> Any:
        scl = image.select("SCL")
        clear = scl.neq(S2_MASKED_SCL_CLASSES[0])
        for cls_code in S2_MASKED_SCL_CLASSES[1:]:
            clear = clear.And(scl.neq(cls_code))
        return image.updateMask(clear).normalizedDifference(["B8", "B4"]).rename("NDVI")

    features = _corridor_features(segments, inner_m=inner_m, outer_m=outer_m, ee_module=ee_module)
    bounds = ee_module.FeatureCollection(features).geometry().bounds()
    s2 = (
        ee_module.ImageCollection(S2_DATASET_ID)
        .filterBounds(bounds)
        .filterDate(start_date, end_date)
        .filter(ee_module.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", max_cloud_pct))
        .map(_mask_and_ndvi)
        .median()
    )

    ndvi_values: dict[int, float] = {}
    for start in range(0, len(features), batch_size):
        batch = ee_module.FeatureCollection(features[start : start + batch_size])
        reduced = s2.reduceRegions(
            collection=batch,
            reducer=ee_module.Reducer.mean(),
            scale=SCALE_M,
        ).getInfo()
        for feat in reduced.get("features", []):
            props = feat.get("properties", {})
            seg_id = int(props["segment_id"])
            val = props.get("mean")
            if val is None:
                val = props.get("NDVI")
            if val is not None and math.isfinite(float(val)):
                ndvi_values[seg_id] = float(val)
    return ndvi_values


def add_tree_cover(
    segments: pd.DataFrame,
    histograms: Mapping[int, Mapping[str | int, float]],
    ndvi_by_segment: Mapping[int, float] | None = None,
    *,
    tree_classes: Iterable[int] = TREE_COVER_CLASSES,
    ndvi_weight: float = DEFAULT_NDVI_WEIGHT,
    ndvi_min: float = DEFAULT_NDVI_MIN,
    ndvi_full: float = DEFAULT_NDVI_FULL,
    default_tree_frac: float = 0.0,
) -> tuple[pd.DataFrame, int]:
    """Attach `tree_frac` (and `ndvi` when provided) to `segments`.

    Segments with no valid WorldCover pixels are linearly interpolated along the route (and fall
    back to `default_tree_frac` if every segment is missing). Returns `(enriched_df, missing_count)`.
    """
    if not 0.0 <= default_tree_frac <= 1.0:
        raise ValueError(f"default_tree_frac must be in [0, 1], got {default_tree_frac}")

    df = segments.sort_values("segment_id").reset_index(drop=True).copy()
    if df.empty:
        df["tree_frac"] = pd.Series(dtype="float64")
        if ndvi_by_segment is not None:
            df["ndvi"] = pd.Series(dtype="float64")
        return df, 0

    wc_fractions: list[float] = []
    missing_count = 0
    for seg_id in df["segment_id"].to_numpy(dtype=int):
        frac = tree_fraction_from_histogram(histograms.get(int(seg_id), {}), tree_classes=tree_classes)
        if frac is None:
            wc_fractions.append(math.nan)
            missing_count += 1
        else:
            wc_fractions.append(frac)

    tree_series = pd.Series(wc_fractions, dtype="float64")
    if tree_series.isna().all():
        tree_series = pd.Series(np.full(len(df), default_tree_frac, dtype=float))
    elif tree_series.isna().any():
        tree_series = tree_series.interpolate(method="linear").bfill().ffill()

    if ndvi_by_segment is not None:
        ndvi_vals = pd.Series(
            [
                float(ndvi_by_segment[int(seg_id)])
                if int(seg_id) in ndvi_by_segment and math.isfinite(float(ndvi_by_segment[int(seg_id)]))
                else math.nan
                for seg_id in df["segment_id"].to_numpy(dtype=int)
            ],
            dtype="float64",
        )
        df["ndvi"] = ndvi_vals
        combined = [
            combine_worldcover_and_ndvi(
                float(wc),
                None if math.isnan(float(ndvi)) else float(ndvi),
                ndvi_weight=ndvi_weight,
                ndvi_min=ndvi_min,
                ndvi_full=ndvi_full,
            )
            for wc, ndvi in zip(tree_series, ndvi_vals, strict=True)
        ]
        df["tree_frac"] = pd.Series(combined, dtype="float64").clip(0.0, 1.0)
    else:
        df["tree_frac"] = tree_series.clip(0.0, 1.0).astype("float64")

    return df, missing_count


def init_gee(key_path: str | Path | None = None) -> None:
    """Initialize Google Earth Engine using `key_path` / `GEE_KEY_PATH` if set, else default auth."""
    import ee

    env_path = os.environ.get("GEE_KEY_PATH")
    resolved = Path(key_path) if key_path is not None else (Path(env_path) if env_path else None)
    if resolved is None and Path("secrets/gee-key.json").exists():
        resolved = Path("secrets/gee-key.json")

    if resolved is not None:
        if not resolved.exists():
            raise FileNotFoundError(f"GEE service account key not found at: {resolved}")
        key_data = json.loads(resolved.read_text(encoding="utf-8"))
        credentials = ee.ServiceAccountCredentials(key_data["client_email"], str(resolved))
        ee.Initialize(credentials=credentials, project=key_data["project_id"])
    else:
        ee.Initialize()


def _race_ndvi_window(config_path: Path) -> tuple[str, str]:
    race = yaml.safe_load(config_path.read_text(encoding="utf-8"))["reference_race"]
    first = pd.Timestamp(race["first_day"]).date()
    last = pd.Timestamp(race["last_day"]).date()
    pad = timedelta(days=int(race.get("window_days", 28)))
    return (first - pad).isoformat(), (last + pad + timedelta(days=1)).isoformat()


def _git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Compute per-segment tree_frac in a ±20 m corridor from WorldCover "
            "(and optional Sentinel-2 NDVI)."
        )
    )
    parser.add_argument("--segments", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--out", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--meta", type=Path, default=Path("data/route/segments_tree_cover.meta.json"))
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument("--corridor-m", type=float, default=CORRIDOR_HALF_WIDTH_M)
    parser.add_argument("--road-mask-m", type=float, default=ROAD_MASK_HALF_WIDTH_M)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument(
        "--with-ndvi",
        action="store_true",
        help="also sample Sentinel-2 L2A race-window NDVI and blend into tree_frac (DAT-12)",
    )
    parser.add_argument("--ndvi-weight", type=float, default=DEFAULT_NDVI_WEIGHT)
    parser.add_argument("--key-path", type=Path, default=None, help="optional GEE service account JSON key")
    args = parser.parse_args(argv)

    init_gee(args.key_path)
    segments = pd.read_parquet(args.segments)
    histograms = fetch_worldcover_histograms(
        segments,
        batch_size=args.batch_size,
        inner_m=args.road_mask_m,
        outer_m=args.corridor_m,
    )

    ndvi_by_segment: dict[int, float] | None = None
    ndvi_window: tuple[str, str] | None = None
    if args.with_ndvi:
        ndvi_window = _race_ndvi_window(args.config)
        ndvi_by_segment = fetch_sentinel2_ndvi(
            segments,
            start_date=ndvi_window[0],
            end_date=ndvi_window[1],
            batch_size=args.batch_size,
            inner_m=args.road_mask_m,
            outer_m=args.corridor_m,
        )

    enriched, missing_count = add_tree_cover(
        segments,
        histograms,
        ndvi_by_segment=ndvi_by_segment,
        ndvi_weight=args.ndvi_weight,
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    enriched.to_parquet(args.out, index=False)

    meta = {
        "worldcover_dataset": WORLDCOVER_DATASET_ID,
        "worldcover_band": WORLDCOVER_BAND,
        "tree_classes": sorted(TREE_COVER_CLASSES),
        "sentinel2_dataset": S2_DATASET_ID if args.with_ndvi else None,
        "ndvi_window": list(ndvi_window) if ndvi_window else None,
        "ndvi_weight": args.ndvi_weight if args.with_ndvi else None,
        "scale_m": SCALE_M,
        "corridor_half_width_m": args.corridor_m,
        "road_mask_half_width_m": args.road_mask_m,
        "attribution": WORLDCOVER_ATTRIBUTION,
        "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": _git_sha(),
        "row_count": len(enriched),
        "missing_segments": missing_count,
        "tree_frac_mean": float(enriched["tree_frac"].mean()) if len(enriched) else 0.0,
        "tree_frac_gt_0_count": int((enriched["tree_frac"] > 0).sum()) if len(enriched) else 0,
    }
    args.meta.parent.mkdir(parents=True, exist_ok=True)
    args.meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(
        f"Wrote {args.out}: {len(enriched)} segments, "
        f"tree_frac mean {meta['tree_frac_mean']:.4f}, "
        f"{meta['tree_frac_gt_0_count']} segments > 0 ({missing_count} missing)"
    )
    print(f"Wrote {args.meta}")


if __name__ == "__main__":
    main()
