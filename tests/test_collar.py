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

from ortopol.processing.collar import (
    BRIGHT_MIN,
    DARK_MAX,
    ISLAND_MAX_PX,
    ISLAND_NEAR,
    ISLAND_NEAR_SHARE,
    write_collar_mask,
)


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


def _reference_with_islands(data: np.ndarray, max_px: int = ISLAND_MAX_PX) -> np.ndarray:
    """``_reference`` plus the island rule, by breadth-first search on the array."""
    collar = _reference(data)
    near = (data.max(axis=0) <= DARK_MAX + ISLAND_NEAR) | (
        data.min(axis=0) >= BRIGHT_MIN - ISLAND_NEAR
    )
    h, w = collar.shape
    seen = collar.copy()
    out = collar.copy()
    for r0 in range(h):
        for c0 in range(w):
            if seen[r0, c0]:
                continue
            seen[r0, c0] = True
            area, queue = [], [(r0, c0)]
            while queue:
                r, c = queue.pop()
                area.append((r, c))
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        rr, cc = r + dr, c + dc
                        if 0 <= rr < h and 0 <= cc < w and not seen[rr, cc]:
                            seen[rr, cc] = True
                            queue.append((rr, cc))
            rows, cols = np.array(area).T
            if len(area) <= max_px and near[rows, cols].sum() >= ISLAND_NEAR_SHARE * len(area):
                out[rows, cols] = True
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


def test_progress_covers_every_pass(tmp_path: Path) -> None:
    path = _write(tmp_path / "s.tif", _sheet(h=50))
    calls: list[tuple[int, int]] = []
    write_collar_mask(path, strip_rows=16, progress=lambda done, total: calls.append((done, total)))
    assert calls == [(i, 12) for i in range(1, 13)]  # 4 strips, three passes


def test_progress_ends_at_total_without_a_collar(tmp_path: Path) -> None:
    path = _write(tmp_path / "s.tif", np.full((3, 50, 40), 120, np.uint8))
    calls: list[tuple[int, int]] = []
    write_collar_mask(path, strip_rows=16, progress=lambda done, total: calls.append((done, total)))
    assert calls[-1] == (12, 12)


# --- islands: fill the runs couldn't reach -----------------------------------


def _noisy_fill(fill: int, h: int = 64, w: int = 96) -> np.ndarray:
    """Imagery on the left half, fill on the right with noise every few pixels
    that breaks every straight run into the fill's interior."""
    data = np.full((3, h, w), 120, np.uint8)
    data[:, :, w // 2 :] = fill
    noisy = 245 if fill == 255 else 20  # near the fill, but not flat
    data[:, 4 : h - 4 : 3, w // 2 + 4 : w - 4 : 3] = noisy
    return data


@pytest.mark.parametrize("fill", [0, 255])
@pytest.mark.parametrize("strip_rows", [5, 16, 512])
def test_fill_islands_are_cleared(tmp_path: Path, fill: int, strip_rows: int) -> None:
    data = _noisy_fill(fill)
    path = _write(tmp_path / "s.tif", data)
    run_rule = _reference(data)
    assert not run_rule[:, 48:].all()  # the runs alone leave specks
    fraction = write_collar_mask(path, strip_rows=strip_rows)
    collar = _mask(path)
    assert collar[:, 48:].all() and not collar[:, :48].any()
    assert fraction == pytest.approx(0.5)


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("strip_rows", [3, 16, 512])
def test_islands_match_whole_array_search(tmp_path: Path, seed: int, strip_rows: int) -> None:
    # Fill with noise at random levels, some near the fill and some not, and
    # imagery blobs of every size: islands of every shape, many spanning strips.
    rng = np.random.default_rng(seed)
    h, w = 70, 90
    data = np.full((3, h, w), 255, np.uint8)
    noise = rng.random((h, w)) < 0.15
    data[:, noise] = rng.choice([240, 200, 120], noise.sum())
    for _ in range(6):
        r, c, s = rng.integers(0, h), rng.integers(0, w), rng.integers(1, 12)
        data[:, r : r + s, c : c + 2 * s] = 110
    path = _write(tmp_path / "s.tif", data)
    fraction = write_collar_mask(path, strip_rows=strip_rows)
    expected = _reference_with_islands(data)
    assert not np.array_equal(expected, _reference(data))  # islands were cleared
    np.testing.assert_array_equal(_mask(path), expected)
    assert fraction == pytest.approx(expected.mean())


def test_small_imagery_island_stays(tmp_path: Path) -> None:
    data = np.full((3, 40, 40), 255, np.uint8)
    data[:, 10:20, 10:20] = 110  # e.g. a corner sliver cut off by the collar
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path)
    collar = _mask(path)
    assert not collar[10:20, 10:20].any()
    assert collar.sum() == 40 * 40 - 100


@pytest.mark.parametrize(("near_px", "cleared"), [(51, True), (49, False)])
def test_island_goes_when_half_or_more_is_near_fill(
    tmp_path: Path, near_px: int, cleared: bool
) -> None:
    data = np.full((3, 40, 40), 255, np.uint8)
    island = np.full(100, 110, np.uint8)
    island[:near_px] = BRIGHT_MIN - ISLAND_NEAR  # the loosest value still near
    data[:, 10:20, 10:20] = island.reshape(10, 10)
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path)
    assert _mask(path)[10:20, 10:20].all() == cleared


def test_large_near_fill_island_stays(tmp_path: Path) -> None:
    # Snow-white area bigger than ISLAND_MAX_PX, cut off by a collar all around.
    side = int(ISLAND_MAX_PX**0.5) + 2
    data = np.full((3, side + 4, side + 4), 255, np.uint8)
    data[:, 2:-2, 2:-2] = 240  # not flat, so the runs stop at it
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path)
    assert not _mask(path)[2:-2, 2:-2].any()


def test_island_touching_imagery_diagonally_is_not_an_island(tmp_path: Path) -> None:
    data = np.full((3, 30, 30), 255, np.uint8)
    data[:, 5:25, 5:15] = 110  # imagery
    data[:, 25, 15] = 245  # a near-fill pixel touching its corner
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path)
    assert not _mask(path)[25, 15]


def test_island_pass_is_skipped_past_the_run_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr("ortopol.processing.collar.ISLAND_MAX_RUNS", 10)
    data = _noisy_fill(255)
    path = _write(tmp_path / "s.tif", data)
    write_collar_mask(path)
    np.testing.assert_array_equal(_mask(path), _reference(data))  # islands kept
    assert "island pass skipped" in capsys.readouterr().err
