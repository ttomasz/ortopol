"""Zoom levels shared by conversion and serving (D9, D26).

The converter stores each sheet at ``target_zoom(piksel)``, and the ``balanced``
ranking prefers sheets finer than ``band_limit(z)``. Both derive from the same
band edges, which is the only reason the ranking's notion of "has real detail
at this zoom" matches what was actually stored. Ported from the
PoC's converter and tile server, where the two copies had to be kept identical
by hand.

Zooms are standard 256 px XYZ zooms (WebMercatorQuad).
"""

import math

#: Web Mercator ground resolution at zoom 0, metres per pixel at the equator.
Z0_RESOLUTION_M = 2 * math.pi * 6378137 / 256

#: Poland's southern limit. Zoom is derived at this one latitude, not per sheet,
#: which makes it a function of ``piksel`` alone: no sheet lands on either side of
#: a half-level depending on where it is, and serving can derive the same answer
#: from the catalog without the sheet's geometry. The south is the binding case,
#: since Web Mercator's ground resolution is coarsest there, so no sheet anywhere
#: is stored coarser than its source (D26).
LAT_REF = 48.978

#: Highest stored and served zoom (D9). Only 0.03 and 0.04 m sources (2,198
#: sheets) would want z22; they are stored at z21.
MAX_ZOOM = 21

#: Lowest zoom a sheet is stored at: a guard for hypothetical very coarse input
#: (a 1 km source would otherwise land at z7, below the overview floor). No
#: catalog value is anywhere near it: the coarsest, 1 m, is z17, and even 200 m
#: would be z10.
ZOOM_FLOOR = 10


def ground_resolution(zoom: int) -> float:
    """Metres per pixel at ``zoom``, measured at ``LAT_REF``."""
    return Z0_RESOLUTION_M / 2**zoom * math.cos(math.radians(LAT_REF))


def band_limit(zoom: int) -> float:
    """Coarsest source pixel size with real detail at ``zoom``.

    The upper edge of the band ``target_zoom`` maps to ``zoom``, i.e. the ground
    resolution of ``zoom - 1``: every sheet finer than this was stored at ``zoom``
    or deeper, so it has real pixels there rather than an upsample.
    """
    return ground_resolution(zoom - 1)


def target_zoom(piksel: float, max_zoom: int = MAX_ZOOM) -> int:
    """Storage zoom for a source of ``piksel`` metres: the smallest zoom at least
    as fine as the source, so nothing is stored coarser than it arrived.

        px <= 0.098  -> z21      px <= 0.784  -> z18
        px <= 0.196  -> z20      px <= 1.568  -> z17
        px <= 0.392  -> z19      coarser      -> z16 and down

    A closed form rather than a table, so a ``piksel`` value GUGiK adds later gets
    the right answer instead of a missing key. Rounding to *nearest* was the
    earlier rule, and it threw away about half the pixels of 155,855 northern
    0.25 m sheets (D26).
    """
    if piksel <= 0:
        raise ValueError(f"piksel must be positive, got {piksel}")
    natural = math.ceil(math.log2(ground_resolution(0) / piksel))
    return max(ZOOM_FLOOR, min(natural, max_zoom))
