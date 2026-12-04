"""Offline tests for ESA WorldCover roughness sampling and aggregation (DAT-05)."""

import math
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from pyproj import Geod
from shapely.geometry import Point

from solar_race_planner.ingest.roughness import (
    BAND_NAME,
    DATASET_ID,
    SCALE_M,
    add_roughness,
    fetch_worldcover_histograms,
    segment_corridor,
)
from solar_race_planner.model.wind import DEFAULT_Z0_M, WORLDCOVER_Z0_M, car_wind

GEOD = Geod(ellps="WGS84")


def test_corridor_samples_50m_each_side_and_masks_10m_road_centreline():
    lon, lat, heading = 133.0, -20.0, 0.0  # driving due north
    corridor = segment_corridor(lon, lat, heading_deg=heading, length_m=100.0)

    assert len(corridor.geoms) == 2

    # Road centreline and points within +-10 m must be excluded.
    assert not corridor.contains(Point(lon, lat))
    for side in (-90.0, 90.0):
        inner_lon, inner_lat, _ = GEOD.fwd(lon, lat, side, 5.0)
        assert not corridor.contains(Point(inner_lon, inner_lat))

        # Midpoints of the +-10..50 m roadside strips must be included.
        mid_lon, mid_lat, _ = GEOD.fwd(lon, lat, side, 30.0)
        assert corridor.contains(Point(mid_lon, mid_lat))

        # Points outside +-50 m must be excluded.
        outer_lon, outer_lat, _ = GEOD.fwd(lon, lat, side, 60.0)
        assert not corridor.contains(Point(outer_lon, outer_lat))

    # Two 100 m x 40 m strips = ~8,000 m^2 total geodesic area.
    area_m2 = sum(abs(GEOD.geometry_area_perimeter(poly)[0]) for poly in corridor.geoms)
    assert area_m2 == pytest.approx(8000.0, rel=1e-3)


def test_add_roughness_computes_log_average_and_interpolates_missing():
    segments = pd.DataFrame(
        {
            "segment_id": [0, 1, 2],
            "km_start": [0.0, 0.1, 0.2],
            "km_end": [0.1, 0.2, 0.3],
            "lat": [-20.0, -20.001, -20.002],
            "lon": [133.0, 133.0, 133.0],
            "heading_deg": [180.0, 180.0, 180.0],
        }
    )
    histograms = {
        0: {"30": 80.0},  # grassland: 0.03 m
        1: {},  # missing -> interpolated in log-space between 0.03 and 0.12
        2: {"20": 40.0, "60": 10.0},  # shrubland (0.1) + bare (0.005)
    }

    enriched, missing = add_roughness(segments, histograms)
    expected_seg2 = math.exp((40.0 * math.log(0.1) + 10.0 * math.log(0.005)) / 50.0)
    expected_seg1 = math.exp((math.log(0.03) + math.log(expected_seg2)) / 2.0)

    assert missing == 1
    assert enriched["z0_m"].tolist() == pytest.approx([0.03, expected_seg1, expected_seg2])
    assert enriched.loc[0, "dominant_class"] == 30
    assert pd.isna(enriched.loc[1, "dominant_class"])
    assert enriched.loc[2, "dominant_class"] == 20

    # Resulting z0_m plugs directly into MOD-03 car_wind.
    head, cross = car_wind(10.0, 180.0, enriched["z0_m"], enriched["heading_deg"])
    assert np.all(head > 0)
    assert np.allclose(cross, 0.0, atol=1e-9)


def test_add_roughness_falls_back_to_default_when_all_missing():
    segments = pd.DataFrame(
        {
            "segment_id": [0, 1],
            "km_start": [0.0, 0.1],
            "km_end": [0.1, 0.2],
            "lat": [-20.0, -20.001],
            "lon": [133.0, 133.0],
            "heading_deg": [180.0, 180.0],
        }
    )
    enriched, missing = add_roughness(segments, {})
    assert missing == 2
    assert enriched["z0_m"].tolist() == pytest.approx([DEFAULT_Z0_M, DEFAULT_Z0_M])
    assert enriched["dominant_class"].isna().all()


def test_fetch_worldcover_histograms_batches_and_queries_worldcover_offline():
    calls: list[dict] = []

    class FakeImage:
        def select(self, band: str):
            calls.append({"select": band})
            return self

        def reduceRegions(self, collection, reducer, scale: int):  # noqa: N802
            calls.append({"batch_len": len(collection), "reducer": reducer, "scale": scale})
            features = [
                {
                    "properties": {
                        "segment_id": feat["properties"]["segment_id"],
                        "histogram": {"30": 60.0, "20": 20.0},
                    }
                }
                for feat in collection
            ]
            return SimpleNamespace(getInfo=lambda: {"features": features})

    fake_ee = SimpleNamespace(
        ImageCollection=lambda dataset_id: SimpleNamespace(
            first=lambda: (calls.append({"dataset_id": dataset_id}) or FakeImage())
        ),
        Geometry=SimpleNamespace(MultiPolygon=lambda coords: {"type": "MultiPolygon", "coordinates": coords}),
        Feature=lambda geom, props: {"geometry": geom, "properties": props},
        FeatureCollection=lambda features: features,
        Reducer=SimpleNamespace(frequencyHistogram=lambda: "freq_hist"),
    )

    segments = pd.DataFrame(
        {
            "segment_id": [0, 1, 2],
            "km_start": [0.0, 0.1, 0.2],
            "km_end": [0.1, 0.2, 0.3],
            "lat": [-20.0, -20.001, -20.002],
            "lon": [133.0, 133.0, 133.0],
            "heading_deg": [180.0, 180.0, 180.0],
        }
    )

    histograms = fetch_worldcover_histograms(segments, batch_size=2, ee_module=fake_ee)

    assert set(histograms) == {0, 1, 2}
    assert histograms[0] == {"30": 60.0, "20": 20.0}
    assert calls[0] == {"dataset_id": DATASET_ID}
    assert calls[1] == {"select": BAND_NAME}
    assert [c["batch_len"] for c in calls[2:]] == [2, 1]
    assert all(c["scale"] == SCALE_M and c["reducer"] == "freq_hist" for c in calls[2:])
    assert WORLDCOVER_Z0_M[30] == pytest.approx(0.03)
