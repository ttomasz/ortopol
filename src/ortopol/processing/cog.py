"""GeoTIFF to Web-Mercator COG conversion (Ingest step 5).

Uses GDAL's COG driver via ``rasterio.shutil.copy`` rather than
``rio_cogeo.cog_translate``: roughly 2x faster on one CPU, lower peak memory, and
it adds the alpha band itself so no ``WarpedVRT`` workaround is needed (D20). See
docs/cogs_settings_investigation.md for the benchmark, and
docs/poc_bbox_results.md for the PoC this is ported from.
"""

import hashlib
import json
import logging
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import rasterio
import rasterio.errors
import rasterio.shutil
from rasterio.enums import ColorInterp
from rio_cogeo.cogeo import cog_validate

from ortopol import zoom
from ortopol.config import Settings
from ortopol.processing import collar

#: COG block size. ``TILING_SCHEME=GoogleMapsCompatible`` counts zoom levels of
#: its own 512 px grid at this size, hence the ``- 1`` in ``ZOOM_LEVEL`` below.
BLOCKSIZE = 512

#: Coarsest overview level, as a 256 px zoom (D28). Serving starts at z12 (D12);
#: the extra levels are what a z4-z11 pyramid (D37) would be built from.
OVERVIEW_MIN_ZOOM = 9

#: GDAL block cache for the conversion, in MB. The driver streams, so a bigger
#: cache buys little; the PoC's peak was 208 MB per worker with this.
GDAL_CACHEMAX_MB = 512

RGB = (ColorInterp.red, ColorInterp.green, ColorInterp.blue)


class UnsupportedCreationOption(RuntimeError):
    """GDAL ignored a creation option instead of failing."""


def creation_options(settings: Settings, zoom_level: int) -> dict[str, str]:
    """GDAL COG driver creation options for a sheet stored at ``zoom_level``.

    Two differ from docs/cogs_settings_investigation.md, which benchmarked
    ``rio_cogeo`` profiles (the GTiff driver), and both only surface against the
    COG driver:

    * **``QUALITY``, not ``WEBP_LEVEL``.** The COG driver doesn't know
      ``WEBP_LEVEL``. GDAL only warns, so you silently get quality 75; ``to_cog``
      turns that warning into an error.
    * **``ZOOM_LEVEL`` is one less than the XYZ zoom at ``BLOCKSIZE=512``.**
      Measured: ``BLOCKSIZE=512`` with ``ZOOM_LEVEL=20`` gives 0.0746 m/px, z21.

    ``OVERVIEW_COUNT`` only takes effect with ``OVERVIEWS=IGNORE_EXISTING``. Left
    at ``AUTO``, the driver reuses the source's overviews and stops once a level
    would be smaller than a block, leaving the coarsest at z13/z14 (D28).
    ``BIGTIFF=IF_SAFER`` is mandatory: the driver can't predict the size of its
    reprojected temp file and otherwise writes a classic TIFF that dies at 4 GB.
    ``OVERVIEW_QUALITY`` is left unset on purpose: overviews inherit ``QUALITY``.
    """
    return {
        "COMPRESS": "WEBP",
        "QUALITY": str(settings.cog_webp_level),
        "BLOCKSIZE": str(BLOCKSIZE),
        "BIGTIFF": "IF_SAFER",
        "TILING_SCHEME": "GoogleMapsCompatible",
        "ZOOM_LEVEL": str(zoom_level - 1),
        "WARP_RESAMPLING": "BILINEAR",
        "OVERVIEW_RESAMPLING": "AVERAGE",
        "OVERVIEW_COUNT": str(max(1, zoom_level - OVERVIEW_MIN_ZOOM)),
        "OVERVIEWS": "IGNORE_EXISTING",
        "ADD_ALPHA": "YES" if settings.cog_add_alpha else "NO",
        "NUM_THREADS": "1",
    }


def profile_version(settings: Settings) -> str:
    """Identifier for everything that decides a COG's content, ``p-`` + 12 hex.

    Stored on every converted sheet; ``ortopol reprocess --stale-profile`` selects
    sheets whose value differs from the current one (D10). Covers the creation
    options (with the zoom as a placeholder, since it varies per sheet), the
    zoom rule's constants, and the collar and island thresholds. The GDAL
    version is left out on purpose: a routine upgrade would otherwise mark the
    whole archive stale.
    """
    template = creation_options(settings, zoom_level=0) | {"ZOOM_LEVEL": "<zoom-1>"}
    del template["OVERVIEW_COUNT"]  # derived from the zoom
    payload = {
        "creation_options": template,
        "overview_min_zoom": OVERVIEW_MIN_ZOOM,
        "zoom": [zoom.LAT_REF, zoom.MAX_ZOOM, zoom.ZOOM_FLOOR],
        "collar": [collar.DARK_MAX, collar.BRIGHT_MIN],
        "collar_islands": [
            collar.ISLAND_MAX_PX,
            collar.ISLAND_NEAR,
            collar.ISLAND_NEAR_SHARE,
        ],
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return f"p-{digest[:12]}"


def to_cog(src: Path, dst: Path, settings: Settings, *, zoom_level: int) -> None:
    """Convert ``src`` to a COG at ``dst``, writing ``dst`` only on success.

    Written to ``dst`` + ``.partial`` and renamed, so an interrupted conversion
    leaves nothing that looks finished. GDAL's temp files go next to ``dst``
    (``CPL_TMPDIR``), i.e. in the job's workdir. Single-threaded by design
    (``GDAL_NUM_THREADS=1``): parallelism comes from running more workers (D39).

    Raises ``UnsupportedCreationOption`` if GDAL warned that it ignored an
    option. A mistyped ``WEBP_LEVEL`` once went unnoticed exactly that way.
    """
    staging = dst.with_name(dst.name + ".partial")
    try:
        with (
            _fail_on_ignored_options() as ignored,
            rasterio.Env(
                GDAL_NUM_THREADS=1,
                GDAL_CACHEMAX=GDAL_CACHEMAX_MB,
                CPL_TMPDIR=str(dst.parent),
            ),
        ):
            rasterio.shutil.copy(
                src, staging, driver="COG", **creation_options(settings, zoom_level)
            )
        if ignored:
            raise UnsupportedCreationOption("; ".join(ignored))
        os.replace(staging, dst)
    finally:
        staging.unlink(missing_ok=True)


@contextmanager
def _fail_on_ignored_options() -> Iterator[list[str]]:
    """Collect GDAL's "does not support creation option" warnings.

    rasterio forwards GDAL warnings to the ``rasterio._env`` logger. They are
    collected rather than raised from the handler, since an exception thrown
    inside GDAL's error callback can't be relied on to propagate.
    """
    ignored: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            message = record.getMessage()
            if "does not support" in message and "option" in message:
                ignored.append(message)

    logger = logging.getLogger("rasterio._env")
    handler = Collect(level=logging.WARNING)
    logger.addHandler(handler)
    try:
        yield ignored
    finally:
        logger.removeHandler(handler)


#: Web Mercator's half-circumference: the GoogleMapsCompatible grid's origin.
_MERCATOR_ORIGIN_M = math.pi * 6378137.0


def validate_cog(path: Path, settings: Settings, *, zoom_level: int) -> list[str]:
    """Check a finished COG before it is published; return the problems found.

    Two kinds of check, both from headers plus one decoded block, so the cost
    doesn't grow with the sheet:

    * **structure**, rio-cogeo's ``cog_validate`` (the rasterio port of GDAL's
      ``validate_cloud_optimized_geotiff.py``): IFDs before data and in order,
      internal and sorted overviews, block offsets. Its warnings are ignored:
      the one it can give a tiled file, "no overviews", is covered below;
    * **our profile**, what ``creation_options`` asked for, so a GDAL upgrade or
      a changed default that silently produces something else stops at the
      first sheet instead of spreading across the archive: EPSG:3857, uint8,
      RGB plus alpha when ``cog_add_alpha``, WebP, 512 px blocks, the pixel
      size of ``zoom_level``, aligned to the tile grid, ``zoom_level - 9``
      overviews. Measured: the COG driver gives exactly that count, whatever
      the sheet's size, and rasterio reports the coarsest factor rounded, so
      the factors themselves aren't compared;
    * **the last block decodes.** Full resolution is written last, so this reads
      the end of the file.

    The WebP quality isn't checked: it isn't stored in the file.
    """
    problems: list[str] = []
    _, errors, _ = cog_validate(path, quiet=True)
    problems += errors
    with rasterio.open(path) as ds:
        if ds.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") != "COG":
            problems.append("no LAYOUT=COG: not written by the COG driver")
        if ds.crs is None or ds.crs.to_epsg() != 3857:
            problems.append(f"CRS is {ds.crs}, not EPSG:3857")
        if set(ds.dtypes) != {"uint8"}:
            problems.append(f"data types {sorted(set(ds.dtypes))}, not uint8")
        want = (RGB + (ColorInterp.alpha,)) if settings.cog_add_alpha else RGB
        if ds.colorinterp != want:
            names = ", ".join(c.name for c in ds.colorinterp)
            problems.append(f"bands are {names}, not {', '.join(c.name for c in want)}")
        if (ds.compression and ds.compression.value) != "WEBP":
            problems.append(f"compression {ds.compression}, not WEBP")
        if set(ds.block_shapes) != {(BLOCKSIZE, BLOCKSIZE)}:
            problems.append(f"blocks {sorted(set(ds.block_shapes))}, not {BLOCKSIZE}")
        res = zoom.Z0_RESOLUTION_M / 2**zoom_level
        if not (
            math.isclose(ds.res[0], res, rel_tol=1e-9)
            and math.isclose(ds.res[1], res, rel_tol=1e-9)
        ):
            problems.append(f"pixel size {ds.res}, not {res} m for z{zoom_level}")
        else:
            step = BLOCKSIZE * res
            for name, offset in (
                ("west", ds.transform.c + _MERCATOR_ORIGIN_M),
                ("north", _MERCATOR_ORIGIN_M - ds.transform.f),
            ):
                frac = (offset / step) % 1
                if min(frac, 1 - frac) > 1e-6:
                    problems.append(
                        f"{name} edge is off the tile grid by {frac:.6f} tiles"
                    )
        expected = max(1, zoom_level - OVERVIEW_MIN_ZOOM)
        if len(ds.overviews(1)) != expected:
            problems.append(
                f"{len(ds.overviews(1))} overviews, not {expected} (down to z{OVERVIEW_MIN_ZOOM})"
            )
        if not problems:
            h, w = ds.block_shapes[0]
            row, col = (ds.height - 1) // h, (ds.width - 1) // w
            try:
                ds.read(window=ds.block_window(1, row, col))
            except rasterio.errors.RasterioError as exc:
                problems.append(f"last block doesn't decode: {exc}")
    return problems
