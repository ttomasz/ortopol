"""Collar masking: make a source sheet's unfilled border transparent (Ingest step 4).

GUGiK's sheets carry ``nodata`` unset and an all-valid mask, so the border
around the imagery is stored as ordinary pixels and would come through the COG
opaque. It has two causes: a sheet frame rotated inside its raster grid leaves
wedges along every edge (~5% of the 2001 sheets checked, all flagged
``czy_ark_wypelniony = TAK``), and a partially-filled sheet leaves large areas
unfilled (25% of a 2022 digital sheet, 71-96% of partial B/W scans). Digital
sheets fill with black and scanned ones with white, and nothing in the catalog
says which, so both are looked for.

A pixel is collar when it is **flat** (every band <= ``DARK_MAX``, or every band
>= ``BRIGHT_MIN``) and **edge-connected along a straight run**: flat all the way
from the left or right edge of its row, or from the top or bottom edge of its
column. Dark shadows, snow and bright roofs are flat too but don't reach an edge
along a line. Dark and bright runs are found separately and unioned.

The result goes to a ``.msk`` sidecar, which the COG driver turns into the alpha
band. The imagery itself is never written, so the source's JPEG blocks are not
re-encoded. That is why GDAL's ``nearblack``, which writes every line back, was
rejected (D46).

**Streamed.** The PoC's ``write_collar_mask`` held whole-sheet
boolean arrays and peaked at 23 GB on a sheet of the archive's largest size
(43,907 x 47,440). This version reads ``strip_rows`` rows at a time. Row runs
are local to a strip. Column runs carry one row of state: downward in pass 1,
which writes the mask, and upward in pass 2, which re-reads the source and
clears the mask wherever a bottom run reaches. Measured at that size: 457 MB
peak and 56 s with 512-row strips, 275 MB and 66 s with 256. The mask came out
pixel-identical to the PoC's there and on all five real sheets the PoC masked
(four 2001 at 0.75 m, one 2022 digital at 0.05 m), checked outside the suite.
"""

import os
from collections.abc import Callable
from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import MaskFlags
from rasterio.windows import Window

#: Every band at or below this is dark fill. GUGiK's unfilled areas are exactly 0,
#: and JPEG noise stays within a few levels of it.
DARK_MAX = 8

#: Every band at or above this is bright fill, for scanned analogue sheets.
BRIGHT_MIN = 250

#: Rows read at a time. 512 kept a full-size sheet at 457 MB peak.
STRIP_ROWS = 512

#: GDAL's block cache for this step, in MB. With GDAL's default of 5% of RAM,
#: dirty mask blocks alone took a full-size run to 2 GB on a 31 GB machine.
GDAL_CACHEMAX_MB = 256

Progress = Callable[[int, int], None]


def write_collar_mask(
    path: Path,
    *,
    strip_rows: int = STRIP_ROWS,
    progress: Progress | None = None,
) -> float:
    """Write ``path``'s collar to a ``.msk`` sidecar; return the fraction masked.

    A sheet with no collar gets no sidecar and returns 0.0. ``progress`` is
    called as ``progress(done, total)`` after each strip of either pass, so the
    child can report progress through a step that grows no file during pass 2.

    Raises ``ValueError`` if the source already has nodata, an alpha band or a
    mask: GUGiK's sheets have none, and merging with one is untested, so such a
    sheet should fail visibly rather than lose its existing mask.
    """
    with rasterio.open(path) as ds:
        height, width = ds.height, ds.width
        count = min(ds.count, 3)
        flags = ds.mask_flag_enums
    if any(f != [MaskFlags.all_valid] for f in flags):
        raise ValueError(f"{path}: source already has a mask ({flags}), not masking")

    strips = [
        (top, min(strip_rows, height - top)) for top in range(0, height, strip_rows)
    ]
    total = 2 * len(strips)
    done = 0
    masked = 0
    accumulate = np.logical_and.accumulate

    with (
        rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False, GDAL_CACHEMAX=GDAL_CACHEMAX_MB),
        rasterio.open(path, "r+") as ds,
    ):
        # Pass 1, top down: left and right runs, and runs from the top edge.
        from_top = [np.ones(width, bool), np.ones(width, bool)]
        for top, rows in strips:
            window = Window(0, top, width, rows)
            collar = np.zeros((rows, width), bool)
            for k, flat in enumerate(_flat(ds, window, count)):
                down = accumulate(flat, axis=0) & from_top[k]
                from_top[k] = down[-1].copy()
                collar |= down
                collar |= accumulate(flat, axis=1)
                collar |= accumulate(flat[:, ::-1], axis=1)[:, ::-1]
            ds.write_mask(np.where(collar, 0, 255).astype(np.uint8), window=window)
            done += 1
            if progress:
                progress(done, total)

        # Pass 2, bottom up: runs from the bottom edge, added to pass 1's mask.
        from_bottom = [np.ones(width, bool), np.ones(width, bool)]
        for top, rows in reversed(strips):
            window = Window(0, top, width, rows)
            up_any = np.zeros((rows, width), bool)
            for k, flat in enumerate(_flat(ds, window, count)):
                up = accumulate(flat[::-1], axis=0)[::-1] & from_bottom[k]
                from_bottom[k] = up[0].copy()
                up_any |= up
            mask = ds.read_masks(1, window=window)
            if up_any.any():
                mask[up_any] = 0
                ds.write_mask(mask, window=window)
            masked += int(np.count_nonzero(mask == 0))
            done += 1
            if progress:
                progress(done, total)

    fraction = masked / (height * width)
    if fraction == 0.0:
        os.remove(f"{path}.msk")
    return fraction


def _flat(
    ds: rasterio.io.DatasetWriter, window: Window, count: int
) -> tuple[np.ndarray, np.ndarray]:
    """``(dark, bright)`` for one strip: every band at the fill level."""
    strip = ds.read(indexes=list(range(1, count + 1)), window=window)
    return strip.max(axis=0) <= DARK_MAX, strip.min(axis=0) >= BRIGHT_MIN
