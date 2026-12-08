import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from solar_race_planner.model.wind import WORLDCOVER_CLASSES
from solar_race_planner.serve import app as app_module
from solar_race_planner.serve.routers import layers


@pytest.fixture
def web() -> TestClient:
    return TestClient(app_module.app)


@pytest.fixture
def tile_service(monkeypatch):
    """Planetary Computer's register call, counted; no network."""
    calls: list[dict] = []

    def post(url, json, timeout):
        calls.append({"url": url, "json": json})
        return httpx.Response(200, json={"searchid": "abc123"}, request=httpx.Request("POST", url))

    layers._search.clear()
    monkeypatch.setattr(layers.httpx, "post", post)
    yield calls
    layers._search.clear()


def _colormap(tile_url: str) -> dict[str, list[int]]:
    return json.loads(parse_qs(urlsplit(tile_url).query)["colormap"][0])


def test_landcover_layer_has_tiles_legend_and_credit(web, tile_service):
    response = web.get("/layers/landcover")
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "landcover"
    (tiles,) = data["tiles"]
    assert "/abc123/tiles/WebMercatorQuad/{z}/{x}/{y}?" in tiles
    assert data["minzoom"] == 6
    assert data["attribution"] and data["attribution_url"].startswith("https://")
    assert [e["label"] for e in data["legend"]] == [label for label, _ in WORLDCOVER_CLASSES.values()]
    assert _colormap(tiles)["10"] == [0, 100, 0, 255]  # ESA's tree-cover green
    # The 2021 (v200) map only.
    assert tile_service[0]["json"]["filter"]["args"][1] == "2.0.0"


def test_z0_layer_colours_classes_by_the_planners_roughness(web, tile_service):
    data = web.get("/layers/z0").json()
    distinct = sorted({z0 for _, z0 in WORLDCOVER_CLASSES.values()})
    assert len(data["legend"]) == len(distinct)
    assert data["legend"][0]["label"].startswith(f"{distinct[0]:g} m")
    colours = _colormap(data["tiles"][0])
    # Classes with the same z0 share a colour; different z0, different colours.
    assert colours["10"] == colours["50"]  # tree cover and built-up: 0.8 m
    assert colours["10"] != colours["30"]
    assert set(colours) == {str(code) for code in WORLDCOVER_CLASSES}


def test_registers_once_and_reuses_the_search(web, tile_service):
    web.get("/layers/landcover")
    web.get("/layers/z0")
    assert len(tile_service) == 1


def test_unknown_layer_is_422(web, tile_service):
    assert web.get("/layers/elevation").status_code == 422


def test_tile_service_down_is_502(web, monkeypatch):
    def post(url, json, timeout):
        raise httpx.ConnectError("down")

    layers._search.clear()
    monkeypatch.setattr(layers.httpx, "post", post)
    assert web.get("/layers/landcover").status_code == 502
