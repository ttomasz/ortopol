"""Valid-data footprints for converted sheets.

Reprojected sheets carry transparent collars, so the index bbox over-selects
badly when answering a tile request. The real polygon comes from the alpha band
of the finished COG — see docs/titiler_notes.md.

Ported from the ``1m`` variant of the PoC footprint benchmark, which put
99.92-99.97% of pixels on the right sheet at z18-z21 (D34). The one change is the
latitude used to turn mercator metres into ground metres: the sheet's own, not
the PoC bbox's fixed 52.2°N.
"""

import math
from pathlib import Path

import numpy as np
import rasterio
import rasterio.features
import shapely
from rasterio.crs import CRS
from rasterio.warp import transform as warp_transform
from rasterio.warp import transform_geom
from shapely.geometry import MultiPolygon, Polygon, shape
from shapely.ops import unary_union

#: Parts smaller than this, in ground square metres, are dropped. The collar
#: mask's island pass should leave none; this keeps a stray speck from adding a
#: part to every tile walk that meets the sheet.
MIN_PART_M2 = 25.0

#: Ground pixel size, in metres, at which the alpha band is read (D34). Finer
#: outlines follow edges more closely and produce more edge slivers in tile
#: contributor lists: 0.3 m was worse than 1 m on that score in the PoC.
GROUND_PIXEL_M = 1.0

WEB_MERCATOR = CRS.from_epsg(3857)


def read_factor(mercator_px_m: float, lat: float) -> int:
    """Decimation that brings a COG pixel up to ``GROUND_PIXEL_M`` or just under.

    A mercator metre is cos(lat) ground metres, so the same storage zoom gives a
    different factor across Poland: 10 at 49°N but 11 at 54.9°N for z20, and 20
    against 23 for z21. Rounding down keeps the read at or finer than 1 m.
    """
    ground_m = mercator_px_m * math.cos(math.radians(lat))
    return max(1, int(GROUND_PIXEL_M / ground_m))


def extract(path: Path, *, simplify_px: float = 1.0) -> MultiPolygon | None:
    """Valid-data polygon of ``path``, in EPSG:4326, or ``None`` if it has none.

    The alpha band is read at ``GROUND_PIXEL_M`` ground pixels or finer (an
    overview where one exists) and vectorised. ``None`` means every alpha value
    is 0: an all-collar sheet, which has nothing to publish and is ``skipped``.

    Simplified before storage: full-resolution mask boundaries carry thousands of
    vertices per sheet and make the GiST index far more expensive than it needs
    to be.

    ``simplify_px`` is in pixels of that reduced read, and simplification runs in
    the COG's own CRS (EPSG:3857) *before* reprojecting to 4326, as
    the PoC benchmark did. A tolerance in degrees would be anisotropic:
    0.0001° is ~6.8 m east-west but ~11 m north-south at 52°N. A 1 m ground pixel
    is ~1/cos(lat) mercator metres, about 1.6 m at 52°N, so the read factor comes
    from the sheet's own latitude.

    Parts under ``MIN_PART_M2`` are dropped before simplifying; if nothing
    is left the result is ``None``, as for an all-collar sheet.

    The 3857 -> 4326 step moves vertices only, and simplified edges are no
    longer axis-aligned, so a vertex lying on another part's edge can end up
    across it. Measured on a partial B/W scan whose 12,220 parts were valid in
    3857 and self-intersecting in 4326. An invalid result is repaired with
    ``make_valid`` and only its polygons are kept.
    """
    with rasterio.open(path) as ds:
        if ds.crs != WEB_MERCATOR:
            raise ValueError(f"{path}: expected an EPSG:3857 COG, got {ds.crs}")
        b = ds.bounds
        _, (lat,) = warp_transform(
            ds.crs, "EPSG:4326", [(b.left + b.right) / 2], [(b.bottom + b.top) / 2]
        )
        factor = read_factor(ds.transform.a, lat)
        out_h, out_w = max(1, ds.height // factor), max(1, ds.width // factor)
        alpha = ds.read(ds.count, out_shape=(out_h, out_w))
        transform = ds.transform @ rasterio.Affine.scale(
            ds.width / out_w, ds.height / out_h
        )
        crs = ds.crs

    # Alpha is binary at these overview levels (an alpha >= 128 threshold came
    # out byte-identical in the PoC), so any non-zero value is valid data.
    valid = (alpha > 0).astype(np.uint8)
    parts = [
        shape(geom)
        for geom, value in rasterio.features.shapes(
            valid, mask=valid.view(bool), transform=transform
        )
        if value == 1
    ]
    if not parts:
        return None
    # A mercator square metre is cos²(lat) ground square metres.
    min_area = MIN_PART_M2 / math.cos(math.radians(lat)) ** 2
    merged = unary_union(parts)
    kept = [p for p in getattr(merged, "geoms", [merged]) if p.area >= min_area]
    if not kept:
        return None
    merged = MultiPolygon(kept).simplify(
        simplify_px * abs(transform.a), preserve_topology=True
    )
    return to_wgs84(merged, crs)


def to_wgs84(geom, crs: CRS) -> MultiPolygon | None:
    """``geom`` reprojected to EPSG:4326, repaired if that made it invalid."""
    wgs84 = shape(transform_geom(crs, "EPSG:4326", geom.__geo_interface__))
    if not wgs84.is_valid:
        wgs84 = shapely.make_valid(wgs84)
    polygons = [
        p for p in shapely.get_parts(wgs84) if isinstance(p, Polygon) and not p.is_empty
    ]
    return MultiPolygon(polygons) if polygons else None
