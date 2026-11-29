"""Mosaic tiles, TileJSON, the date overlay and point lookup.

Public surface (all ``GET`` and ``HEAD``, CORS ``*``)::

    /tiles/{ranking}/{z}/{x}/{y}[@2x].{webp|jpg|png}    ?as_of=YYYY-MM-DD
    /tiles/{ranking}/tilejson.json                       ?format=&tile_size=&as_of=
    /overlay/{ranking}/{z}/{x}/{y}[@2x].{png|webp}       ?as_of=
    /point/{ranking}                                     ?lon=&lat=&z=&as_of=

``as_of`` is the only query parameter a tile URL takes: rankings, size and format
are in the path, because CDNs often leave the query string out of the cache key.
There is no tile-matrix-set segment: WebMercatorQuad is the only grid, since the
COGs are written to it at conversion (``TILING_SCHEME=GoogleMapsCompatible``).

Status codes: ``400`` for any value outside what is supported (ranking, format,
suffix, x/y outside the zoom's range, z outside ``MIN_ZOOM``..max, a malformed
``as_of``); ``200`` with a transparent image when a valid tile has no imagery;
``404`` only for paths that match no route.

Serving strategy, from docs/titiler_notes.md and the PoC measurements:

* Filter candidates in PostGIS on ``geom_footprint`` instead of handing every
  asset to ``mosaic_reader``, which only discards non-contributing files *after*
  GDAL has opened them.
* Render from the footprint walk's contributor list, not from every candidate:
  tiles on the border or coast never fill, so ``FirstMethod``'s early exit never
  fires and every candidate would be opened.
* Derive the ETag from the ordered render list the walk produces, so
  ``If-None-Match`` is answered with no COG read at all.
* Attribution (``/point``, the overlay) comes from footprints alone. With 1 m
  footprints the PoC put 99.92-99.97% of pixels on the right sheet at z18-z21
  (docs/poc_bbox_results.md).
"""

import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal

import numpy as np
import rasterio
import rio_tiler
import shapely
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from psycopg import AsyncConnection
from psycopg.rows import class_row
from rasterio import windows
from rio_tiler.errors import EmptyMosaicError
from rio_tiler.io import Reader
from rio_tiler.models import ImageData
from rio_tiler.mosaic import mosaic_reader
from rio_tiler.mosaic.methods.defaults import FirstMethod
from rio_tiler.profiles import img_profiles
from shapely.geometry import box
from starlette.concurrency import run_in_threadpool

from ortopol import zoom
from ortopol.api.deps import ConnDep, SettingsDep
from ortopol.db.models import Sheet

router = APIRouter(tags=["tiles"])

Ranking = Literal["latest", "sharpest", "balanced"]
ImageFormat = Literal["webp", "jpg", "png"]
OverlayFormat = Literal["png", "webp"]

MEDIA_TYPES = {"webp": "image/webp", "jpg": "image/jpeg", "png": "image/png"}

#: The live mosaic starts here. Below it one tile spans hundreds of thousands of
#: candidate sheets and never fills, so it cannot be rendered per request; a
#: precomputed pyramid for z4-z11 is deferred (D12). Applies to the overlay too.
MIN_ZOOM = 12
#: Highest zoom in 256 px terms (D9), the same constant the converter caps at. A
#: ``@2x`` tile has the detail of the 256 px tile one zoom deeper, so its maximum
#: is one lower.
MAX_ZOOM = zoom.MAX_ZOOM
MAX_ZOOM_2X = MAX_ZOOM - 1

#: Tiles and metadata. A 304 costs one candidate query, so revalidation is cheap;
#: ``max-age`` is mainly how long a bad deploy stays on screens, since browser
#: caches cannot be purged.
CACHE_CONTROL = "public, max-age=3600, stale-while-revalidate=86400"
#: TileJSON changes only with deploys.
CACHE_CONTROL_TILEJSON = "public, max-age=3600"

#: Hand-bumped whenever output can change while inputs do not: encoder
#: settings, the resampling rule, ranking or mosaic code, gap filling.
RENDER_VERSION = "r1"

#: A sheet appears in a tile's contributor list only above this share of the
#: tile. Footprints are off by a few tenths of a metre at sheet edges, which at
#: z20 is a sliver of a few pixels; every sliver in the PoC run was <=171 px
#: (0.26% of a 256 px tile), and a real 3.86% contributor stays visible.
MIN_CONTRIBUTOR_SHARE = 0.005

#: Orthophotos are public data and need no attribution; this is a courtesy so
#: viewers (iD shows it under the map) know where the imagery comes from.
ATTRIBUTION = '<a href="https://www.geoportal.gov.pl/">Ortofotomapa: GUGiK</a>'

#: Poland's extent, for TileJSON ``bounds``.
BOUNDS = (14.12, 49.0, 24.15, 54.84)

#: ``balanced`` prefers sheets acquired within this many years of the newest
#: colour sheet covering the tile (D27). Also the exact staleness bound: nothing
#: older than that can be preferred.
RECENCY_WINDOW_YEARS = 1

#: Most sheets handed to ``mosaic_reader`` for one tile. The footprint walk
#: already stops once the tile is covered, so this only bites on a pathological
#: tile; it is the PoC tile server's hard cap.
MAX_RENDER_SHEETS = 32

#: Render-list footprints are grown by this many ground metres, so a footprint
#: falling a few tenths of a metre short of its pixels leaves no specks.
RENDER_GROW_M = 1.0

#: The candidate query looks this many mercator metres beyond the tile, so a
#: footprint that only reaches the tile once grown is still a candidate.
CANDIDATE_MARGIN_M = 2.0

#: From docs/titiler_notes.md. Harmless on local files, essential on object
#: storage.
GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "GDAL_INGESTED_BYTES_AT_OPEN": "32768",
    "VSI_CACHE": "TRUE",
    "VSI_CACHE_SIZE": "5000000",
}

RENDER_FORMATS = {"webp": "WEBP", "jpg": "JPEG", "png": "PNG"}

_EARTH_RADIUS_M = 6378137.0
_HALF_WORLD_M = math.pi * _EARTH_RADIUS_M


@dataclass(frozen=True, slots=True)
class TileAddress:
    ranking: Ranking
    z: int
    x: int
    y: int
    #: 256 or 512 (``@2x``)
    size: int
    fmt: str


_TILE_NAME = re.compile(r"^(?P<y>\d+)(?P<hidpi>@2x)?\.(?P<fmt>[a-z]+)$")


def _parse_tile(
    ranking: str, z: int, x: int, name: str, formats: tuple[str, ...]
) -> TileAddress:
    """Validate a tile address; any unsupported value is a 400.

    ``name`` is the last path segment, ``{y}[@2x].{fmt}``. Parsing it here
    rather than with separate path parameters keeps every rejection a 400 from
    one place, instead of FastAPI's 422 for some and route misses for others.
    """
    if ranking not in Ranking.__args__:
        raise HTTPException(
            400, f"unsupported ranking {ranking!r}; use one of {Ranking.__args__}"
        )
    m = _TILE_NAME.match(name)
    if not m:
        raise HTTPException(
            400, f"tile must be {{y}}.{{fmt}} or {{y}}@2x.{{fmt}}, got {name!r}"
        )
    fmt = m["fmt"]
    if fmt not in formats:
        raise HTTPException(400, f"unsupported format {fmt!r}; use one of {formats}")
    hidpi = m["hidpi"] is not None
    top = MAX_ZOOM_2X if hidpi else MAX_ZOOM
    if not MIN_ZOOM <= z <= top:
        raise HTTPException(400, f"zoom must be within {MIN_ZOOM}..{top}, got {z}")
    y = int(m["y"])
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        raise HTTPException(400, f"x and y must be within 0..{n - 1} at zoom {z}")
    return TileAddress(ranking, z, x, y, 512 if hidpi else 256, fmt)


def image_tile(ranking: str, z: int, x: int, name: str) -> TileAddress:
    return _parse_tile(ranking, z, x, name, ImageFormat.__args__)


def overlay_tile(ranking: str, z: int, x: int, name: str) -> TileAddress:
    return _parse_tile(ranking, z, x, name, OverlayFormat.__args__)


ImageTile = Annotated[TileAddress, Depends(image_tile)]
OverlayTile = Annotated[TileAddress, Depends(overlay_tile)]
AsOf = Annotated[
    date | None, Query(description="Show imagery acquired on or before this date")
]


async def candidates(
    conn: AsyncConnection, ranking: Ranking, z: int, x: int, y: int, as_of: date | None
) -> list[Sheet]:
    """Sheets that may show in a tile, in rank order.

    Published sheets (``processed_at IS NOT NULL``, whatever their ``status``: a
    sheet being reprocessed keeps serving its previous COG, D42) whose
    ``geom_footprint`` meets the tile, plus ``CANDIDATE_MARGIN_M``, and whose
    ``akt_data <= as_of`` (today when absent: applied always, so a future-dated
    acquisition can never show), ordered by ``rank``.

    Not capped: ``contributors`` walks the full ranked list in rank order (D47).
    The PoC's ``LIMIT 20`` plus a top-up by largest uncovered gain chose
    differently once the top 20 left gaps: it could put a lower-ranked sheet
    first in an overlap, but rendered fewer sheets on fragmented tiles.
    """
    query = """
        SELECT * FROM sheet
        WHERE processed_at IS NOT NULL
          AND akt_data <= %(as_of)s
          AND ST_Intersects(geom_footprint, ST_Transform(
                ST_Expand(ST_TileEnvelope(%(z)s::int, %(x)s::int, %(y)s::int),
                          %(margin)s::float8),
                4326))
    """
    params = {
        "z": z, "x": x, "y": y,
        "as_of": as_of or date.today(),
        "margin": CANDIDATE_MARGIN_M,
    }  # fmt: skip
    async with conn.cursor(row_factory=class_row(Sheet)) as cur:
        await cur.execute(query, params)
        rows = await cur.fetchall()
    return rank(rows, z, ranking)


def rank(rows: Sequence[Sheet], z: int, ranking: Ranking) -> list[Sheet]:
    """Order candidates for ``FirstMethod``, which takes the first to cover a pixel.

    In every ranking: **colour first** (RGB before B/W, so B/W fills only what no
    RGB covers), then **filled before partially-filled** (D25). Ties at the end
    break on **newer ``dt_pzgik``, then ``id``** (D27), so identical requests
    always get the same order, ETag and edge winner.

    ``latest``
        Newest ``akt_data`` first, then finest.
    ``sharpest``
        Finest first, then newest.
    ``balanced``
        Prefer sheets acquired within ``RECENCY_WINDOW_YEARS`` of the newest
        colour sheet here *and* fine enough to have real detail at ``z``
        (``zoom.band_limit``); then newest, then finest. A preference, never a
        filter: a hard resolution filter left ``as_of=2005`` blank above z18.

    Ported from the PoC tile server, which compared years; this compares
    ``akt_data``, so the resolution key can pick the sharper of two sheets
    flown on the same day.
    """

    def common(s: Sheet) -> tuple:
        return (s.kolor != "RGB", s.czy_ark_wypelniony is False)

    def tail(s: Sheet) -> tuple:
        return (-_ordinal(s.dt_pzgik), s.id)

    def finest(s: Sheet) -> float:
        return s.piksel if s.piksel is not None else math.inf

    if ranking == "latest":
        return sorted(
            rows, key=lambda s: (*common(s), -_ordinal(s.akt_data), finest(s), *tail(s))
        )
    if ranking == "sharpest":
        return sorted(
            rows, key=lambda s: (*common(s), finest(s), -_ordinal(s.akt_data), *tail(s))
        )

    # Against the newest *colour* sheet when there is one, so a stray recent B/W
    # sheet can't shrink the window and push every RGB sheet out of it.
    colour = [s for s in rows if s.kolor == "RGB"] or list(rows)
    dates = [s.akt_data for s in colour if s.akt_data is not None]
    cutoff = _years_before(max(dates), RECENCY_WINDOW_YEARS) if dates else None
    limit = zoom.band_limit(z)

    def preferred(s: Sheet) -> bool:
        recent = cutoff is not None and s.akt_data is not None and s.akt_data >= cutoff
        return recent and finest(s) < limit

    return sorted(
        rows,
        key=lambda s: (
            *common(s),
            not preferred(s),
            -_ordinal(s.akt_data),
            finest(s),
            *tail(s),
        ),
    )


def contributors(
    rows: list[Sheet], z: int, x: int, y: int, *, min_share: float, grow_m: float = 0.0
) -> list[tuple[Sheet, float]]:
    """Footprint walk mirroring ``FirstMethod``: each sheet with its share of the tile.

    Walk ``rows`` in order; a sheet's gain is its footprint inside the tile minus
    what earlier sheets already cover; stop once the tile is covered. No COG is
    read. A sheet whose gain is at or under ``min_share`` is left out but still
    counts as covering. Shares are of the tile's area, in Web Mercator.

    Two callers, two settings:

    * the **render list**: ``min_share`` of one pixel and ``grow_m=1.0`` (grow
      footprints by ~1 m), so a sheet whose footprint falls a few tenths of a
      metre short of its real pixels is still read and no specks go missing;
    * the **contributor list** in ``/point``: ``MIN_CONTRIBUTOR_SHARE``, no
      growing, so edge slivers are not reported as contributors.

    Ported from the PoC footprint benchmark's ``geometric_contributors``.
    """
    bounds = tile_bounds(z, x, y)
    tile_box = box(*bounds)
    tile_area = tile_box.area
    # One ground metre is 1/cos(lat) mercator metres; the tile's centre latitude
    # is close enough across one tile.
    grow = (
        grow_m / math.cos(math.radians(_lat((bounds[1] + bounds[3]) / 2)))
        if grow_m
        else 0.0
    )
    out: list[tuple[Sheet, float]] = []
    covered = None
    for sheet in rows:
        if sheet.geom_footprint is None:
            continue
        footprint = to_mercator(sheet.geom_footprint)
        if grow:
            # Clip before growing: only footprint within ``grow`` of the tile can
            # reach it, and buffering a whole many-part footprint took 3.2 s.
            footprint = footprint.intersection(
                tile_box.buffer(grow, join_style="mitre")
            )
            footprint = footprint.buffer(grow)
        part = footprint.intersection(tile_box)
        if part.is_empty:
            continue
        gain = part if covered is None else part.difference(covered)
        share = gain.area / tile_area
        if share > min_share:
            out.append((sheet, share))
        covered = part if covered is None else covered.union(part)
        if covered.area >= tile_area * (1 - 1e-6):
            break
    return out


def tile_etag(rows: list[Sheet]) -> str:
    """Weak ETag: ``W/"{RENDER_VERSION}-{sha256[:32]}"``.

    Hashes a render key (``RENDER_VERSION`` plus the GDAL and rio-tiler versions,
    so an upgrade that may change bytes invalidates) and the **ordered render
    list** from ``contributors`` as ``(id, processed_at)``: exactly the sheets
    handed to ``mosaic_reader``, so a new sheet that ranks below others already
    filling the tile doesn't invalidate it (D33). The walk reads no COG, so a 304
    still needs none; it cost 0.02-1 ms per tile in a microbenchmark. Order
    matters because the first sheet to cover a pixel wins. ``processed_at``
    changes exactly when a COG is replaced; ``updated_at`` must not be used,
    since any row write, e.g. a catalog sync, would invalidate every tile.

    Nothing from the URL goes in. An ETag is scoped to its URL, and ranking,
    size, format and z/x/y are all in the URL. Weak, because byte-identity across
    image rebuilds is not promised, and ``If-None-Match`` compares weakly anyway.
    """
    payload = {
        "render": [RENDER_VERSION, rasterio.__gdal_version__, rio_tiler.__version__],
        "sheets": [
            [s.id, s.processed_at.isoformat() if s.processed_at else None] for s in rows
        ],
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return f'W/"{RENDER_VERSION}-{digest[:32]}"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """``If-None-Match`` per RFC 9110: ``*``, or a comma-separated list compared
    weakly (``W/`` ignored). A 304 repeats ``ETag`` and ``Cache-Control``."""
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    ours = etag.removeprefix("W/")
    return any(
        tag.strip().removeprefix("W/") == ours for tag in if_none_match.split(",")
    )


def render_tile(paths: list[str], z: int, x: int, y: int, size: int, fmt: str) -> bytes:
    """Mosaic ``paths`` first-wins into one encoded tile; transparent if empty.

    Blocking: call it in a thread. ``chunk_size=1`` so ``FirstMethod``'s
    done-check fires after each sheet rather than after a whole batch.
    """
    image = None
    if paths:
        with rasterio.Env(**GDAL_ENV):
            try:
                image, _ = mosaic_reader(
                    paths, read_tile, x, y, z,
                    tilesize=size, pixel_selection=FirstMethod(), chunk_size=1, threads=1,
                )  # fmt: skip
            except EmptyMosaicError:
                image = None
    if image is None:
        # Zeros under the mask, not masked_all's uninitialised memory: JPEG has no
        # alpha, so whatever is under the mask is what it shows.
        image = ImageData(
            np.ma.masked_array(np.zeros((3, size, size), np.uint8), mask=True)
        )
    return image.render(img_format=RENDER_FORMATS[fmt], **img_profiles.get(fmt, {}))


def read_tile(asset: str, x: int, y: int, z: int, **kwargs) -> ImageData:
    """Read one tile with the best resampling it can afford.

    rio-tiler defaults to nearest, which aliases; the COGs' overviews are built
    with AVERAGE, so bilinear matches them. But bilinear costs ~25x on a tile
    that overhangs the sheet: rasterio serves that boundless read through a VRT
    whose resampling runs over far more pixels (measured: z14 edge tile 7 ms
    nearest, 49 ms bilinear; interior 2 ms either way). So bilinear inside the
    sheet, nearest where it overhangs. Ported from the PoC tile server.
    """
    with Reader(asset) as src:
        if "resampling_method" not in kwargs:
            kwargs["resampling_method"] = (
                "nearest" if needs_padding(src.dataset, z, x, y) else "bilinear"
            )
        return src.tile(x, y, z, **kwargs)


def needs_padding(dataset, z: int, x: int, y: int) -> bool:
    """Does tile ``z/x/y`` reach outside ``dataset`` (an EPSG:3857 COG)?"""
    window = windows.from_bounds(*tile_bounds(z, x, y), transform=dataset.transform)
    (row_start, row_stop), (col_start, col_stop) = window.toranges()
    return (
        min(col_start, row_start) < 0
        or col_stop > dataset.width
        or row_stop > dataset.height
    )


def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """``(minx, miny, maxx, maxy)`` of an XYZ tile in Web Mercator metres."""
    size = 2 * _HALF_WORLD_M / 2**z
    minx = -_HALF_WORLD_M + x * size
    maxy = _HALF_WORLD_M - y * size
    return (minx, maxy - size, minx + size, maxy)


def tile_containing(lon: float, lat: float, z: int) -> tuple[int, int]:
    """``(x, y)`` of the zoom-``z`` tile containing a lon/lat point."""
    n = 2**z
    mx, my = _mercator(np.array([[lon, lat]]))[0]
    x = int((mx + _HALF_WORLD_M) / (2 * _HALF_WORLD_M) * n)
    y = int((_HALF_WORLD_M - my) / (2 * _HALF_WORLD_M) * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def to_mercator(geom):
    """A lon/lat shapely geometry in Web Mercator metres."""
    return shapely.transform(geom, _mercator)


def _mercator(coords: np.ndarray) -> np.ndarray:
    lon = np.radians(coords[:, 0])
    lat = np.radians(coords[:, 1])
    return np.column_stack(
        [_EARTH_RADIUS_M * lon, _EARTH_RADIUS_M * np.log(np.tan(np.pi / 4 + lat / 2))]
    )


def _lat(mercator_y: float) -> float:
    return math.degrees(
        2 * math.atan(math.exp(mercator_y / _EARTH_RADIUS_M)) - math.pi / 2
    )


def _ordinal(d: date | None) -> int:
    return d.toordinal() if d is not None else 0


def _years_before(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year - years)
    except ValueError:  # 29 February
        return d.replace(year=d.year - years, day=28)


def _describe(sheet: Sheet) -> dict:
    return {
        "godlo": sheet.godlo,
        "source": str(sheet.source),
        "akt_data": sheet.akt_data.isoformat() if sheet.akt_data else None,
        "piksel": sheet.piksel,
        "kolor": sheet.kolor,
        "layer": sheet.layer,
        "url_do_pobrania": sheet.url_do_pobrania,
    }


@router.api_route("/tiles/{ranking}/{z}/{x}/{name}", methods=["GET", "HEAD"])
async def tile(
    request: Request,
    tile: ImageTile,
    settings: SettingsDep,
    conn: ConnDep,
    as_of: AsOf = None,
) -> Response:
    """One mosaicked tile, 256 px or 512 px (``@2x``), as WebP, JPEG or PNG.

    Every format is a fresh encode of the mosaic. WebP is the default
    everywhere; JPEG has no alpha, so gaps come out black, but it encodes about
    6x faster and JOSM decodes it without a plugin; PNG keeps alpha for JOSM at
    3.5x WebP's CPU and 10-15x its bytes. A tile with no imagery is a 200 with
    a transparent image (black for JPEG), carrying the same ETag scheme, so it
    invalidates when a later ingest fills the gap.
    """
    rows = await candidates(conn, tile.ranking, tile.z, tile.x, tile.y, as_of)
    walk = contributors(
        rows, tile.z, tile.x, tile.y,
        min_share=1 / (tile.size * tile.size), grow_m=RENDER_GROW_M,
    )  # fmt: skip
    render = [sheet for sheet, _ in walk][:MAX_RENDER_SHEETS]
    etag = tile_etag(render)
    headers = {"ETag": etag, "Cache-Control": CACHE_CONTROL}
    if etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    paths = [str(settings.data_dir / sheet.local_path) for sheet in render]
    body = await run_in_threadpool(
        render_tile, paths, tile.z, tile.x, tile.y, tile.size, tile.fmt
    )
    return Response(body, media_type=MEDIA_TYPES[tile.fmt], headers=headers)


@router.api_route("/tiles/{ranking}/tilejson.json", methods=["GET", "HEAD"])
async def tilejson(
    request: Request,
    response: Response,
    ranking: Ranking,
    format: ImageFormat = "webp",
    # An int checked below: a query string "512" does not validate as Literal[256, 512].
    tile_size: int = 256,
    as_of: AsOf = None,
) -> dict:
    """TileJSON 3.0.0 for one ranking, format and tile size.

    ``tiles`` is the template for that variant (``@2x`` when ``tile_size=512``,
    ``?as_of=`` carried through when given), ``minzoom`` is ``MIN_ZOOM``,
    ``maxzoom`` is ``MAX_ZOOM`` (or ``MAX_ZOOM_2X``), plus ``bounds`` (Poland) and
    ``attribution``. Unlike tile URLs it takes query parameters: it is fetched
    once per map, not per tile. ``Cache-Control: CACHE_CONTROL_TILEJSON``.
    """
    if tile_size not in (256, 512):
        raise HTTPException(400, f"tile_size must be 256 or 512, got {tile_size}")
    suffix = "@2x" if tile_size == 512 else ""
    url = f"{str(request.base_url).rstrip('/')}/tiles/{ranking}/{{z}}/{{x}}/{{y}}{suffix}.{format}"
    if as_of is not None:
        url += f"?as_of={as_of.isoformat()}"
    response.headers["Cache-Control"] = CACHE_CONTROL_TILEJSON
    return {
        "tilejson": "3.0.0",
        "name": f"ortopol {ranking}",
        "tiles": [url],
        "minzoom": MIN_ZOOM,
        "maxzoom": MAX_ZOOM_2X if tile_size == 512 else MAX_ZOOM,
        "bounds": list(BOUNDS),
        "attribution": ATTRIBUTION,
    }


@router.api_route("/overlay/{ranking}/{z}/{x}/{name}", methods=["GET", "HEAD"])
async def overlay(
    request: Request, tile: OverlayTile, conn: ConnDep, as_of: AsOf = None
) -> Response:
    """Acquisition dates of the sheets that win in this tile, as a transparent
    layer for JOSM and iD. PNG by default, since JOSM cannot decode WebP.

    Drawn from footprints alone, so it costs the same whatever the storage, and
    it agrees with ``/point`` by construction. Same zoom range and ETag scheme as
    the imagery. **What it draws is deferred** (D38): a region map (sheet
    outlines, date inside each part) or a per-tile list of dates.
    """
    raise NotImplementedError


@router.api_route("/point/{ranking}", methods=["GET", "HEAD"])
async def point(
    request: Request,
    ranking: Ranking,
    conn: ConnDep,
    lon: Annotated[float, Query(ge=-180, le=180)],
    lat: Annotated[float, Query(ge=-85.0511, le=85.0511)],
    z: Annotated[
        int, Query(ge=MIN_ZOOM, le=MAX_ZOOM, description="Map zoom, 256 px terms")
    ],
    as_of: AsOf = None,
) -> Response:
    """Which imagery is at a point, and which sheets make up its tile.

    ``z`` is needed because ``balanced`` ranks by zoom. Response::

        {"at_point": {godlo, source, akt_data, piksel, kolor, layer, url_do_pobrania} | null,
         "tile": {"z", "x", "y", "contributors": [{...same fields..., "share"}]}}

    ``at_point`` is the first ranked candidate whose footprint contains the
    point; ``contributors`` is ``contributors(min_share=MIN_CONTRIBUTOR_SHARE)``
    for the tile containing the point at ``z``. Both come from the database
    alone. The shape matches what iD's background metadata hook sends (map
    centre plus tile coordinates), so an iD provider can call it directly.
    The ETag covers the ranked candidates, the only input besides the URL.
    """
    x, y = tile_containing(lon, lat, z)
    rows = await candidates(conn, ranking, z, x, y, as_of)
    etag = tile_etag(rows)
    headers = {"ETag": etag, "Cache-Control": CACHE_CONTROL}
    if etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    at = next(
        (s for s in rows if s.geom_footprint is not None
         and shapely.contains_xy(s.geom_footprint, lon, lat)),
        None,
    )  # fmt: skip
    walk = contributors(rows, z, x, y, min_share=MIN_CONTRIBUTOR_SHARE)
    body = {
        "at_point": _describe(at) if at else None,
        "tile": {
            "z": z, "x": x, "y": y,
            "contributors": [{**_describe(s), "share": round(share, 4)} for s, share in walk],
        },
    }  # fmt: skip
    return Response(json.dumps(body), media_type="application/json", headers=headers)
