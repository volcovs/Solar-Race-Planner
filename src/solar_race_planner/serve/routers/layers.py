"""Map layers under the route: ESA WorldCover land cover and the roughness z0 it implies.

GET /layers/{name} answers with XYZ tile templates, a legend and the dataset's credit
(MapLayer in frontend/src/lib/layers.ts). Microsoft Planetary Computer renders the tiles on
request and needs no key: the server registers the WorldCover 2021 mosaic once an hour and
colours it per class, so z0 uses the same table as the planner (model.wind, DAT-05).
"""

import json
import threading
import time
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from solar_race_planner.model.wind import WORLDCOVER_CLASSES

router = APIRouter(tags=["Web app"])

MOSAIC_API = "https://planetarycomputer.microsoft.com/api/data/v1/mosaic"
MINZOOM = 6  # Planetary Computer's lowest zoom for this collection
SEARCH_TTL_S = 3600.0  # registered searches can expire; register again after this
CREDIT = "© ESA WorldCover 2021 / Copernicus Sentinel data"
CREDIT_URL = "https://esa-worldcover.org"

# ESA's own colour for each WorldCover class (the product's legend).
CLASS_COLOURS: dict[int, str] = {
    10: "#006400",
    20: "#ffbb22",
    30: "#ffff4c",
    40: "#f096ff",
    50: "#fa0000",
    60: "#b4b4b4",
    70: "#f0f0f0",
    80: "#0064c8",
    90: "#0096a0",
    95: "#00cf75",
    100: "#fae6a0",
}
# Light (smooth) to dark (rough), one step per distinct z0 in the table.
Z0_RAMP = ["#ffffd4", "#fee391", "#fec44f", "#fe9929", "#ec7014", "#cc4c02", "#8c2d04"]

LayerName = Literal["landcover", "z0"]


class LegendEntry(BaseModel):
    label: str
    color: str


class MapLayerOut(BaseModel):
    """A raster layer to draw under the route (MapLayer in frontend/src/lib/layers.ts)."""

    name: LayerName
    tiles: list[str]
    minzoom: int
    attribution: str
    attribution_url: str
    legend: list[LegendEntry]


def z0_steps() -> list[tuple[float, str, list[int]]]:
    """(z0, colour, class codes) per distinct z0 in the planner's table, smoothest first."""
    values = sorted({z0 for _, z0 in WORLDCOVER_CLASSES.values()})
    if len(values) > len(Z0_RAMP):
        raise RuntimeError("More distinct z0 values than colours in Z0_RAMP.")
    return [
        (z0, Z0_RAMP[i], [code for code, (_, v) in WORLDCOVER_CLASSES.items() if v == z0])
        for i, z0 in enumerate(values)
    ]


def class_colours(name: LayerName) -> dict[int, str]:
    if name == "landcover":
        return dict(CLASS_COLOURS)
    return {code: colour for _, colour, codes in z0_steps() for code in codes}


def legend(name: LayerName) -> list[LegendEntry]:
    if name == "landcover":
        return [
            LegendEntry(label=label, color=CLASS_COLOURS[code])
            for code, (label, _) in WORLDCOVER_CLASSES.items()
        ]
    return [
        LegendEntry(label=f"{z0:g} m · {', '.join(WORLDCOVER_CLASSES[c][0] for c in codes)}", color=colour)
        for z0, colour, codes in z0_steps()
    ]


def _rgba(hex_colour: str) -> list[int]:
    return [int(hex_colour[i : i + 2], 16) for i in (1, 3, 5)] + [255]


_search: dict[str, float | str] = {}
_search_lock = threading.Lock()


def search_id() -> str:
    """The registered WorldCover 2021 (v200) mosaic, registered again once it is an hour old."""
    with _search_lock:
        if _search and time.monotonic() - float(_search["at"]) < SEARCH_TTL_S:
            return str(_search["id"])
        response = httpx.post(
            f"{MOSAIC_API}/register",
            json={
                "collections": ["esa-worldcover"],
                "filter-lang": "cql2-json",
                # The 2021 map only: the collection also holds 2020's.
                "filter": {"op": "=", "args": [{"property": "esa_worldcover:product_version"}, "2.0.0"]},
            },
            timeout=10.0,
        )
        response.raise_for_status()
        _search.update(id=response.json()["searchid"], at=time.monotonic())
        return str(_search["id"])


@router.get(
    "/layers/{name}",
    response_model=MapLayerOut,
    summary="A map layer's tiles, legend and credit",
    description=(
        "`landcover`: ESA WorldCover 2021 classes in ESA's colours. `z0`: the same map coloured by the "
        "roughness length the planner gives each class. Tile URLs can expire, so ask again on each use."
    ),
    responses={502: {"description": "The tile service could not be reached"}},
)
def get_layer(name: LayerName) -> MapLayerOut:
    try:
        sid = search_id()
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="The land-cover tile service is unavailable.") from exc
    colormap = {str(code): _rgba(colour) for code, colour in class_colours(name).items()}
    query = httpx.QueryParams(
        collection="esa-worldcover",
        assets="map",
        nodata="0",
        format="png",  # the default is JPEG, which smears the class colours at their edges
        colormap=json.dumps(colormap, separators=(",", ":")),
    )
    return MapLayerOut(
        name=name,
        tiles=[f"{MOSAIC_API}/{sid}/tiles/WebMercatorQuad/{{z}}/{{x}}/{{y}}?{query}"],
        minzoom=MINZOOM,
        attribution=CREDIT,
        attribution_url=CREDIT_URL,
        legend=legend(name),
    )
