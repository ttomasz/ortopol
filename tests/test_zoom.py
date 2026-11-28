"""Zoom assignment: every catalog ``piksel`` value, the band edges, the clamps."""

import pytest

from ortopol import zoom
from ortopol.api import tiles

#: Every distinct ``piksel`` in the catalog (example_data/sheets.csv) with the zoom
#: the PoC converter's ``target_zoom`` gave it.
CATALOG = {
    0.03: 21, 0.04: 21, 0.05: 21, 0.07: 21, 0.08: 21, 0.095: 21,
    0.1: 20, 0.15: 20,
    0.2: 19, 0.25: 19, 0.3: 19,
    0.4: 18, 0.5: 18, 0.6: 18, 0.65: 18, 0.75: 18,
    1.0: 17,
}  # fmt: skip


@pytest.mark.parametrize(("piksel", "expected"), sorted(CATALOG.items()))
def test_every_catalog_value(piksel: float, expected: int) -> None:
    assert zoom.target_zoom(piksel) == expected


@pytest.mark.parametrize("z", range(zoom.ZOOM_FLOOR + 1, zoom.MAX_ZOOM + 1))
def test_band_edges(z: int) -> None:
    edge = zoom.band_limit(z)
    assert zoom.target_zoom(edge * 0.999) == z
    assert zoom.target_zoom(edge * 1.001) == z - 1


@pytest.mark.parametrize("z", range(zoom.ZOOM_FLOOR, zoom.MAX_ZOOM + 1))
def test_never_stored_coarser_than_source(z: int) -> None:
    # Any source finer than z's band edge is stored at z or deeper, so the stored
    # pixel is at least as fine as the source, at the reference latitude.
    piksel = zoom.band_limit(z) * 0.999
    assert zoom.ground_resolution(zoom.target_zoom(piksel)) <= piksel


def test_clamps() -> None:
    assert zoom.target_zoom(0.01) == zoom.MAX_ZOOM
    assert zoom.target_zoom(0.01, max_zoom=22) == 22
    assert zoom.target_zoom(20.0) == 13  # coarse, but above the floor
    assert zoom.target_zoom(1000.0) == zoom.ZOOM_FLOOR  # would be z7


@pytest.mark.parametrize("bad", [0.0, -0.25])
def test_rejects_non_positive(bad: float) -> None:
    with pytest.raises(ValueError):
        zoom.target_zoom(bad)


def test_api_serves_the_zoom_the_converter_stores() -> None:
    assert tiles.MAX_ZOOM == zoom.MAX_ZOOM
