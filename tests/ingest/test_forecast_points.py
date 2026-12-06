"""Forecast points on a straight made-up route: 300 steps south along a meridian, about 332 km."""

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import yaml
from pydantic import ValidationError
from pyproj import Geod
from shapely.geometry import LineString

from solar_race_planner.ingest.forecast_points import (
    ForecastPointsConfig,
    Place,
    build_forecast_points,
    cover_segments,
    fill_gaps,
    main,
    merge_places,
)
from solar_race_planner.ingest.line import walk
from solar_race_planner.ingest.segments import segment_route

GEOD = Geod(ellps="WGS84")

LINE = LineString([(134.0, -20.0 - 0.01 * i) for i in range(301)])
_, _, WALKED_M = walk(LINE)
LENGTH_KM = WALKED_M[-1] / 1000
RACE = {
    "route": {
        "start": {"name": "Start", "km": 0},
        "finish": {"name": "Finish", "km": round(LENGTH_KM) + 1.0},  # official km differ from ours
    }
}
STOPS = pd.DataFrame(
    {"name": ["Stop A", "Stop B"], "official_km": [100.0, 200.0], "route_km": [101.0, 202.0]}
)
SEGMENTS = segment_route(LINE)


def build(**config):
    return build_forecast_points(LINE, RACE, STOPS, SEGMENTS, ForecastPointsConfig.model_validate(config))


def unit_segments(count: int) -> pd.DataFrame:
    ids = np.arange(count, dtype=np.int32)
    return pd.DataFrame({"segment_id": ids, "km_start": ids * 0.1, "km_end": (ids + 1) * 0.1})


def test_no_gap_is_longer_than_the_spacing_and_the_ends_are_points():
    points, skipped = build()
    gaps = np.diff(points.km)

    assert skipped == []
    assert points.kind.iloc[0] == "start" and points.km.iloc[0] == 0
    assert points.kind.iloc[-1] == "finish" and points.km.iloc[-1] == pytest.approx(LENGTH_KM)
    assert gaps.max() <= 15.0 + 1e-9
    assert gaps.min() > 7.5  # a gap longer than the spacing is split evenly, so its parts are over half of it


def test_point_id_is_the_km_to_a_tenth_and_sorts_in_route_order():
    points, _ = build()
    stop = points[points.kind == "control_stop"].iloc[0]

    assert points.point_id.iloc[0] == "km_0000.0"
    assert stop.point_id == "km_0101.0"
    assert points.point_id.str.fullmatch(r"km_\d{4}\.\d").all()
    assert points.point_id.is_unique and points.point_id.is_monotonic_increasing


def test_control_stops_hazards_and_towns_are_points_at_their_route_km():
    points, skipped = build(
        towns=[{"name": "Town", "lat": -20.5, "lon": 134.0}],
        hazards=[{"name": "Gusts", "km": 150}],
    )
    by_name = points.dropna(subset=["name"]).set_index("name")

    assert skipped == []
    assert by_name.loc["Stop A", ["kind", "km", "official_km"]].tolist() == ["control_stop", 101.0, 100.0]
    assert by_name.loc["Gusts", "kind"] == "hazard"
    # Official km 150 lies halfway between the stops at official 100 -> route 101 and 200 -> 202.
    assert by_name.loc["Gusts", "km"] == pytest.approx(151.5)
    assert by_name.loc["Gusts", "official_km"] == 150
    assert by_name.loc["Town", "kind"] == "town"
    assert by_name.loc["Town", "km"] == pytest.approx(WALKED_M[50] / 1000, abs=0.01)  # vertex 50 is at -20.5
    assert np.isnan(by_name.loc["Town", "official_km"])


def test_points_lie_on_the_route_at_their_km():
    points, _ = build()
    start_lon, start_lat = np.full(len(points), 134.0), np.full(len(points), -20.0)
    walked_m = GEOD.inv(start_lon, start_lat, points.lon.to_numpy(), points.lat.to_numpy())[2]

    assert points.lon.to_numpy() == pytest.approx(134.0)
    assert walked_m / 1000 == pytest.approx(points.km.to_numpy(), abs=0.01)


def test_hazards_and_towns_near_a_stronger_point_are_skipped():
    places = [
        Place("start", "S", 0.0),
        Place("finish", "F", 100.0),
        Place("control_stop", "C", 50.0),
        Place("hazard", "H", 20.0),
        Place("hazard", "H near stop", 51.0),
        Place("town", "T", 80.0),
        Place("town", "T near hazard", 22.0),
        Place("town", "T near stop", 52.5),
    ]
    kept, skipped = merge_places(places, min_gap_km=5.0)

    assert [p.name for p in kept] == ["S", "H", "C", "T", "F"]
    assert [p.name for p in skipped] == ["H near stop", "T near hazard", "T near stop"]


def test_start_finish_and_control_stops_are_never_skipped():
    places = [
        Place("start", "S", 0.0),
        Place("control_stop", "A", 1.0),
        Place("control_stop", "B", 2.0),
        Place("finish", "F", 30.0),
    ]
    kept, skipped = merge_places(places, min_gap_km=5.0)

    assert [p.name for p in kept] == ["S", "A", "B", "F"]
    assert skipped == []


@pytest.mark.parametrize(
    ("gap_km", "inner"), [(10.0, 0), (15.0, 0), (15.1, 1), (30.0, 1), (30.1, 2), (100.0, 6)]
)
def test_fill_gaps_adds_just_enough_evenly_spaced_points(gap_km: float, inner: int):
    filled = fill_gaps(np.array([0.0, gap_km]), 15.0)
    parts = np.diff(np.concatenate([[0.0], filled, [gap_km]]))

    assert len(filled) == inner
    assert parts.max() <= 15.0 + 1e-9
    assert parts.max() - parts.min() < 1e-9  # even


def test_every_segment_belongs_to_exactly_one_point_in_one_run():
    points, _ = build()
    first, last, count = (points[c].to_numpy() for c in ("first_segment_id", "last_segment_id", "n_segments"))

    assert first[0] == 0 and last[-1] == SEGMENTS.segment_id.iloc[-1]
    assert (first[1:] == last[:-1] + 1).all()
    assert (count == last - first + 1).all()
    assert count.sum() == len(SEGMENTS)
    assert points.first_segment_id.dtype == "int32"


def test_a_segment_goes_to_the_point_nearest_its_midpoint():
    points = pd.DataFrame({"point_id": ["a", "b", "c"], "km": [0.0, 10.0, 100.0]})
    covered = cover_segments(points, unit_segments(1000))  # boundaries at km 5 and km 55

    assert covered.first_segment_id.tolist() == [0, 50, 550]
    assert covered.last_segment_id.tolist() == [49, 549, 999]
    assert covered.n_segments.tolist() == [50, 500, 450]


def test_points_too_close_to_each_have_a_segment_are_an_error():
    points = pd.DataFrame({"point_id": ["a", "b", "c"], "km": [0.0, 0.02, 100.0]})

    with pytest.raises(ValueError, match="No segment"):
        cover_segments(points, unit_segments(1000))


def test_a_town_far_from_the_route_is_an_error():
    with pytest.raises(ValueError, match="Far town"):
        build(towns=[{"name": "Far town", "lat": -21.0, "lon": 135.0}])


def test_a_hazard_outside_the_race_is_an_error():
    with pytest.raises(ValueError, match="Gusts"):
        build(hazards=[{"name": "Gusts", "km": 5000}])


@pytest.mark.parametrize(
    "bad",
    [
        {"spacing_km": 9.9},
        {"spacing_km": 20.1},
        {"min_gap_km": 15.0},  # not smaller than the default spacing
        {"spacing": 15},  # unknown key
    ],
)
def test_config_rejects_bad_values(bad: dict):
    with pytest.raises(ValidationError):
        ForecastPointsConfig.model_validate(bad)


def test_config_defaults_to_a_point_every_15_km():
    assert ForecastPointsConfig().spacing_km == 15.0


def test_main_writes_geoparquet_with_the_documented_columns(tmp_path):
    race = {**RACE, "forecast_points": {"spacing_km": 20, "hazards": [{"name": "Gusts", "km": 150}]}}
    out = tmp_path / "out" / "forecast_points.parquet"
    (tmp_path / "race.yaml").write_text(yaml.safe_dump(race))
    route = gpd.GeoDataFrame({"name": ["test"]}, geometry=[LINE], crs="EPSG:4326")
    route.to_parquet(tmp_path / "route.parquet")
    SEGMENTS.to_parquet(tmp_path / "segments.parquet", index=False)
    STOPS.to_parquet(tmp_path / "stops.parquet", index=False)

    main(
        [
            "--config", str(tmp_path / "race.yaml"),
            "--route", str(tmp_path / "route.parquet"),
            "--segments", str(tmp_path / "segments.parquet"),
            "--stops", str(tmp_path / "stops.parquet"),
            "--out", str(out),
        ]
    )  # fmt: skip
    points = gpd.read_parquet(out)

    assert list(points.columns) == [
        "point_id", "km", "kind", "name", "official_km", "lat", "lon",
        "first_segment_id", "last_segment_id", "n_segments", "geometry",
    ]  # fmt: skip
    assert points.crs.to_epsg() == 4326
    assert (points.geom_type == "Point").all()
    assert points.geometry.x.to_numpy() == pytest.approx(points.lon.to_numpy())
    assert points.geometry.y.to_numpy() == pytest.approx(points.lat.to_numpy())
    assert points.first_segment_id.dtype == "int32"
    assert points.n_segments.sum() == len(SEGMENTS)
    assert points.loc[points.kind == "regular", "name"].isna().all()
    assert points.loc[points.kind == "hazard", "official_km"].tolist() == [150.0]
