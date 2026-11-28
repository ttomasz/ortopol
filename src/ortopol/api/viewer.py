"""A browser page at ``/viewer``: the mosaic over an OSM basemap.

For looking at the output without setting up QGIS, JOSM or iD. It uses only the
public API (tiles and ``/point``), with relative URLs, so it works behind any
path prefix and needs no CORS. Those URLs resolve against the page's parent, so
the route must stay one segment with no trailing slash: from ``/viewer/`` they
would point at ``/viewer/tiles/...``.

Ported from the PoC's viewer, minus its ``year`` and ``layer`` parameters,
which the real API does not have.

The zoom range, bounds, rankings and formats are written into the page from the
constants in ``ortopol.api.tiles``, so the page cannot ask for a tile the API
would refuse.
"""

import json
from importlib.resources import files

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from ortopol.api import tiles

router = APIRouter(tags=["viewer"])

#: Same as TileJSON: the page changes only with deploys.
CACHE_CONTROL = tiles.CACHE_CONTROL_TILEJSON

_PLACEHOLDER = "__ORTOPOL_CONFIG__"


def page_config() -> dict:
    """What the page needs to know about the API."""
    return {
        "minZoom": tiles.MIN_ZOOM,
        "maxZoom": tiles.MAX_ZOOM,
        "maxZoom2x": tiles.MAX_ZOOM_2X,
        "bounds": list(tiles.BOUNDS),
        "attribution": tiles.ATTRIBUTION,
        "rankings": list(tiles.Ranking.__args__),
        "formats": list(tiles.ImageFormat.__args__),
    }


def render_page() -> str:
    template = files("ortopol.api").joinpath("viewer.html").read_text("utf-8")
    # Inside <script type="application/json">, "</" could close the tag early;
    # the attribution is HTML, so it does contain one.
    config = json.dumps(page_config()).replace("</", "<\\/")
    return template.replace(_PLACEHOLDER, config)


_PAGE = render_page()


@router.api_route("/viewer", methods=["GET", "HEAD"], include_in_schema=False)
async def viewer() -> HTMLResponse:
    return HTMLResponse(_PAGE, headers={"Cache-Control": CACHE_CONTROL})
