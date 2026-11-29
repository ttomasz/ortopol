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

**Islands.** Scanner and JPEG noise in the fill breaks the runs, and the rule
above then leaves specks of fill opaque, cut off from the imagery: 16,791 on
one partial B/W scan, mostly single pixels. They show as white or black dots
over whatever lies beneath, and each one becomes a footprint part. Pass 2 also
records each row's opaque runs, and a third pass joins them into 8-connected
areas and clears every area of at most ``ISLAND_MAX_PX`` pixels of which at
least ``ISLAND_NEAR_SHARE`` are within ``ISLAND_NEAR`` levels of a fill (every
band <= ``DARK_MAX + ISLAND_NEAR`` or >= ``BRIGHT_MIN - ISLAND_NEAR``). The
colour test keeps real imagery that happens to be small: the slivers left on
near-empty 2010 sheets are a few thousand pixels at values around 100.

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
peak and 56 s with 512-row strips, 275 MB and 66 s with 256; with the island
pass, 759 MB and 90 s (against 479 MB and 69 s for two passes on that
machine). A real 1,778 Mpx sheet peaked at 876 MB for its whole job, against
615 MB before the island pass. The mask came out pixel-identical to the PoC's there and on all five real sheets the PoC masked
(four 2001 at 0.75 m, one 2022 digital at 0.05 m), checked outside the suite.
"""

import os
import sys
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

#: Largest opaque island, in source pixels, that the third pass may clear. The
#: biggest fill island on the 24 scanned MVP sheets was 1,440 px, and the big
#: ones inspected were near-white lines along a sheet's edge. The smallest real
#: imagery area left on a near-empty sheet was 5,607 px.
ISLAND_MAX_PX = 4096

#: How far from a fill level an island pixel may be and still count as fill.
#: Every speck on M-34-87-B-d-1 was within 35 levels of white (>= 220).
ISLAND_NEAR = 32

#: Share of an island's pixels that must be near a fill for it to be cleared.
#: Fill islands came out 70-100% near; real imagery slivers 0-1%.
ISLAND_NEAR_SHARE = 0.5

#: Most opaque runs the island pass will hold, about 100 bytes each at its
#: peak. Real sheets had 10-23k (41-43 Mpx scans) and 63k (a synthetic digital
#: sheet at the archive's largest size). Uniform noise over a 2 Gpx white fill
#: gave 23.6M runs and a 4.9 GB peak; past this cap the pass is skipped, with a
#: line on stderr, and the sheet keeps its islands.
ISLAND_MAX_RUNS = 2_000_000

#: Rows read at a time. 512 kept a full-size sheet at 457 MB peak before the
#: island pass, 759 MB with it (876 MB for a whole job on a real 1,778 Mpx sheet).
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
    called as ``progress(done, total)`` after each strip of each of the three
    passes, so the child can report progress through a step that grows no file
    after pass 1.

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
    total = 3 * len(strips)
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
            high, low = _levels(ds, window, count)
            for k, flat in enumerate((high <= DARK_MAX, low >= BRIGHT_MIN)):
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
        # The mask is final here, so each row's opaque runs are recorded for
        # pass 3, with how many of their pixels are near a fill level.
        from_bottom = [np.ones(width, bool), np.ones(width, bool)]
        runs: list[np.ndarray] | None = []
        n_runs = 0
        for top, rows in reversed(strips):
            window = Window(0, top, width, rows)
            high, low = _levels(ds, window, count)
            up_any = np.zeros((rows, width), bool)
            for k, flat in enumerate((high <= DARK_MAX, low >= BRIGHT_MIN)):
                up = accumulate(flat[::-1], axis=0)[::-1] & from_bottom[k]
                from_bottom[k] = up[0].copy()
                up_any |= up
            mask = ds.read_masks(1, window=window)
            if up_any.any():
                mask[up_any] = 0
                ds.write_mask(mask, window=window)
            masked += int(np.count_nonzero(mask == 0))
            if runs is not None:
                near = (high <= DARK_MAX + ISLAND_NEAR) | (
                    low >= BRIGHT_MIN - ISLAND_NEAR
                )
                runs.append(_opaque_runs(mask != 0, near, top))
                n_runs += len(runs[-1])
                if n_runs > ISLAND_MAX_RUNS:
                    runs = None
                    print(
                        f"{path}: over {ISLAND_MAX_RUNS:,} opaque runs, "
                        "island pass skipped",
                        file=sys.stderr,
                        flush=True,
                    )
            done += 1
            if progress:
                progress(done, total)

        # Pass 3: clear the islands, in the strips that hold one.
        if runs is not None and 0 < masked < height * width:
            gone = _fill_islands(runs)
        else:
            gone = np.zeros((0, 3), np.int32)
        for top, rows in strips:
            sel = gone[(gone[:, 0] >= top) & (gone[:, 0] < top + rows)]
            if len(sel):
                window = Window(0, top, width, rows)
                mask = ds.read_masks(1, window=window)
                # +1 at each run's start, -1 at its end: runs don't overlap, so
                # the running sum is 1 inside a run and 0 elsewhere.
                paint = np.zeros((rows, width + 1), np.int8)
                np.add.at(paint, (sel[:, 0] - top, sel[:, 1]), 1)
                np.add.at(paint, (sel[:, 0] - top, sel[:, 2]), -1)
                mask[np.cumsum(paint, axis=1, dtype=np.int8)[:, :width] > 0] = 0
                ds.write_mask(mask, window=window)
            done += 1
            if progress:
                progress(done, total)
        masked += int((gone[:, 2] - gone[:, 1]).sum())

    fraction = masked / (height * width)
    if fraction == 0.0:
        os.remove(f"{path}.msk")
    return fraction


def _levels(
    ds: rasterio.io.DatasetWriter, window: Window, count: int
) -> tuple[np.ndarray, np.ndarray]:
    """``(highest, lowest)`` band value of each pixel in one strip."""
    strip = ds.read(indexes=list(range(1, count + 1)), window=window)
    return strip.max(axis=0), strip.min(axis=0)


def _opaque_runs(opaque: np.ndarray, near: np.ndarray, top: int) -> np.ndarray:
    """Each row's runs of opaque pixels as ``(row, start, end, near)``.

    ``end`` is exclusive, ``row`` is the sheet's row, and ``near`` counts the
    run's pixels within ``ISLAND_NEAR`` of a fill level.
    """
    width = opaque.shape[1]
    edges = np.diff(opaque.astype(np.int8), axis=1, prepend=0, append=0)
    r, start = np.nonzero(edges == 1)
    _, end = np.nonzero(edges == -1)  # row-major, so paired with the starts
    if r.size == 0:
        return np.zeros((0, 4), np.int32)
    flat = np.append(near.ravel(), False)  # reduceat can't take len() as an index
    bounds = np.empty(2 * r.size, np.int64)
    bounds[0::2] = r * width + start
    bounds[1::2] = r * width + end
    sums = np.add.reduceat(flat, bounds, dtype=np.int64)[0::2]
    return np.column_stack([r + top, start, end, sums]).astype(np.int32)


def _fill_islands(runs: list[np.ndarray]) -> np.ndarray:
    """The runs of every fill island, as ``(row, start, end)``.

    Joins runs into 8-connected areas: a run touches one on the row above when
    their spans overlap or meet at a corner. Union-find with min-label hooking
    and pointer jumping, vectorised. An area is a fill island when it has at
    most ``ISLAND_MAX_PX`` pixels and at least ``ISLAND_NEAR_SHARE`` of them
    are near a fill.
    """
    r = np.concatenate(runs)
    if len(r) == 0:
        return r[:, :3]
    r = r[np.lexsort((r[:, 1], r[:, 0]))]
    row, start, end, near = r.T
    n = len(r)
    # Runs on the row above that overlap each run, found by binary search on
    # keys that order runs by row, then column.
    stride = int(end.max()) + 2
    above = (row.astype(np.int64) - 1) * stride
    start_key = above + stride + start
    end_key = above + stride + end
    first = np.searchsorted(end_key, above + start, side="left")
    last = np.searchsorted(start_key, above + end, side="right")
    counts = np.maximum(last - first, 0)
    b = np.repeat(np.arange(n), counts)
    a = np.repeat(first, counts) + (
        np.arange(counts.sum()) - np.repeat(np.cumsum(counts) - counts, counts)
    )

    parent = np.arange(n)
    while True:
        pa, pb = parent[a], parent[b]
        differ = pa != pb
        if not differ.any():
            break
        np.minimum.at(parent, np.maximum(pa, pb)[differ], np.minimum(pa, pb)[differ])
        while True:  # point every run at its root
            grand = parent[parent]
            if np.array_equal(grand, parent):
                break
            parent = grand

    size = np.bincount(parent, weights=end - start, minlength=n)
    near_px = np.bincount(parent, weights=near, minlength=n)
    island = (size <= ISLAND_MAX_PX) & (near_px >= ISLAND_NEAR_SHARE * size)
    return r[island[parent]][:, :3]
