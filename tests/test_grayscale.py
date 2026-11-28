"""Single-band expansion: three identical bands, georeferencing kept, 3-band untouched."""

from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import ColorInterp
from rasterio.transform import from_origin

from ortopol.processing.grayscale import expand_to_rgb


def _write(path: Path, bands: int, h: int = 70, w: int = 90) -> np.ndarray:
    data = np.random.default_rng(3).integers(0, 256, (bands, h, w), np.uint8)
    with rasterio.open(
        path, "w", driver="GTiff", width=w, height=h, count=bands, dtype="uint8",
        crs="ESRI:102173", transform=from_origin(500000, 600000, 0.5, 0.5),
    ) as ds:  # fmt: skip
        ds.write(data)
    return data


def test_single_band_becomes_three_identical_bands(tmp_path: Path) -> None:
    data = _write(tmp_path / "g.tif", 1)
    dst = tmp_path / "rgb.tif"
    assert expand_to_rgb(tmp_path / "g.tif", dst)
    with rasterio.open(dst) as out, rasterio.open(tmp_path / "g.tif") as src:
        assert out.count == 3
        for i in (1, 2, 3):
            np.testing.assert_array_equal(out.read(i), data[0])
        assert out.colorinterp == (ColorInterp.red, ColorInterp.green, ColorInterp.blue)
        assert out.crs == src.crs  # including the ESRI: code analogue sheets use
        assert out.transform == src.transform
        assert out.profile["compress"].lower() == "deflate"  # lossless intermediate


def test_multi_band_is_left_alone(tmp_path: Path) -> None:
    _write(tmp_path / "c.tif", 3)
    dst = tmp_path / "rgb.tif"
    assert not expand_to_rgb(tmp_path / "c.tif", dst)
    assert not dst.exists()


def test_progress_reaches_the_end(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("ortopol.processing.grayscale.STRIP_PIXELS", 90 * 16)
    _write(tmp_path / "g.tif", 1)
    calls: list[tuple[int, int]] = []
    expand_to_rgb(tmp_path / "g.tif", tmp_path / "rgb.tif",
                  progress=lambda d, t: calls.append((d, t)))  # fmt: skip
    assert calls == [(i, 5) for i in range(1, 6)]  # 70 rows in strips of 16
