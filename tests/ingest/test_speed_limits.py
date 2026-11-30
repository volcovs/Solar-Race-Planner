"""Speed limits and towns on a small hand-made road"""

import math

import numpy as np
import pandas as pd
import pytest
from pyproj import Geod
from shapely.geometry import LineString

from solar_race_planner.ingest.segments import segment_route
from solar_race_planner.ingest.speed_limits import (
    add_speed_limits,
    apply_overrides,
    parse_maxspeed,
    place_outlines,
    places_query,
    region_at,
)

GEOD = Geod(ellps="WGS84")
REGIONS = [
    {"name": "North", "until_lat": -26.0, "open_road_kmh": 110, "urban_kmh": 50},
    {"name": "South", "open_road_kmh": 100, "urban_kmh": 50},
]
TOWN = {"max_kmh": 80, "radius_m": {"city": 8000, "town": 3000, "village": 1500}}
CONFIG = {"regions": REGIONS, "town": TOWN, "overrides": []}


def walk_south(start: tuple[float, float], legs_m: list[float]) -> list[tuple[float, float]]:
    """Points due south of `start`, each leg the given metres after the last."""
    pts = [start]
    for metres in legs_m:
        lon, lat, _ = GEOD.fwd(*pts[-1], 180, metres)
        pts.append((lon, lat))
    return pts


def way(points: list[tuple[float, float]], **tags: str) -> dict:
    return {
        "type": "way",
        "nodes": list(range(len(points))),
        "geometry": [{"lon": lon, "lat": lat} for lon, lat in points],
        "tags": {"highway": "trunk", **tags},
    }


# 3 km south: 1 km tagged 130, 0.95 km tagged 60 (a town), 1.05 km untagged.
PTS = walk_south((133.0, -20.0), [1000, 950, 1050])
LINE = LineString(PTS)
ROADS = {
    "elements": [
        way(PTS[0:2], maxspeed="130"),
        way(PTS[1:3], maxspeed="60"),
        way(PTS[2:4]),
    ]
}
TOWN_AT = GEOD.fwd(*PTS[1], 180, 475)[:2]  # the middle of the 60 km/h stretch
PLACES = [
    {"type": "node", "lon": TOWN_AT[0], "lat": TOWN_AT[1], "tags": {"place": "town", "name": "Testville"}}
]


def limits(roads=ROADS, places=PLACES, config=CONFIG, line=LINE) -> pd.DataFrame:
    return add_speed_limits(segment_route(line), line, roads, places, config)


def at(segments: pd.DataFrame, km: float) -> pd.Series:
    return segments[(segments.km_start <= km) & (km < segments.km_end)].iloc[0]


@pytest.mark.parametrize(
    ("value", "kmh"),
    [
        ("130", 130),
        ("60 mph", 60 * 1.609344),
        ("80;60", 60),
        ("AU:urban", 50),
        ("AU:rural", 110),
        ("none", None),
        ("signals", None),
        (None, None),
    ],
)
def test_maxspeed_values(value, kmh):
    expected = None if kmh is None else pytest.approx(kmh)
    assert parse_maxspeed(value, open_road_kmh=110, urban_kmh=50) == expected


def test_osm_limits_are_carried_onto_segments():
    segments = limits()

    assert at(segments, 0.5).speed_limit_kmh == 130
    assert at(segments, 0.5).speed_limit_source == "osm"
    assert at(segments, 1.5).speed_limit_kmh == 60


def test_a_segment_across_two_limits_keeps_the_lower():
    segments = limits(places=[])  # no town, so the untagged stretch is open road (110)

    across = at(segments, 1.95)  # 1.9–2.0 km: 60 until 1.95, untagged (110) after
    assert across.speed_limit_kmh == 60
    assert at(segments, 0.95).speed_limit_kmh == 130  # wholly before the change


def test_untagged_roads_outside_towns_get_the_regions_open_road_default():
    segments = limits(places=[])

    assert at(segments, 2.5).speed_limit_kmh == 110
    assert at(segments, 2.5).speed_limit_source == "default"


def test_untagged_roads_in_a_town_get_the_built_up_default():
    segments = limits()  # Testville's point (km 1.475, radius 3 km) covers the untagged stretch

    assert at(segments, 2.5).speed_limit_kmh == 50
    assert at(segments, 2.5).speed_limit_source == "default"
    assert at(segments, 2.5).in_town
    assert at(segments, 0.5).speed_limit_kmh == 130  # a tag always wins, in town or not


# The same road with the untagged last stretch drawn every 50 m, as real OSM roads are.
FINE_PTS = walk_south((133.0, -20.0), [1000, 950, *[50] * 31])  # to km 3.5
FINE_LINE = LineString(FINE_PTS)
FINE_ROADS = {
    "elements": [way(FINE_PTS[0:2], maxspeed="130"), way(FINE_PTS[1:3], maxspeed="60"), way(FINE_PTS[2:])]
}


def fine_limits(places) -> pd.DataFrame:
    return limits(roads=FINE_ROADS, places=places, line=FINE_LINE)


def test_untagged_roads_inside_a_town_outline_get_the_built_up_default():
    segments = fine_limits([outline_way(2.2, 2.8)])

    assert at(segments, 2.5).speed_limit_kmh == 50
    assert at(segments, 2.5).town_name == "Polytown"
    assert at(segments, 2.9).speed_limit_kmh == 110  # past the outline: open road


def test_an_untagged_road_beyond_a_towns_radius_is_open_road():
    village = {
        "type": "node",
        "lon": TOWN_AT[0],
        "lat": TOWN_AT[1],
        "tags": {"place": "village", "name": "V"},
    }

    segments = fine_limits([village])  # km 1.475, and a village counts within 1.5 km: to km ~2.97

    assert at(segments, 2.85).speed_limit_kmh == 50
    assert at(segments, 2.85).town_name == "V"
    assert at(segments, 2.95).speed_limit_kmh == 50  # 2.9–3.0 reaches into the village; lowest wins
    assert at(segments, 3.05).speed_limit_kmh == 110  # beyond the radius: open road
    assert at(segments, 3.4).speed_limit_kmh == 110
    assert not at(segments, 3.4).in_town


def test_untagged_residential_streets_get_the_urban_default():
    roads = {"elements": [way(PTS, highway="residential")]}

    assert (limits(roads=roads).speed_limit_kmh == 50).all()


def test_defaults_follow_the_region_by_latitude():
    assert region_at(-20.0, REGIONS)["name"] == "North"
    assert region_at(-30.0, REGIONS)["name"] == "South"

    south = walk_south((133.0, -30.0), [1000])
    roads = {"elements": [way(south)]}
    assert (limits(roads=roads, places=[], line=LineString(south)).speed_limit_kmh == 100).all()


def test_forward_and_backward_limits_follow_the_direction_of_travel():
    roads = {"elements": [way(PTS[::-1], **{"maxspeed:forward": "80", "maxspeed:backward": "100"})]}

    assert (limits(roads=roads, places=[]).speed_limit_kmh == 100).all()


def test_overrides_replace_the_limit_on_their_km():
    segments = apply_overrides(limits(), [{"km_from": 0.25, "km_to": 0.45, "kmh": 40}])

    assert at(segments, 0.3).speed_limit_kmh == 40
    assert at(segments, 0.3).speed_limit_source == "race_config"
    assert at(segments, 0.2).speed_limit_kmh == 40  # 0.2–0.3 overlaps the range
    assert at(segments, 0.45).speed_limit_kmh == 40
    assert at(segments, 0.15).speed_limit_kmh == 130
    assert at(segments, 0.5).speed_limit_kmh == 130


def test_towns_need_a_place_nearby_and_a_low_limit():
    segments = limits()

    assert at(segments, 1.5).in_town
    assert at(segments, 1.5).town_name == "Testville"
    assert not at(segments, 0.5).in_town  # within 3 km of the place, but 130 km/h
    assert pd.isna(at(segments, 0.5).town_name)


def test_no_places_means_no_towns():
    segments = limits(places=[])

    assert not segments.in_town.any()


def test_a_place_too_far_away_is_ignored():
    far = GEOD.fwd(*TOWN_AT, 90, 5000)[:2]  # 5 km east of the road; a town counts within 3 km
    places = [{"type": "node", "lon": far[0], "lat": far[1], "tags": {"place": "town", "name": "Faraway"}}]

    assert not limits(places=places).in_town.any()


def test_every_segment_has_a_limit():
    segments = limits()

    assert segments.speed_limit_kmh.notna().all()
    assert set(segments.speed_limit_source) <= {"osm", "default", "race_config"}
    assert not math.isnan(segments.speed_limit_kmh.min())
    np.testing.assert_array_equal(segments.segment_id, np.arange(len(segments)))


def lat_at(km: float) -> float:
    """Latitude on the test road (due south of its start) km from the start."""
    return GEOD.fwd(*PTS[0], 180, km * 1000)[1]


def ring(km_from: float, km_to: float, half_width_deg: float = 0.01) -> list[dict]:
    """A closed rectangle across the road from km_from to km_to, as Overpass geometry."""
    west, east = 133.0 - half_width_deg, 133.0 + half_width_deg
    north, south = lat_at(km_from), lat_at(km_to)
    corners = [(west, north), (east, north), (east, south), (west, south), (west, north)]
    return [{"lon": lon, "lat": lat} for lon, lat in corners]


def outline_way(km_from: float, km_to: float, name: str = "Polytown", place: str = "town") -> dict:
    return {"type": "way", "geometry": ring(km_from, km_to), "tags": {"place": place, "name": name}}


def test_the_places_query_asks_for_points_and_outlines():
    query = places_query(LINE)

    assert 'node["place"' in query and 'way["place"' in query and 'relation["place"' in query
    assert query.endswith("out geom;")


def test_segments_inside_a_town_outline_are_in_town():
    segments = limits(places=[outline_way(1.2, 1.6)])

    assert at(segments, 1.3).in_town
    assert at(segments, 1.5).town_name == "Polytown"
    assert not at(segments, 1.1).in_town  # 60 km/h but outside the outline; no point to fall back on
    assert not at(segments, 1.7).in_town


def test_a_fast_road_inside_an_outline_is_not_in_town():
    segments = limits(places=[outline_way(0.2, 0.6)])  # the 130 km/h stretch

    assert not segments.in_town.any()


def test_a_point_inside_an_outline_is_the_same_place_and_its_radius_is_not_used():
    places = [*PLACES, outline_way(1.2, 1.6)]  # the point (km 1.475) lies inside the outline
    segments = limits(places=places)

    assert at(segments, 1.3).town_name == "Polytown"
    assert not at(segments, 1.1).in_town  # within the point's 3 km, but the outline decides
    assert not at(segments, 1.8).in_town


def test_a_point_outside_every_outline_still_uses_its_radius():
    places = [*PLACES, outline_way(0.2, 0.6, name="Elsewhere")]
    segments = limits(places=places)

    assert at(segments, 1.1).in_town
    assert at(segments, 1.1).town_name == "Testville"


def test_an_open_way_is_not_an_outline():
    open_way = {"type": "way", "geometry": ring(1.2, 1.6)[:-1], "tags": {"place": "town", "name": "Open"}}

    assert place_outlines([open_way], TOWN["radius_m"]) == []


def test_places_of_other_kinds_are_ignored():
    hamlet = outline_way(1.2, 1.6, place="hamlet")

    assert place_outlines([hamlet], TOWN["radius_m"]) == []
    assert not limits(places=[hamlet]).in_town.any()


def test_a_relation_joins_split_outer_ways_and_cuts_out_inner_ones():
    outer = ring(1.2, 1.9)
    inner = ring(1.4, 1.6, half_width_deg=0.005)
    relation = {
        "type": "relation",
        "tags": {"place": "town", "name": "Ringtown"},
        "members": [
            {"type": "way", "role": "outer", "geometry": outer[:3]},  # the outer ring in two pieces
            {"type": "way", "role": "outer", "geometry": outer[2:]},
            {"type": "way", "role": "inner", "geometry": inner},
            {"type": "node", "role": "label", "lon": 133.0, "lat": lat_at(1.5)},
        ],
    }
    segments = limits(places=[relation])

    assert at(segments, 1.3).in_town
    assert at(segments, 1.3).town_name == "Ringtown"
    assert not at(segments, 1.5).in_town  # in the hole
    assert at(segments, 1.75).in_town
