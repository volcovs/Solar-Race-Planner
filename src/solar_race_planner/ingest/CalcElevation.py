from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import ee
import geopandas as gpd
import pandas as pd

# Import the helper you just tested
from solar_race_planner.ingest.GEE_API_test import init_gee_from_key

INPUT_SEGMENTS = Path("data/route_segments.parquet")
OUTPUT_SEGMENTS = Path("data/route_segments.parquet")
META_PATH = Path("data/route_segments.meta.json")
DATASET_ID = "COPERNICUS/DEM/GLO30"


def fetch_elevation_batches(gdf: gpd.GeoDataFrame, batch_size: int = 2500) -> pd.DataFrame:
    dem = ee.ImageCollection(DATASET_ID).mosaic().select("DEM")
    results: list[dict] = []

    for start in range(0, len(gdf), batch_size):
        chunk = gdf.iloc[start : start + batch_size]
        features = [
            ee.Feature(
                ee.Geometry.Point([float(row.lon), float(row.lat)]),
                {"segment_id": int(row.segment_id)},
            )
            for row in chunk.itertuples()
        ]
        fc = ee.FeatureCollection(features)

        # Sample DEM at native 30 m scale
        sampled = dem.sampleRegions(collection=fc, scale=30, geometries=False).getInfo()
        results.extend(feat["properties"] for feat in sampled["features"])
        print(f"Fetched elevation for segments {start}..{start + len(chunk) - 1}")

    return pd.DataFrame(results).rename(columns={"DEM": "elevation_raw_m"})


def get_git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def main() -> None:
    init_gee_from_key()
    gdf = gpd.read_parquet(INPUT_SEGMENTS).sort_values("segment_id").reset_index(drop=True)

    elev_df = fetch_elevation_batches(gdf)
    gdf = gdf.merge(elev_df, on="segment_id", how="left")

    # Fill any rare missing pixel and smooth over a 5-segment (500 m) centered rolling window
    gdf["elevation_raw_m"] = gdf["elevation_raw_m"].interpolate(method="linear").bfill().ffill()
    gdf["elevation_m"] = (
        gdf["elevation_raw_m"].rolling(window=5, center=True, min_periods=1).mean()
    )

    # Compute grade (%) using segment length in meters
    segment_len_m = (gdf["km_end"] - gdf["km_start"]) * 1000.0
    delta_elev_m = gdf["elevation_m"].diff().fillna(0.0)
    gdf["grade_pct"] = (delta_elev_m / segment_len_m) * 100.0

    # Sanity check required by DAT-04: print total climb and descent
    diffs = gdf["elevation_m"].diff().dropna()
    total_climb = diffs[diffs > 0].sum()
    total_descent = -diffs[diffs < 0].sum()
    print(f"Total climb: {total_climb:.0f} m | Total descent: {total_descent:.0f} m")

    # Save GeoParquet + provenance sidecar
    gdf.drop(columns=["elevation_raw_m"]).to_parquet(OUTPUT_SEGMENTS, index=False)

    meta = {
        "dataset": DATASET_ID,
        "vertical_datum": "EGM2008 (EPSG:3855)",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_sha": get_git_sha(),
        "row_count": len(gdf),
        "total_climb_m": round(float(total_climb), 1),
        "total_descent_m": round(float(total_descent), 1),
    }
    META_PATH.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Saved {OUTPUT_SEGMENTS} and {META_PATH}")


if __name__ == "__main__":
    main()
