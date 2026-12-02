"""Forecast points: where along the route the weather is sampled, and which segments each point serves.

The weather model's grid is ~10-25 km, so a forecast for every 100 m segment would only repeat itself.
Instead:

1. Anchors. The start, the finish and the control stops are always points. Wind hazards and towns from the
   race config (`forecast_points`) are added too, unless one lies within `min_gap_km` of a stronger anchor
   (priority: start, finish and control stops, then hazards, then towns).
2. Regular points. Between consecutive anchors, points are spaced evenly so that no gap is longer than
   `spacing_km`; a gap that short already needs none.
3. Coverage. Each segment is served by the point nearest its midpoint, so a point serves one run of
   consecutive segments, recorded as `first_segment_id`, `last_segment_id` and `n_segments`.

Positions are route km (geodesic, like `segments.parquet`) and every point sits on the route line. Feed the
weather client with `RoutePoint(row.point_id, row.lat, row.lon)`.

Run (reads data/route/route.parquet, segments.parquet, control_stops.parquet and the race config; writes
data/route/forecast_points.parquet):
    python -m solar_race_planner.ingest.forecast_points
"""

import argparse
import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Self

import geopandas as gpd
import numpy as np
import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from shapely.geometry import LineString

from solar_race_planner.ingest.control_stops import _snap
from solar_race_planner.ingest.line import along, walk

# Who wins when two places are closer than `min_gap_km`; priority 0 is never dropped.
PRIORITY = {"start": 0, "finish": 0, "control_stop": 0, "hazard": 1, "town": 2}


class _Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Town(_Config):
    name: str
    lat: float = Field(ge=-90, le=90)  # approximate is fine: only used to find the km along the route
    lon: float = Field(ge=-180, le=180)


class Hazard(_Config):
    name: str
    km: float = Field(ge=0)  # official km from the race notes, like a control stop without coordinates


class ForecastPointsConfig(_Config):
    """The `forecast_points` section of the race config; every key is optional."""

    spacing_km: float = Field(default=15.0, ge=10.0, le=20.0)  # longest gap between points
    min_gap_km: float = Field(default=5.0, gt=0.0)  # hazards/towns nearer than this to a stronger one: skip
    max_offroute_m: float = Field(default=3000.0, gt=0.0)  # a town further from the route than this: an error
    towns: list[Town] = []
    hazards: list[Hazard] = []

    @model_validator(mode="after")
    def _gap_is_smaller_than_spacing(self) -> Self:
        if self.min_gap_km >= self.spacing_km:
            raise ValueError("min_gap_km must be smaller than spacing_km")
        return self


@dataclass(frozen=True)
class Place:
    kind: str  # a key of PRIORITY
    name: str | None
    km: float  # on our route
    official_km: float | None = None  # from the race notes, where there is one


def candidate_places(
    lon: np.ndarray,
    lat: np.ndarray,
    walked_m: np.ndarray,
    race: dict,
    stops: pd.DataFrame,
    config: ForecastPointsConfig,
) -> list[Place]:
    """Start, finish, control stops, hazards and towns, with their km on our route.

    Control stops come placed from `control_stops.parquet`. A hazard has only an official km, so it is
    mapped to route km through the stops around it (and the start and finish), as an interpolated stop is.
    A town is snapped to the nearest point on the route.
    """
    start, finish = race["route"]["start"], race["route"]["finish"]
    length_km = float(walked_m[-1] / 1000)
    official = [float(start["km"]), *stops.official_km, float(finish["km"])]
    on_route = [0.0, *stops.route_km, length_km]

    places = [
        Place("start", start["name"], 0.0, float(start["km"])),
        Place("finish", finish["name"], length_km, float(finish["km"])),
        *(Place("control_stop", s.name, float(s.route_km), float(s.official_km)) for s in stops.itertuples()),
    ]

    for hazard in config.hazards:
        if not official[0] <= hazard.km <= official[-1]:
            raise ValueError(
                f"Hazard '{hazard.name}' is at km {hazard.km:g}, outside the race (0 to {official[-1]:g} km)."
            )
        route_km = float(np.interp(hazard.km, official, on_route))
        places.append(Place("hazard", hazard.name, route_km, hazard.km))

    for town in config.towns:
        # A town is on the highway, so the route passes it once; the km hint only breaks ties between passes.
        km, off_route_m = _snap(lon, lat, walked_m, {"lat": town.lat, "lon": town.lon, "km": 0.0})
        if off_route_m > config.max_offroute_m:
            raise ValueError(
                f"Town '{town.name}' is {off_route_m / 1000:.1f} km from the route "
                f"(limit {config.max_offroute_m / 1000:g} km); check its coordinates."
            )
        places.append(Place("town", town.name, km))
    return places


def merge_places(places: Sequence[Place], min_gap_km: float) -> tuple[list[Place], list[Place]]:
    """(kept, skipped): kept in km order.

    Start, finish and control stops are always kept. A hazard or town is skipped when it is closer than
    `min_gap_km` to a place already kept; hazards are considered before towns, each in km order.
    """
    kept = [p for p in places if PRIORITY[p.kind] == 0]
    skipped = []
    optional = sorted((p for p in places if PRIORITY[p.kind] > 0), key=lambda p: (PRIORITY[p.kind], p.km))
    for place in optional:
        if all(abs(place.km - k.km) >= min_gap_km for k in kept):
            kept.append(place)
        else:
            skipped.append(place)
    return sorted(kept, key=lambda p: p.km), skipped


def fill_gaps(anchor_km: np.ndarray, spacing_km: float) -> np.ndarray:
    """Evenly spaced km inside each gap between consecutive anchors, so no gap exceeds `spacing_km`."""
    inner = []
    for a, b in pairwise(anchor_km):
        # The tolerance keeps a gap of exactly 2 x spacing at one inner point, not two.
        parts = math.ceil((b - a) / spacing_km - 1e-9)
        if parts > 1:
            inner.append(a + (b - a) * np.arange(1, parts) / parts)
    return np.concatenate(inner) if inner else np.empty(0)


def build_points(
    places: Sequence[Place], spacing_km: float, lon: np.ndarray, lat: np.ndarray, walked_m: np.ndarray
) -> pd.DataFrame:
    """One row per point in route order: the places plus the regular points between them."""
    anchor_km = np.array([p.km for p in places])
    regular_km = fill_gaps(anchor_km, spacing_km)
    filler = len(regular_km)

    km = np.concatenate([anchor_km, regular_km])
    kind = np.array([p.kind for p in places] + ["regular"] * filler)
    name = np.array([p.name for p in places] + [None] * filler, dtype=object)
    official_km = np.array(
        [math.nan if p.official_km is None else p.official_km for p in places] + [math.nan] * filler
    )

    order = np.argsort(km, kind="stable")
    km = km[order]
    point_lon, point_lat = along(lon, lat, walked_m, km * 1000)
    points = pd.DataFrame(
        {
            "point_id": [f"km_{k:06.1f}" for k in km],
            "km": km,
            "kind": kind[order],
            "name": name[order],
            "official_km": official_km[order],
            "lat": point_lat,
            "lon": point_lon,
        }
    )
    if points.point_id.duplicated().any():
        raise ValueError("Two points are less than 0.1 km apart and would get the same point_id.")
    return points


def cover_segments(points: pd.DataFrame, segments: pd.DataFrame) -> pd.DataFrame:
    """`points` with the run of segments each serves: every segment goes to the point nearest its midpoint.

    `points` must be in km order. The runs are consecutive and together cover every segment once.
    """
    mid_km = ((segments.km_start + segments.km_end) / 2).to_numpy()
    km = points.km.to_numpy()
    owner = np.searchsorted((km[:-1] + km[1:]) / 2, mid_km, side="right")  # a tie goes to the later point

    served = segments.segment_id.groupby(owner).agg(["min", "max", "count"]).reindex(range(len(points)))
    if served["count"].isna().any():
        empty = ", ".join(points.point_id[served["count"].isna().to_numpy()])
        raise ValueError(f"No segment is nearest to point(s) {empty}: they are closer than one segment.")
    return points.assign(
        first_segment_id=served["min"].to_numpy().astype(np.int32),
        last_segment_id=served["max"].to_numpy().astype(np.int32),
        n_segments=served["count"].to_numpy().astype(np.int32),
    )


def build_forecast_points(
    line: LineString,
    race: dict,
    stops: pd.DataFrame,
    segments: pd.DataFrame,
    config: ForecastPointsConfig,
) -> tuple[pd.DataFrame, list[Place]]:
    """The forecast points with their segment runs, and the hazards and towns that were skipped."""
    lon, lat, walked_m = walk(line)
    places, skipped = merge_places(
        candidate_places(lon, lat, walked_m, race, stops, config), config.min_gap_km
    )
    points = build_points(places, config.spacing_km, lon, lat, walked_m)
    return cover_segments(points, segments), skipped


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Choose the points where the weather is forecast.")
    parser.add_argument("--config", type=Path, default=Path("configs/race.bwsc.yaml"))
    parser.add_argument("--route", type=Path, default=Path("data/route/route.parquet"))
    parser.add_argument("--segments", type=Path, default=Path("data/route/segments.parquet"))
    parser.add_argument("--stops", type=Path, default=Path("data/route/control_stops.parquet"))
    parser.add_argument("--out", type=Path, default=Path("data/route/forecast_points.parquet"))
    args = parser.parse_args(argv)

    race = yaml.safe_load(args.config.read_text())
    config = ForecastPointsConfig.model_validate(race.get("forecast_points") or {})
    line = gpd.read_parquet(args.route).geometry.iloc[0]
    points, skipped = build_forecast_points(
        line, race, pd.read_parquet(args.stops), pd.read_parquet(args.segments), config
    )

    for place in skipped:
        print(
            f"  skipped {place.kind} '{place.name}' (km {place.km:.1f}): "
            f"within {config.min_gap_km:g} km of a stronger point"
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    gpd.GeoDataFrame(points, geometry=gpd.points_from_xy(points.lon, points.lat), crs="EPSG:4326").to_parquet(
        args.out, index=False
    )

    gaps = np.diff(points.km)
    by_kind = ", ".join(f"{n} {kind}" for kind, n in points.kind.value_counts().items())
    print(f"Wrote {args.out}: {len(points)} points ({by_kind}); gaps {gaps.min():.1f}-{gaps.max():.1f} km")


if __name__ == "__main__":
    main()
