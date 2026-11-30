"""Solar exposure at Bureau of Meteorology stations along the route (DAT-10): an independent
check on the forecast's irradiance and training data for the bias model.

1. BoM's list of stations with daily global solar exposure is downloaded (and cached).
2. Each station is placed on the route (route km, distance off it). At most one station is kept
   per `stations.spacing_km` of route, the nearest to the road, and only stations whose record
   covers the reference race window.
3. The daily files (Climate Data Online, product IDCJAC0016) are read from
   `data/stations/raw/`, as .zip files or unpacked folders. BoM blocks automated downloads, so
   they are downloaded by hand; the command lists the stations still missing.

BoM's daily global solar exposure is **derived from satellite images** (about 5 km resolution) at
the station's coordinates, not measured by an instrument there, and it is a daily total (MJ/m²,
local day). Use it to check daily totals, not hourly irradiance. Ground-measured 1-minute data
is not public for the 2025 race (docs/bwsc-facts.md). BoM's terms (in each file's Note.txt):
acknowledge the source; do not reproduce, modify or supply the data without written permission.
The files stay in `data/` (git-ignored).

Run (reads data/route/route.parquet or a route GeoJSON, the race config and data/stations/raw/;
writes data/stations/stations.parquet and data/stations/solar.parquet):
    python -m solar_race_planner.ingest.stations
"""

import argparse
import io
import json
import math
import re
import zipfile
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

import geopandas as gpd
import httpx
import numpy as np
import pandas as pd
import yaml
from pyproj import Transformer
from shapely import STRtree, points
from shapely.geometry import LineString, shape

from solar_race_planner.ingest.line import GEOD, along, walk

STATION_LIST_URL = "https://www.bom.gov.au/climate/data/lists_by_element/alphaAUS_193.txt"
CDO_URL = "https://www.bom.gov.au/climate/data/"
USER_AGENT = "solar-race-planner"
SOURCE = "bom_satellite_daily"
ATTRIBUTION = "© Commonwealth of Australia, Bureau of Meteorology"
SAMPLE_M = 100.0  # route sampled this often to place stations on it; km are good to ~50 m

_STATION_ROW = re.compile(
    r"^\s*(?P<id>\d+)\s+(?P<name>.+?)\s+(?P<lat>-?\d+\.\d+)\s+(?P<lon>-?\d+\.\d+)\s+"
    r"(?P<first>[A-Z][a-z]{2} \d{4})\s+(?P<last>[A-Z][a-z]{2} \d{4})\s"
)


def parse_station_list(text: str) -> pd.DataFrame:
    """BoM's fixed-width station list: id, name, lat, lon and the months its record covers."""
    rows = [m.groupdict() for line in text.splitlines() if (m := _STATION_ROW.match(line))]
    stations = pd.DataFrame(rows, columns=["id", "name", "lat", "lon", "first", "last"])
    return pd.DataFrame(
        {
            "station_id": stations["id"].astype("int32"),
            "name": stations["name"].str.strip(),
            "lat": stations["lat"].astype(float),
            "lon": stations["lon"].astype(float),
            "first_month": pd.PeriodIndex(pd.to_datetime(stations["first"], format="%b %Y"), freq="M"),
            "last_month": pd.PeriodIndex(pd.to_datetime(stations["last"], format="%b %Y"), freq="M"),
        }
    )


def reference_window(reference: dict) -> tuple[date, date]:
    """First and last day kept: the reference race and `window_days` either side of it."""
    pad = timedelta(days=reference["window_days"])
    return reference["first_day"] - pad, reference["last_day"] + pad


def load_route_line(path: Path) -> LineString:
    """The route line from `route.parquet`, or from a GeoJSON with a `kind: route` feature."""
    if path.suffix == ".parquet":
        return gpd.read_parquet(path).geometry.iloc[0]
    features = json.loads(path.read_text())["features"]
    return shape(next(f for f in features if f["properties"].get("kind") == "route")["geometry"])


def place_on_route(
    line: LineString, lon: np.ndarray, lat: np.ndarray, max_off_route_km: float = math.inf
) -> tuple[np.ndarray, np.ndarray]:
    """Route km and geodesic km off the route for each point; NaN for points farther than
    `max_off_route_km`."""
    route_lon, route_lat, walked_m = walk(line)
    sample_m = np.append(np.arange(0, walked_m[-1], SAMPLE_M), walked_m[-1])
    sample_lon, sample_lat = along(route_lon, route_lat, walked_m, sample_m)

    # Metres on an azimuthal equidistant projection centred on the route: a few % off at most
    # over a 3,000 km route, enough to find the nearest sample; distances are then geodesic.
    centre = line.centroid
    to_metres = Transformer.from_crs(
        "EPSG:4326", f"+proj=aeqd +lat_0={centre.y} +lon_0={centre.x} +datum=WGS84", always_xy=True
    )

    def metres(x, y):
        return points(*to_metres.transform(np.asarray(x, dtype=float), np.asarray(y, dtype=float)))

    lon, lat = np.asarray(lon, dtype=float), np.asarray(lat, dtype=float)
    route_km = np.full(len(lon), math.nan)
    off_km = np.full(len(lon), math.nan)
    if len(lon) == 0:
        return route_km, off_km
    search_m = None if math.isinf(max_off_route_km) else max_off_route_km * 1000 * 1.2 + SAMPLE_M
    found, nearest = STRtree(metres(sample_lon, sample_lat)).query_nearest(
        metres(lon, lat), max_distance=search_m, all_matches=False
    )
    distance_m = GEOD.inv(lon[found], lat[found], sample_lon[nearest], sample_lat[nearest])[2]
    route_km[found] = sample_m[nearest] / 1000
    off_km[found] = distance_m / 1000
    too_far = off_km > max_off_route_km
    route_km[too_far] = off_km[too_far] = math.nan
    return route_km, off_km


def select_stations(
    stations: pd.DataFrame,
    line: LineString,
    window: tuple[date, date],
    spacing_km: float,
    max_off_route_km: float,
    ids: Sequence[int] | None = None,
) -> pd.DataFrame:
    """The stations to use, in route order, each within `max_off_route_km` of the route.

    With `ids` (the race config's pinned list), exactly those stations. Without, a suggestion: at
    most one station per `spacing_km` of route, the one nearest the road, whose record covers the
    window. Many stations sit beside the road, so the suggestion can change with small route
    edits; pin the stations once their files are downloaded.
    """
    if ids:
        candidates = stations[stations.station_id.isin(ids)].reset_index(drop=True)
        unknown = sorted(set(ids) - set(candidates.station_id))
        if unknown:
            raise ValueError(f"Stations not in BoM's solar list: {unknown}")
    else:
        first, last = (pd.Period(d, freq="M") for d in window)
        covers = (stations.first_month <= first) & (stations.last_month >= last)
        candidates = stations[covers].reset_index(drop=True)
    route_km, off_km = place_on_route(line, candidates.lon, candidates.lat, max_off_route_km)
    placed = candidates.assign(route_km=route_km, off_route_km=off_km)
    if ids:
        far = placed[placed.route_km.isna()]
        if len(far):
            raise ValueError(
                f"Stations farther than {max_off_route_km} km from the route: {far.station_id.tolist()}"
            )
        chosen = placed
    else:
        placed = placed.dropna(subset=["route_km"])
        placed = placed.assign(stretch=(placed.route_km // spacing_km).astype(int))
        chosen = placed.sort_values(["off_route_km", "station_id"]).groupby("stretch").head(1)
    return chosen.sort_values("route_km")[
        ["station_id", "name", "lat", "lon", "route_km", "off_route_km"]
    ].reset_index(drop=True)


def read_daily_exposure(path: Path) -> pd.DataFrame:
    """One BoM daily solar exposure file (IDCJAC0016, a .zip or its _Data.csv): one row per day
    with a value."""
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            name = next(n for n in archive.namelist() if n.endswith("_Data.csv"))
            raw = pd.read_csv(io.BytesIO(archive.read(name)))
    else:
        raw = pd.read_csv(path)
    station = next(c for c in raw.columns if "station number" in c.lower())
    value = next(c for c in raw.columns if "solar exposure" in c.lower())
    days = pd.to_datetime(raw[["Year", "Month", "Day"]].rename(columns=str.lower))
    daily = pd.DataFrame(
        {
            "station_id": raw[station].astype("int32"),
            "date": days.dt.date,
            "exposure_mj_m2": pd.to_numeric(raw[value], errors="coerce"),
        }
    )
    return daily.dropna(subset=["exposure_mj_m2"]).reset_index(drop=True)


def daily_for(stations: pd.DataFrame, raw_dir: Path, window: tuple[date, date]) -> pd.DataFrame:
    """The daily values of the chosen stations inside the window, from every BoM file in `raw_dir`:
    the downloaded .zip files, or the folders a browser unpacked them into."""
    files = sorted([*raw_dir.glob("IDCJAC0016_*.zip"), *raw_dir.rglob("IDCJAC0016_*_Data.csv")])
    columns = ["station_id", "date", "exposure_mj_m2"]
    frames = [read_daily_exposure(f) for f in files]
    daily = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=columns)
    keep = daily.station_id.isin(stations.station_id) & daily.date.between(*window)
    daily = daily[keep].drop_duplicates(["station_id", "date"]).sort_values(["station_id", "date"])
    return daily.assign(source=SOURCE).reset_index(drop=True)


def fetch_station_list(cache: Path, refresh: bool = False) -> str:
    """BoM's list of stations with solar exposure, from the cache unless missing or `refresh`."""
    if cache.exists() and not refresh:
        return cache.read_text()
    response = httpx.get(STATION_LIST_URL, headers={"User-Agent": USER_AGENT}, timeout=60)
    response.raise_for_status()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(response.text)
    return response.text


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Solar exposure at BoM stations along the route.")
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument(
        "--route",
        type=Path,
        default=Path("data/route/route.parquet"),
        help="route.parquet, or a GeoJSON such as frontend/public/sample/route.geojson",
    )
    parser.add_argument("--raw", type=Path, default=Path("data/stations/raw"), help="downloaded BoM files")
    parser.add_argument("--out", type=Path, default=Path("data/stations"))
    parser.add_argument("--refresh", action="store_true", help="download the station list again")
    args = parser.parse_args(argv)

    race = yaml.safe_load(args.config.read_text())
    window = reference_window(race["reference_race"])
    stations = parse_station_list(fetch_station_list(args.raw / "alphaAUS_193.txt", args.refresh))
    chosen = select_stations(stations, load_route_line(args.route), window, **race["stations"])
    daily = daily_for(chosen, args.raw, window)

    args.out.mkdir(parents=True, exist_ok=True)
    chosen.to_parquet(args.out / "stations.parquet", index=False)
    daily.to_parquet(args.out / "solar.parquet", index=False)

    days = daily.groupby("station_id").size()
    print(f"{len(chosen)} stations, window {window[0]} to {window[1]} ({ATTRIBUTION}):")
    for s in chosen.itertuples():
        have = f"{days.get(s.station_id, 0)} days" if s.station_id in days else "MISSING"
        print(f"  {s.station_id:06d} {s.name:<40} km {s.route_km:7.1f}  {s.off_route_km:4.1f} km off  {have}")
    missing = chosen[~chosen.station_id.isin(days.index)]
    if len(missing):
        print(
            f"\n{len(missing)} stations have no data yet. On {CDO_URL} choose 'Solar exposure', "
            f"'Daily', the station number above, then 'All years of data', and save the .zip to {args.raw}/."
        )
    print(f"Wrote {args.out / 'stations.parquet'} and {args.out / 'solar.parquet'} ({len(daily)} rows)")


if __name__ == "__main__":
    main()
