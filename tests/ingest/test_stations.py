"""BoM solar stations along a small hand-made route"""

import json
import zipfile
from datetime import date

import numpy as np
import pandas as pd
import pytest
from pyproj import Geod
from shapely.geometry import LineString

from solar_race_planner.ingest.stations import (
    SOURCE,
    daily_for,
    load_route_line,
    parse_station_list,
    place_on_route,
    read_daily_exposure,
    reference_window,
    select_stations,
)

GEOD = Geod(ellps="WGS84")

STATION_LIST = """\
Bureau of Meteorology product IDCJMC0014.                                       Produced: 30 Nov 2026
Australian stations measuring global satellite radiation
Site    Name                                     Lat       Lon      Start    End       Years   %  AWS
-----------------------------------------------------------------------------------------------------
  23034 ADELAIDE AIRPORT M.O.                    -34.9524  138.5196 Jan 1990 Nov 2026   36.8   96   Y
  23037 ADELAIDE (PARAFIELD PLANT INTRODUCTION C -34.7833  138.6242 Jan 1990 Nov 2026   36.8   96   N
   9879 7 KM OFF SCARBOROUGH                     -31.9000  115.6833 Jan 2007 Mar 2021   14.2  100

Copyright Commonwealth of Australia 2026, Bureau of Meteorology
"""


def offset(start: tuple[float, float], azimuth: float, metres: float) -> tuple[float, float]:
    lon, lat, _ = GEOD.fwd(*start, azimuth, metres)
    return lon, lat


# 400 km due south from (133.0, -20.0).
START = (133.0, -20.0)
LINE = LineString([START, offset(START, 180, 400_000)])
WINDOW = (date(2025, 7, 27), date(2025, 9, 26))


def station(station_id: int, km: float, east_km: float, first="Jan 1990", last="Nov 2026") -> dict:
    lon, lat = offset(offset(START, 180, km * 1000), 90, east_km * 1000)
    return {
        "station_id": station_id,
        "name": f"S{station_id}",
        "lat": lat,
        "lon": lon,
        "first_month": pd.Period(first, freq="M"),
        "last_month": pd.Period(last, freq="M"),
    }


def test_the_station_list_is_parsed():
    stations = parse_station_list(STATION_LIST)

    assert stations.station_id.tolist() == [23034, 23037, 9879]
    assert stations.name.tolist()[1] == "ADELAIDE (PARAFIELD PLANT INTRODUCTION C"
    assert stations.lat.iloc[0] == pytest.approx(-34.9524)
    assert stations.lon.iloc[2] == pytest.approx(115.6833)
    assert stations.first_month.iloc[2] == pd.Period("2007-01", freq="M")
    assert stations.last_month.iloc[2] == pd.Period("2021-03", freq="M")


def test_the_window_is_the_race_plus_its_padding():
    reference = {"first_day": date(2025, 8, 24), "last_day": date(2025, 8, 29), "window_days": 28}

    assert reference_window(reference) == WINDOW


def test_a_station_is_placed_at_its_route_km_and_distance():
    lon, lat = offset(offset(START, 180, 123_400), 90, 2_000)

    route_km, off_km = place_on_route(LINE, np.array([lon]), np.array([lat]))

    assert route_km[0] == pytest.approx(123.4, abs=0.06)
    assert off_km[0] == pytest.approx(2.0, abs=0.01)


def test_stations_too_far_from_the_route_are_not_placed():
    lon, lat = offset(offset(START, 180, 100_000), 90, 30_000)

    route_km, off_km = place_on_route(LINE, np.array([lon]), np.array([lat]), max_off_route_km=25)

    assert np.isnan(route_km[0]) and np.isnan(off_km[0])


def test_one_station_per_stretch_the_nearest_to_the_road():
    stations = pd.DataFrame(
        [
            station(1, km=20, east_km=5),
            station(2, km=60, east_km=1),  # same 0–150 km stretch, nearer the road
            station(3, km=200, east_km=3),
            station(4, km=210, east_km=40),  # too far off the route
            station(5, km=320, east_km=0.5, last="Dec 2024"),  # record ends before the race
        ]
    )

    chosen = select_stations(stations, LINE, WINDOW, spacing_km=150, max_off_route_km=25)

    assert chosen.station_id.tolist() == [2, 3]
    assert chosen.route_km.is_monotonic_increasing
    assert list(chosen.columns) == ["station_id", "name", "lat", "lon", "route_km", "off_route_km"]


def test_pinned_stations_are_used_as_they_are():
    stations = pd.DataFrame(
        [station(1, km=20, east_km=5), station(2, km=60, east_km=1), station(3, km=200, east_km=3)]
    )

    chosen = select_stations(stations, LINE, WINDOW, spacing_km=150, max_off_route_km=25, ids=[3, 1])

    assert chosen.station_id.tolist() == [1, 3]  # both, in route order, though 2 is nearer the road
    assert chosen.route_km.tolist() == pytest.approx([20, 200], abs=0.06)


def test_a_pinned_station_that_is_unknown_or_too_far_is_refused():
    stations = pd.DataFrame([station(1, km=20, east_km=5), station(4, km=210, east_km=40)])

    with pytest.raises(ValueError, match="not in BoM"):
        select_stations(stations, LINE, WINDOW, spacing_km=150, max_off_route_km=25, ids=[1, 99])
    with pytest.raises(ValueError, match=r"farther than 25 km.*\[4\]"):
        select_stations(stations, LINE, WINDOW, spacing_km=150, max_off_route_km=25, ids=[1, 4])


def bom_csv(station_id: int, rows: list[tuple[int, int, int, str]]) -> str:
    header = (
        "Product code,Bureau of Meteorology station number,Year,Month,Day,"
        "Daily global solar exposure (MJ/m*m)\n"
    )
    body = "".join(f"IDCJAC0016,{station_id:06d},{y},{m:02d},{d:02d},{v}\n" for y, m, d, v in rows)
    return header + body


def write_zip(path, station_id: int, rows) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"IDCJAC0016_{station_id:06d}_1800_Data.csv", bom_csv(station_id, rows))
        archive.writestr(f"IDCJAC0016_{station_id:06d}_1800_Note.txt", "notes")


def test_a_daily_file_is_read_and_missing_days_are_dropped(tmp_path):
    path = tmp_path / "IDCJAC0016_015590_1800.zip"
    write_zip(path, 15590, [(2025, 8, 24, "21.4"), (2025, 8, 25, ""), (2025, 8, 26, "19.0")])

    daily = read_daily_exposure(path)

    assert daily.station_id.tolist() == [15590, 15590]
    assert daily.date.tolist() == [date(2025, 8, 24), date(2025, 8, 26)]
    assert daily.exposure_mj_m2.tolist() == [21.4, 19.0]


def test_only_chosen_stations_inside_the_window_are_kept(tmp_path):
    write_zip(
        tmp_path / "IDCJAC0016_000002_1800.zip",
        2,
        [(2025, 7, 26, "1"), (2025, 7, 27, "2"), (2025, 9, 26, "3")],
    )
    write_zip(tmp_path / "IDCJAC0016_000099_1800.zip", 99, [(2025, 8, 24, "4")])  # not chosen
    chosen = pd.DataFrame({"station_id": [2, 3]})

    daily = daily_for(chosen, tmp_path, WINDOW)

    assert daily.station_id.tolist() == [2, 2]
    assert daily.exposure_mj_m2.tolist() == [2.0, 3.0]
    assert (daily.source == SOURCE).all()


def test_a_folder_the_browser_unpacked_is_read_too(tmp_path):
    folder = tmp_path / "IDCJAC0016_000002_1800"
    folder.mkdir()
    (folder / "IDCJAC0016_000002_1800_Data.csv").write_text(bom_csv(2, [(2025, 8, 24, "21.4")]))
    write_zip(tmp_path / "IDCJAC0016_000002_1800.zip", 2, [(2025, 8, 24, "21.4")])  # same data twice

    daily = daily_for(pd.DataFrame({"station_id": [2]}), tmp_path, WINDOW)

    assert daily.exposure_mj_m2.tolist() == [21.4]


def test_no_files_gives_an_empty_table(tmp_path):
    daily = daily_for(pd.DataFrame({"station_id": [1]}), tmp_path, WINDOW)

    assert daily.empty
    assert {"station_id", "date", "exposure_mj_m2", "source"} <= set(daily.columns)


def test_the_route_can_come_from_the_frontend_geojson(tmp_path):
    path = tmp_path / "route.geojson"
    features = [
        {
            "type": "Feature",
            "properties": {"kind": "control_stop"},
            "geometry": {"type": "Point", "coordinates": [1, 2]},
        },
        {
            "type": "Feature",
            "properties": {"kind": "route"},
            "geometry": {"type": "LineString", "coordinates": [[133, -20], [133, -21]]},
        },
    ]
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))

    assert load_route_line(path).equals(LineString([(133, -20), (133, -21)]))


def beside(start: tuple[float, float], azimuth: float, metres: float, side_m: float) -> tuple[float, float]:
    """The point `side_m` to the left of a geodesic, square to it at `metres` along."""
    lon, lat, back_azimuth = GEOD.fwd(*start, azimuth, metres)
    return offset((lon, lat), back_azimuth + 180 - 90, side_m)


def test_km_stay_accurate_along_a_long_route_that_turns():
    # 1,500 km south, then 600 km east: the size and shape of the real route (vertices every 10 km).
    corner = offset(START, 180, 1_500_000)
    route = LineString(
        [
            START,
            *[offset(START, 180, m) for m in range(10_000, 1_500_001, 10_000)],
            *[offset(corner, 90, m) for m in range(10_000, 600_001, 10_000)],
        ]
    )
    on_leg_1 = beside(START, 180, 1_234_500, -3_000)  # 3 km to the right (west) of km 1234.5
    on_leg_2 = beside(corner, 90, 456_700, 5_000)  # 5 km to the left (north) of km 1956.7

    route_km, off_km = place_on_route(route, *np.array([on_leg_1, on_leg_2]).T)

    np.testing.assert_allclose(route_km, [1234.5, 1956.7], atol=0.1)
    np.testing.assert_allclose(off_km, [3.0, 5.0], atol=0.05)
