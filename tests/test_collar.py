"""Collar masking: agreement with the whole-array rule, what counts as collar, and I/O.

Agreement with the PoC on real sheets is checked outside the suite: the five
sheets the PoC masked, and a synthetic sheet at the archive's largest
size, all came out pixel-identical. Here, ``_reference`` restates the PoC's
whole-array rule and the streamed version must match it whatever the strip size,
including sizes that split a run across strips.
"""

from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from ortopol.processing.collar import BRIGHT_MIN, DARK_MAX, write_collar_mask


def _write(path: Path, data: np.ndarray, **extra) -> Path:
    """A GeoTIFF like GUGiK's: no nodata, no mask. ``data`` is (bands, h, w)."""
    bands, h, w = data.shape
    with rasterio.open(
        path, "w", driver="GTiff", width=w, height=h, count=bands, dtype="uint8",
        crs="EPSG:2180", transform=from_origin(500000, 600000, 0.25, 0.25), **extra,
    ) as ds:  # fmt: skip
        ds.write(data)
    return path


def _mask(path: Path) -> np.ndarray:
    """Collar pixels as True."""
    with rasterio.open(path) as ds:
        return ds.read_masks(1) == 0


def _reference(data: np.ndarray) -> np.ndarray:
    """The PoC's rule on whole arrays: flat and edge-connected along a straight run."""
    acc = np.logical_and.accumulate
    out = np.zeros(data.shape[1:], bool)
    for flat in (data.max(axis=0) <= DARK_MAX, data.min(axis=0) >= BRIGHT_MIN):
        out |= acc(flat, axis=1)
        out |= acc(flat[:, ::-1], axis=1)[:, ::-1]
        out |= acc(flat, axis=0)
        out |= acc(flat[::-1, :], axis=0)[::-1, :]
    return out


def _sheet(h: int = 60, w: int = 80, *, fill: int = 0) -> np.ndarray:
    """Grey imagery with a ragged collar on every side and features inside it."""
    rng = np.random.default_rng(7)
    data = rng.integers(40, 200, (3, h, w), dtype=np.uint8)
    for r in range(h):  # rotated-frame wedges: width varies along each edge
        data[:, r, : 2 + r % 5] = fill
        data[:, r, w - 1 - r % 4 :] = fill
    for c in range(w):
        data[:, : 1 + c % 3, c] = fill
        data[:, h - 1 - c % 6 :, c] = fill
    data[:, 20:30, 30:40] = 0  # a dark roof, not connected to an edge
    data[:, 35:45, 50:60] = 255  # snow, not connected to an edge
    data[:, 10, 20:40] = fill  # a flat line inside, reachable from no edge
    # Notches deeper than most strip sizes, so a run must carry across strips.
    data[:, : h // 2 + 5, 70] = fill  # from the top
    data[:, h // 2 - 5 :, 12] = fill  # from the bottom
    return data


@pytest.mark.parametrize("strip_rows", [1, 7, 16, 59, 60, 512])
@pytest.mark.parametrize("fill", [0, 255])
def test_matches_whole_array_rule_at_any_strip_size(
    tmp_path: Path, strip_rows: int, fill: int
) -> None:
    data = _sheet(fill=fill)
    path = _write(tmp_path / "s.tif", data)
    fraction = write_collar_mask(path, strip_rows=strip_rows)
    expected = _reference(data)
    np.testing.assert_array_equal(_mask(path), expected)
    assert fraction == pytest.approx(expected.mean())


def test_interior_dark_and_bright_areas_stay(tmp_path: Path) -> None:
    data = _sheet()
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path)
    collar = _mask(path)
    assert not collar[20:30, 30:40].any()  # dark roof
    assert not collar[35:45, 50:60].any()  # snow
    assert collar[:, 0].all() and collar[0, :].all()  # the frame edge itself


def test_black_and_white_collars_on_one_sheet(tmp_path: Path) -> None:
    data = np.full((3, 20, 30), 120, np.uint8)
    data[:, :, :5] = 0
    data[:, :, -5:] = 255
    path = _write(tmp_path / "s.tif", data)
    assert write_collar_mask(path) == pytest.approx(10 / 30)
    collar = _mask(path)
    assert collar[:, :5].all() and collar[:, -5:].all() and not collar[:, 5:-5].any()


@pytest.mark.parametrize(
    ("pixel", "is_collar"),
    [
        ((DARK_MAX, DARK_MAX, DARK_MAX), True),
        ((DARK_MAX, DARK_MAX, DARK_MAX + 1), False),  # every band must be dark
        ((BRIGHT_MIN, BRIGHT_MIN, BRIGHT_MIN), True),
        ((BRIGHT_MIN, BRIGHT_MIN, BRIGHT_MIN - 1), False),
        ((0, 0, 255), False),  # neither all dark nor all bright
    ],
)
def test_thresholds_apply_to_every_band(
    tmp_path: Path, pixel: tuple[int, int, int], is_collar: bool
) -> None:
    data = np.full((3, 10, 10), 120, np.uint8)
    data[:, :, 0] = np.array(pixel, np.uint8)[:, None]
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path)
    assert _mask(path)[:, 0].all() == is_collar


def test_imagery_is_not_rewritten(tmp_path: Path) -> None:
    # The reason for the sidecar over nearblack (D46): JPEG blocks stay untouched.
    data = _sheet()
    path = _write(tmp_path / "s.tif", data, compress="JPEG", tiled=True,
                  blockxsize=16, blockysize=16)  # fmt: skip
    before = path.read_bytes()
    write_collar_mask(path)
    assert path.read_bytes() == before
    assert Path(f"{path}.msk").exists()


def test_no_collar_leaves_no_sidecar(tmp_path: Path) -> None:
    path = _write(tmp_path / "s.tif", np.full((3, 30, 40), 120, np.uint8))
    assert write_collar_mask(path) == 0.0
    assert not Path(f"{path}.msk").exists()
    assert not _mask(path).any()


def test_all_collar_sheet(tmp_path: Path) -> None:
    path = _write(tmp_path / "s.tif", np.zeros((3, 30, 40), np.uint8))
    assert write_collar_mask(path) == 1.0
    assert _mask(path).all()


def test_single_band_source(tmp_path: Path) -> None:
    data = _sheet()[:1]
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path, strip_rows=16)
    np.testing.assert_array_equal(_mask(path), _reference(data))


@pytest.mark.parametrize("kind", ["nodata", "alpha"])
def test_refuses_a_source_that_already_has_a_mask(tmp_path: Path, kind: str) -> None:
    data = _sheet()
    if kind == "nodata":
        path = _write(tmp_path / "s.tif", data, nodata=0)
    else:
        rgba = np.concatenate([data, np.full((1, *data.shape[1:]), 255, np.uint8)])
        path = _write(tmp_path / "s.tif", rgba, photometric="RGB", alpha="YES")
    with pytest.raises(ValueError, match="already has a mask"):
        write_collar_mask(path)
    assert not Path(f"{path}.msk").exists()


def test_progress_covers_both_passes(tmp_path: Path) -> None:
    path = _write(tmp_path / "s.tif", _sheet(h=50))
    calls: list[tuple[int, int]] = []
    write_collar_mask(path, strip_rows=16, progress=lambda done, total: calls.append((done, total)))
    assert calls == [(i, 8) for i in range(1, 9)]  # 4 strips, two passes
