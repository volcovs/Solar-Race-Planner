"""Speed limit and town flag per segment (DAT-06), the optimiser's upper bound on speed.

1. Every step of the route line is a step of an OpenStreetMap way, so its `maxspeed` tag is
   looked up by the step's two end points (in the direction of travel, so `maxspeed:forward` and
   `:backward` apply). Steps without a usable tag get the region's default from the race config:
   its built-up default inside a town (an OSM place, as in 4) or on a residential street, its
   open-road default elsewhere. That is the legal rule, and it catches the short untagged streets
   from the highway to a control stop.
2. A segment keeps the lowest limit of the steps it covers: the plan must never exceed a limit,
   even for a few metres.
3. Overrides from the race config (limits the race rules set) replace the result on their km.
4. A place is an OSM city, town or village: inside its outline or, for a place drawn only as a
   point, within a radius of that point. A segment is in a town when it is in a place and its limit
   is low.

The car's own top speed is applied in the model, not here.
"""

import math
import re

import numpy as np
import pandas as pd
from pyproj import Transformer
from shapely import STRtree, contains_xy, make_valid, points, prepare
from shapely.geometry import LineString, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import polygonize, unary_union

from solar_race_planner.ingest.line import walk

KMH_PER_MPH = 1.609344
COORD_DECIMALS = 7  # ~1 cm: route vertices are OSM node coordinates, so they match exactly
TOUCH_M = 0.001  # a segment that only touches a step at its end does not take that step's limit
# Streets that are always in a built-up area: without a tag they take the built-up default
URBAN_HIGHWAYS = {"residential", "living_street"}

Step = tuple[tuple[float, float], tuple[float, float]]


def parse_maxspeed(value: str | None, open_road_kmh: float, urban_kmh: float) -> float | None:
    """km/h from an OSM `maxspeed` value, or None when it gives no number.

    Handles plain numbers, `mph`, several values (`60;80`, the lowest wins) and the implicit
    `AU:urban` / `AU:rural`. `none`, `signals`, `walk` and the like give None.
    """
    if not value:
        return None
    limits = []
    for part in value.split(";"):
        part = part.strip().lower()
        if part.endswith(":urban"):
            limits.append(urban_kmh)
        elif part.endswith(":rural"):
            limits.append(open_road_kmh)
        elif match := re.fullmatch(r"(\d+(?:\.\d+)?)\s*(mph|km/h|kmh)?", part):
            number = float(match.group(1))
            limits.append(number * KMH_PER_MPH if match.group(2) == "mph" else number)
    return min(limits) if limits else None


def step_tags(response: dict) -> dict[Step, tuple[str | None, str | None]]:
    """(maxspeed, highway) for each step of each way, keyed by its (lon, lat) ends in travel order."""
    tags_by_step: dict[Step, tuple[str | None, str | None]] = {}
    for way in response.get("elements", []):
        if way.get("type") != "way":
            continue
        tags = way.get("tags", {})
        forward = tags.get("maxspeed:forward") or tags.get("maxspeed")
        backward = tags.get("maxspeed:backward") or tags.get("maxspeed")
        coords = [_key(p["lon"], p["lat"]) for p in way["geometry"]]
        for a, b in zip(coords[:-1], coords[1:], strict=True):
            tags_by_step.setdefault((a, b), (forward, tags.get("highway")))
            tags_by_step.setdefault((b, a), (backward, tags.get("highway")))
    return tags_by_step


def region_at(lat: float, regions: list[dict]) -> dict:
    """The region a latitude is in; `regions` run north to south, each ending at `until_lat`."""
    for region in regions:
        if "until_lat" not in region or lat >= region["until_lat"]:
            return region
    return regions[-1]


def step_limits(
    line: LineString, response: dict, regions: list[dict], built_up: np.ndarray | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """km/h and source (`osm` or `default`) of each step of the line; NaN for zero-length steps.

    `built_up` marks the steps inside a town; untagged, they take the built-up default.
    """
    tags_by_step = step_tags(response)
    coords = [_key(x, y) for x, y in np.asarray(line.coords)[:, :2]]
    if built_up is None:
        built_up = np.zeros(len(coords) - 1, dtype=bool)
    kmh = np.full(len(coords) - 1, math.nan)
    source = np.full(len(coords) - 1, "default", dtype=object)
    for i, (a, b) in enumerate(zip(coords[:-1], coords[1:], strict=True)):
        if a == b:
            continue
        region = region_at((a[1] + b[1]) / 2, regions)
        maxspeed, highway = tags_by_step.get((a, b), (None, None))
        parsed = parse_maxspeed(maxspeed, region["open_road_kmh"], region["urban_kmh"])
        if parsed is not None:
            kmh[i], source[i] = parsed, "osm"
        else:
            urban = built_up[i] or highway in URBAN_HIGHWAYS
            kmh[i] = region["urban_kmh"] if urban else region["open_road_kmh"]
    return kmh, source


def segment_limits(
    segments: pd.DataFrame, line: LineString, kmh: np.ndarray, source: np.ndarray
) -> pd.DataFrame:
    """The segments with `speed_limit_kmh` (lowest of the steps they cover) and its source."""
    _, _, walked_m = walk(line)
    last = len(kmh) - 1
    start_m = segments.km_start.to_numpy() * 1000 + TOUCH_M
    end_m = segments.km_end.to_numpy() * 1000 - TOUCH_M
    first_step = np.clip(np.searchsorted(walked_m, start_m, "right") - 1, 0, last)
    last_step = np.clip(np.searchsorted(walked_m, end_m, "right") - 1, 0, last)

    ranked = np.where(np.isnan(kmh), np.inf, kmh)
    lowest = np.array([f + np.argmin(ranked[f : t + 1]) for f, t in zip(first_step, last_step, strict=True)])
    return segments.assign(speed_limit_kmh=kmh[lowest], speed_limit_source=source[lowest].astype(str))


def apply_overrides(segments: pd.DataFrame, overrides: list[dict]) -> pd.DataFrame:
    """Race-config limits replace the others on every segment that overlaps their km range."""
    out = segments.copy()
    for o in overrides:
        hit = (out.km_end > o["km_from"]) & (out.km_start < o["km_to"])
        out.loc[hit, "speed_limit_kmh"] = float(o["kmh"])
        out.loc[hit, "speed_limit_source"] = "race_config"
    return out


def place_outlines(elements: list[dict], kinds) -> list[tuple[str | None, BaseGeometry]]:
    """(name, outline) of each place drawn as an area: a closed way or a multipolygon relation.

    `elements` come from an Overpass `out geom` response; only places whose `place` tag is in
    `kinds` count. Outlines are in (lon, lat).
    """
    outlines = []
    for element in elements:
        tags = element.get("tags", {})
        if tags.get("place") not in kinds:
            continue
        if element.get("type") == "way":
            area = _closed_way(element.get("geometry") or [])
        elif element.get("type") == "relation":
            area = _multipolygon(element.get("members", []))
        else:
            continue
        if area is not None and not area.is_empty and area.area > 0:
            outlines.append((tags.get("name"), area))
    return outlines


def place_points(elements: list[dict], kinds) -> list[dict]:
    """The places drawn only as a point (Overpass nodes), with `lat`, `lon` and `tags`."""
    return [e for e in elements if e.get("type") == "node" and e.get("tags", {}).get("place") in kinds]


def place_names(lon, lat, places: list[dict], kinds) -> np.ndarray:
    """The OSM place each point is in, or None: the outline it lies inside, else the nearest place
    drawn only as a point within its type's radius (`kinds`, metres by place type).

    A point place inside an outline is that same place (or part of it) and is skipped.
    """
    lon, lat = np.asarray(lon, dtype=float), np.asarray(lat, dtype=float)
    names = np.full(len(lon), None, dtype=object)
    outlines = place_outlines(places, kinds)
    covered = np.zeros(len(lon), dtype=bool)
    for name, area in outlines:
        prepare(area)
        inside = contains_xy(area, lon, lat) & ~covered  # where outlines overlap, the first one wins
        covered |= inside
        names[inside] = name

    def in_an_outline(p: dict) -> bool:
        return any(contains_xy(area, p["lon"], p["lat"]) for _, area in outlines)

    nodes = [p for p in place_points(places, kinds) if not in_an_outline(p)]
    if not nodes or not len(lon):
        return names

    # Metres on an azimuthal equidistant projection centred on the points: a few % off at most
    # over a 3,000 km route, enough for radii of a few km.
    to_metres = Transformer.from_crs(
        "EPSG:4326", f"+proj=aeqd +lat_0={lat.mean()} +lon_0={lon.mean()} +datum=WGS84", always_xy=True
    )

    def metres(x, y):
        return points(*to_metres.transform(np.asarray(x, dtype=float), np.asarray(y, dtype=float)))

    xy = metres(lon, lat)
    tree = STRtree(xy)
    best_m = np.full(len(lon), np.inf)
    for place, point in zip(nodes, metres([p["lon"] for p in nodes], [p["lat"] for p in nodes]), strict=True):
        near = tree.query(point, predicate="dwithin", distance=kinds[place["tags"]["place"]])
        near = near[~covered[near]]
        distance = np.array([point.distance(xy[i]) for i in near])
        closer = distance < best_m[near]
        best_m[near[closer]] = distance[closer]
        names[near[closer]] = place["tags"].get("name")
    return names


def flag_towns(segments: pd.DataFrame, places: list[dict], town: dict) -> pd.DataFrame:
    """`in_town` and `town_name`: segments in an OSM place (`place_names`) at or below the town
    speed (`town.max_kmh`)."""
    names = place_names(segments.lon, segments.lat, places, town["radius_m"])
    slow = (segments.speed_limit_kmh <= town["max_kmh"]).to_numpy()
    in_town = pd.notna(names) & slow
    town_name = pd.Series(np.where(in_town, names, None), index=segments.index, dtype="string")
    return segments.assign(in_town=in_town, town_name=town_name)


def places_query(line: LineString, pad_deg: float = 0.1) -> str:
    """Overpass QL for the cities, towns and villages around the route: points and outlines."""
    west, south, east, north = line.bounds
    bbox = f"{south - pad_deg},{west - pad_deg},{north + pad_deg},{east + pad_deg}"
    place = '["place"~"^(city|town|village)$"]'
    return (
        "[out:json][timeout:180];\n(\n"
        f"  node{place}({bbox});\n  way{place}({bbox});\n  relation{place}({bbox});\n"
        ");\nout geom;"
    )


def add_speed_limits(
    segments: pd.DataFrame, line: LineString, roads: dict, places: list[dict], config: dict
) -> pd.DataFrame:
    """Segments with `speed_limit_kmh`, `speed_limit_source`, `in_town` and `town_name`.

    `roads` is the Overpass response the route was built from; `config` the race config's
    `speed_limits` block.
    """
    coords = np.asarray(line.coords)[:, :2]
    mid_lon, mid_lat = (coords[:-1] + coords[1:]).T / 2
    built_up = pd.notna(place_names(mid_lon, mid_lat, places, config["town"]["radius_m"]))
    kmh, source = step_limits(line, roads, config["regions"], built_up)
    limited = apply_overrides(segment_limits(segments, line, kmh, source), config.get("overrides") or [])
    return flag_towns(limited, places, config["town"])


def _closed_way(geometry: list[dict]) -> BaseGeometry | None:
    """The area a closed way encloses, or None for an open way."""
    coords = [(p["lon"], p["lat"]) for p in geometry if p]
    if len(coords) < 4 or coords[0] != coords[-1]:
        return None
    return make_valid(Polygon(coords))


def _multipolygon(members: list[dict]) -> BaseGeometry | None:
    """A multipolygon relation's area: its outer rings minus its inner ones.

    A ring may be split over several ways that meet end to end; `polygonize` joins them.
    """
    rings: dict[str, list[LineString]] = {"outer": [], "inner": []}
    for member in members:
        if member.get("type") != "way":
            continue
        coords = [(p["lon"], p["lat"]) for p in member.get("geometry") or [] if p]
        if len(coords) >= 2:
            rings["inner" if member.get("role") == "inner" else "outer"].append(LineString(coords))
    outer = list(polygonize(rings["outer"]))
    if not outer:
        return None
    inner = list(polygonize(rings["inner"]))
    return make_valid(unary_union(outer).difference(unary_union(inner)) if inner else unary_union(outer))


def _key(lon: float, lat: float) -> tuple[float, float]:
    return (round(float(lon), COORD_DECIMALS), round(float(lat), COORD_DECIMALS))
