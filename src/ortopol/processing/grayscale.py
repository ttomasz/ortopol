"""Single-band sources to 3-band, before masking and conversion (Ingest step 3).

Band count varies within B/W: the 1957 and 2001 sheets store grey as three
identical bands, the 2003 ones are true single-band. One band plus
``ADD_ALPHA`` is two bands, and the WebP driver refuses that ("WEBP driver
doesn't support 2 bands. Must be 3 (RGB) or 4 (RGBA) bands"). Duplicating the
band keeps one encoder and one output shape across the archive, so the tile
server never special-cases band count, and WebP spends little on flat chroma.

Ported from the PoC converter's ``expand_to_rgb``. Verified there end to end: a
1-band 2003 sheet converts to 4-band RGBA. Measured on a synthetic sheet at the
archive's largest size (43,907 x 47,440): 14 s, 622 MB peak.
"""

from collections.abc import Callable
from pathlib import Path

import rasterio
from rasterio.enums import ColorInterp
from rasterio.windows import Window

#: Pixels per strip read, so memory doesn't scale with the sheet.
STRIP_PIXELS = 2048 * 2048

#: GDAL block cache for this step, in MB; the 622 MB peak was measured with it.
GDAL_CACHEMAX_MB = 512


def expand_to_rgb(
    src: Path, dst: Path, *, progress: Callable[[int, int], None] | None = None
) -> bool:
    """Write a 3-band copy of a single-band ``src`` to ``dst``; False if not 1-band.

    The copy is DEFLATE, not WebP: it's an intermediate, and a lossy step here
    would be a second generation for nothing. Georeferencing and dtype are kept.
    ``progress(done, total)`` is called per strip, for the stuck rule.
    """
    with rasterio.Env(GDAL_CACHEMAX=GDAL_CACHEMAX_MB), rasterio.open(src) as source:
        if source.count != 1:
            return False
        profile = source.profile | {
            "count": 3,
            "driver": "GTiff",
            "compress": "DEFLATE",
            "tiled": True,
            "blockxsize": 512,
            "blockysize": 512,
            "BIGTIFF": "IF_SAFER",
        }
        profile.pop("photometric", None)
        rows_per_strip = max(1, STRIP_PIXELS // max(source.width, 1))
        tops = range(0, source.height, rows_per_strip)
        with rasterio.open(dst, "w", **profile) as out:
            for done, top in enumerate(tops, start=1):
                rows = min(rows_per_strip, source.height - top)
                window = Window(0, top, source.width, rows)
                band = source.read(1, window=window)
                for i in (1, 2, 3):
                    out.write(band, i, window=window)
                if progress:
                    progress(done, len(tops))
            out.colorinterp = [ColorInterp.red, ColorInterp.green, ColorInterp.blue]
    return True
