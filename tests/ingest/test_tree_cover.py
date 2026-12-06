import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import yaml
from shapely.geometry import MultiPolygon, Point, Polygon

from solar_race_planner.ingest.tree_cover import (
    CORRIDOR_HALF_WIDTH_M,
    S2_DATASET_ID,
    SCALE_M,
    WORLDCOVER_BAND,
    WORLDCOVER_DATASET_ID,
    _fwd_wgs84,
    add_tree_cover,
    combine_worldcover_and_ndvi,
    fetch_sentinel2_ndvi,
    fetch_worldcover_histograms,
    main,
    ndvi_to_tree_proxy,
    segment_corridor,
    tree_fraction_from_histogram,
)


def _sample_segments() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "segment_id": [0, 1, 2],
            "km_start": [0.0, 0.1, 0.2],
            "km_end": [0.1, 0.2, 0.3],
            "lat": [-14.0, -14.0009, -14.0018],
            "lon": [132.0, 132.0, 132.0],
            "heading_deg": [180.0, 180.0, 180.0],
        }
    )


def test_fwd_wgs84_broadcasts_scalars_to_matching_geod_arrays(monkeypatch):
    import sys

    seen_shapes: list[tuple[tuple[int, ...], ...]] = []

    class FakeGeod:
        def __init__(self, ellps: str):
            assert ellps == "WGS84"

        def fwd(self, lon, lat, az, dist):
            seen_shapes.append((lon.shape, lat.shape, az.shape, dist.shape))
            if not (len(lon) == len(lat) == len(az) == len(dist)):
                raise RuntimeError("Array lengths are not the same.")
            return lon + 0.0001, lat + 0.0001, az

    monkeypatch.setitem(sys.modules, "pyproj", SimpleNamespace(Geod=FakeGeod))
    out_lon, out_lat = _fwd_wgs84(np.array([132.0, 132.1]), np.array([-14.0, -14.1]), 90.0, 20.0)
    assert out_lon.shape == (2,)
    assert out_lat.shape == (2,)
    assert seen_shapes == [((2,), (2,), (2,), (2,))]


def test_segment_corridor_covers_narrow_20m_band():
    lon, lat = 132.0, -14.0
    corridor = segment_corridor(lon, lat, heading_deg=0.0, length_m=100.0)

    assert isinstance(corridor, Polygon)
    assert corridor.contains(Point(lon, lat))

    for side in (-90.0, 90.0):
        in_lon, in_lat = _fwd_wgs84(np.array([lon]), np.array([lat]), side, 15.0)
        out_lon, out_lat = _fwd_wgs84(np.array([lon]), np.array([lat]), side, 25.0)
        assert corridor.contains(Point(float(in_lon[0]), float(in_lat[0])))
        assert not corridor.contains(Point(float(out_lon[0]), float(out_lat[0])))


def test_segment_corridor_supports_optional_road_mask():
    lon, lat = 132.0, -14.0
    corridor = segment_corridor(lon, lat, heading_deg=90.0, length_m=100.0, inner_m=5.0, outer_m=20.0)

    assert isinstance(corridor, MultiPolygon)
    assert len(corridor.geoms) == 2
    assert not corridor.contains(Point(lon, lat))

    for side in (0.0, 180.0):
        mid_lon, mid_lat = _fwd_wgs84(np.array([lon]), np.array([lat]), side, 12.0)
        far_lon, far_lat = _fwd_wgs84(np.array([lon]), np.array([lat]), side, 25.0)
        assert corridor.contains(Point(float(mid_lon[0]), float(mid_lat[0])))
        assert not corridor.contains(Point(float(far_lon[0]), float(far_lat[0])))


def test_tree_fraction_from_histogram_handles_worldcover_classes():
    assert tree_fraction_from_histogram({"10": 30.0, "30": 60.0, "50": 10.0}) == pytest.approx(0.3)
    assert tree_fraction_from_histogram({10: 20.0, 95: 5.0, 60: 75.0}) == pytest.approx(0.25)
    assert tree_fraction_from_histogram({"10": 10.0, "999": 90.0, "bad": 5.0}) == pytest.approx(1.0)
    assert tree_fraction_from_histogram({}) is None
    assert tree_fraction_from_histogram({"30": 0.0}) is None


def test_ndvi_proxy_and_worldcover_blend():
    assert ndvi_to_tree_proxy(0.1) == 0.0
    assert ndvi_to_tree_proxy(0.4) == pytest.approx(0.5)
    assert ndvi_to_tree_proxy(0.8) == 1.0

    assert combine_worldcover_and_ndvi(0.4, None) == pytest.approx(0.4)
    assert combine_worldcover_and_ndvi(0.4, float("nan")) == pytest.approx(0.4)
    # 0.75 * 0.4 + 0.25 * 0.8 = 0.50 (with ndvi = 0.52 -> (0.52-0.2)/0.4 = 0.8)
    assert combine_worldcover_and_ndvi(0.4, 0.52, ndvi_weight=0.25) == pytest.approx(0.5)


def test_add_tree_cover_interpolates_missing_and_falls_back_to_zero():
    segs = _sample_segments()
    histograms = {0: {"10": 40.0, "30": 60.0}, 1: {}, 2: {"10": 80.0, "60": 20.0}}

    enriched, missing = add_tree_cover(segs, histograms)
    assert missing == 1
    assert enriched["tree_frac"].tolist() == pytest.approx([0.4, 0.6, 0.8])

    all_missing, missing_all = add_tree_cover(segs, {})
    assert missing_all == 3
    assert all_missing["tree_frac"].tolist() == pytest.approx([0.0, 0.0, 0.0])


def test_add_tree_cover_with_optional_ndvi():
    segs = _sample_segments()
    histograms = {0: {"10": 40.0, "30": 60.0}, 1: {"30": 100.0}, 2: {"10": 80.0, "60": 20.0}}
    ndvi = {0: 0.52, 1: 0.2, 2: 0.6}

    enriched, missing = add_tree_cover(segs, histograms, ndvi_by_segment=ndvi, ndvi_weight=0.25)
    assert missing == 0
    assert enriched["ndvi"].tolist() == pytest.approx([0.52, 0.2, 0.6])
    assert enriched["tree_frac"].tolist() == pytest.approx([0.5, 0.0, 0.85])


def _fake_ee(calls: list[dict], *, ndvi_value: float = 0.4):
    class FakeImage:
        def select(self, band: str):
            calls.append({"select": band})
            return self

        def reduceRegions(self, collection, reducer, scale: int):  # noqa: N802
            calls.append({"batch_len": len(collection), "reducer": reducer, "scale": scale})
            if reducer == "freq_hist":
                features = [
                    {
                        "properties": {
                            "segment_id": feat["properties"]["segment_id"],
                            "histogram": {"10": 25.0, "30": 75.0},
                        }
                    }
                    for feat in collection
                ]
            else:
                features = [
                    {
                        "properties": {
                            "segment_id": feat["properties"]["segment_id"],
                            "mean": ndvi_value,
                        }
                    }
                    for feat in collection
                ]
            return SimpleNamespace(getInfo=lambda: {"features": features})

    class FakeCollection:
        def __init__(self, dataset_id: str):
            calls.append({"dataset_id": dataset_id})

        def first(self):
            return FakeImage()

        def filterBounds(self, bounds):  # noqa: N802
            calls.append({"filterBounds": bounds})
            return self

        def filterDate(self, start: str, end: str):  # noqa: N802
            calls.append({"filterDate": (start, end)})
            return self

        def filter(self, flt):
            calls.append({"filter": flt})
            return self

        def map(self, fn):
            calls.append({"mapped": True})
            return self

        def median(self):
            return FakeImage()

    class FakeFeatureCollection:
        def __init__(self, features):
            self._features = features

        def __len__(self):
            return len(self._features)

        def __iter__(self):
            return iter(self._features)

        def geometry(self):
            return SimpleNamespace(bounds=lambda: "bounds")

    return SimpleNamespace(
        ImageCollection=FakeCollection,
        Geometry=SimpleNamespace(
            Polygon=lambda coords: {"type": "Polygon", "coordinates": coords},
            MultiPolygon=lambda coords: {"type": "MultiPolygon", "coordinates": coords},
        ),
        Feature=lambda geom, props: {"geometry": geom, "properties": props},
        FeatureCollection=FakeFeatureCollection,
        Filter=SimpleNamespace(lt=lambda field, val: (field, val)),
        Reducer=SimpleNamespace(frequencyHistogram=lambda: "freq_hist", mean=lambda: "mean"),
    )


def test_fetch_worldcover_and_sentinel2_offline():
    calls: list[dict] = []
    fake_ee = _fake_ee(calls, ndvi_value=0.45)
    segs = _sample_segments()

    histograms = fetch_worldcover_histograms(segs, batch_size=2, ee_module=fake_ee)
    assert set(histograms) == {0, 1, 2}
    assert histograms[0] == {"10": 25.0, "30": 75.0}
    assert calls[0] == {"dataset_id": WORLDCOVER_DATASET_ID}
    assert calls[1] == {"select": WORLDCOVER_BAND}
    assert [c["batch_len"] for c in calls[2:]] == [2, 1]
    assert all(c["scale"] == SCALE_M for c in calls[2:])

    s2_calls: list[dict] = []
    s2_ee = _fake_ee(s2_calls, ndvi_value=0.45)
    ndvi = fetch_sentinel2_ndvi(segs, "2025-08-01", "2025-09-01", batch_size=2, ee_module=s2_ee)
    assert ndvi == {0: 0.45, 1: 0.45, 2: 0.45}
    assert s2_calls[0] == {"dataset_id": S2_DATASET_ID}
    assert {"filterDate": ("2025-08-01", "2025-09-01")} in s2_calls


def test_cli_writes_tree_frac_and_metadata(tmp_path, monkeypatch):
    segs_path = tmp_path / "segments.parquet"
    out_path = tmp_path / "segments_out.parquet"
    meta_path = tmp_path / "tree_cover.meta.json"
    cfg_path = tmp_path / "race.yaml"

    _sample_segments().to_parquet(segs_path, index=False)
    cfg_path.write_text(
        yaml.safe_dump({"reference_race": {"first_day": "2025-08-24", "last_day": "2025-08-29"}}),
        encoding="utf-8",
    )

    monkeypatch.setattr("solar_race_planner.ingest.tree_cover.init_gee", lambda key_path=None: None)
    monkeypatch.setattr(
        "solar_race_planner.ingest.tree_cover.fetch_worldcover_histograms",
        lambda segs, **kw: {0: {"10": 50.0, "30": 50.0}, 1: {"30": 100.0}, 2: {"10": 20.0, "30": 80.0}},
    )
    monkeypatch.setattr(
        "solar_race_planner.ingest.tree_cover.fetch_sentinel2_ndvi",
        lambda segs, **kw: {0: 0.6, 1: 0.2, 2: 0.4},
    )

    main(
        [
            "--segments",
            str(segs_path),
            "--out",
            str(out_path),
            "--meta",
            str(meta_path),
            "--config",
            str(cfg_path),
            "--with-ndvi",
            "--ndvi-weight",
            "0.25",
        ]
    )

    out = pd.read_parquet(out_path)
    assert out["tree_frac"].tolist() == pytest.approx([0.625, 0.0, 0.275])
    assert out["ndvi"].tolist() == pytest.approx([0.6, 0.2, 0.4])

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["corridor_half_width_m"] == CORRIDOR_HALF_WIDTH_M
    assert meta["sentinel2_dataset"] == S2_DATASET_ID
    assert meta["row_count"] == 3
    assert meta["tree_frac_gt_0_count"] == 2
