"""COG conversion: a real (small) conversion, creation options, the option guard,
and ``profile_version``."""

import math
from pathlib import Path

import numpy as np
import pytest
import rasterio
import rasterio.shutil
from rasterio._err import CPLE_OpenFailedError
from rasterio.transform import from_origin

from ortopol import zoom
from ortopol.config import Settings
from ortopol.processing import cog
from ortopol.processing.collar import write_collar_mask

#: EPSG:2180 near Warsaw.
ORIGIN = (636000.0, 487000.0)


def _source(path: Path, *, bands: int = 3, res: float = 0.25, size: int = 600) -> Path:
    data = np.random.default_rng(1).integers(40, 200, (bands, size, size), np.uint8)
    data[:, :, :60] = 0  # a black collar on the west edge
    with rasterio.open(
        path, "w", driver="GTiff", width=size, height=size, count=bands,
        dtype="uint8", crs="EPSG:2180", transform=from_origin(*ORIGIN, res, res),
    ) as ds:  # fmt: skip
        ds.write(data)
    return path


def test_converts_to_web_mercator_at_the_target_zoom(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.tif")
    write_collar_mask(src)
    z = zoom.target_zoom(0.25)
    dst = tmp_path / "out.tif"
    cog.to_cog(src, dst, Settings(), zoom_level=z)

    with rasterio.open(dst) as ds:
        assert ds.crs.to_epsg() == 3857
        assert ds.count == 4  # RGB + alpha
        assert math.isclose(ds.res[0], zoom.Z0_RESOLUTION_M / 2**z, rel_tol=1e-9)
        assert ds.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        assert ds.profile["compress"].lower() == "webp"
        alpha = ds.read(4)
        assert (alpha == 0).any() and (alpha == 255).any()  # collar went transparent
    assert not (tmp_path / "out.tif.partial").exists()


def test_overviews_reach_the_overview_floor(tmp_path: Path) -> None:
    # 0.25 m at z19 needs factors up to 2**(19 - 9) to reach z9; the driver stops
    # once a level is smaller than one block, so a small raster stops earlier.
    opts = cog.creation_options(Settings(), 19)
    assert opts["OVERVIEW_COUNT"] == "10"
    assert opts["OVERVIEWS"] == "IGNORE_EXISTING"
    assert opts["ZOOM_LEVEL"] == "18"  # one less at BLOCKSIZE=512


def test_alpha_follows_the_setting() -> None:
    assert cog.creation_options(Settings(cog_add_alpha=False), 19)["ADD_ALPHA"] == "NO"


def test_ignored_creation_option_is_an_error(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.tif", size=64)
    with pytest.raises(cog.UnsupportedCreationOption, match="WEBP_LEVEL"):
        with cog._fail_on_ignored_options() as ignored:
            rasterio.shutil.copy(src, tmp_path / "x.tif", driver="COG", WEBP_LEVEL="85")
        if ignored:
            raise cog.UnsupportedCreationOption("; ".join(ignored))


def test_to_cog_cleans_up_on_failure(tmp_path: Path) -> None:
    bad = tmp_path / "not-a-tiff.tif"
    bad.write_bytes(b"<html></html>")
    dst = tmp_path / "out.tif"
    with pytest.raises(CPLE_OpenFailedError):
        cog.to_cog(bad, dst, Settings(), zoom_level=19)
    assert not dst.exists() and not (tmp_path / "out.tif.partial").exists()


def test_profile_version_is_stable_and_tracks_settings() -> None:
    base = cog.profile_version(Settings())
    assert base == cog.profile_version(Settings())
    assert base.startswith("p-") and len(base) == 14
    assert cog.profile_version(Settings(cog_webp_level=90)) != base
    assert cog.profile_version(Settings(cog_add_alpha=False)) != base
    # Not a per-sheet value: the zoom varies by sheet and must not change it.
    assert "ZOOM_LEVEL" not in base


# --- validate_cog -----------------------------------------------------------------


@pytest.fixture(scope="module")
def converted(tmp_path_factory) -> tuple[Path, int]:
    tmp = tmp_path_factory.mktemp("cog")
    src = _source(tmp / "src.tif", size=1200)
    write_collar_mask(src)
    z = zoom.target_zoom(0.25)
    dst = tmp / "out.tif"
    cog.to_cog(src, dst, Settings(), zoom_level=z)
    return dst, z


def test_a_fresh_conversion_validates(converted) -> None:
    path, z = converted
    assert cog.validate_cog(path, Settings(), zoom_level=z) == []


def test_validation_compares_against_the_profile(converted) -> None:
    path, z = converted
    pixel, overviews = cog.validate_cog(path, Settings(), zoom_level=z + 1)
    assert pixel.startswith("pixel size") and overviews.startswith(f"{z - 9} overviews")
    (problem,) = cog.validate_cog(path, Settings(cog_add_alpha=False), zoom_level=z)
    assert problem == "bands are red, green, blue, alpha, not red, green, blue"


def test_a_plain_geotiff_is_not_a_cog(tmp_path: Path) -> None:
    src = _source(tmp_path / "src.tif", size=1200)
    problems = cog.validate_cog(src, Settings(), zoom_level=19)
    assert "no LAYOUT=COG: not written by the COG driver" in problems
    assert any(p.startswith("CRS is EPSG:2180") for p in problems)
    assert any(p.startswith("compression") for p in problems)


def test_a_truncated_cog_fails_on_its_last_block(converted, tmp_path: Path) -> None:
    path, z = converted
    cut = tmp_path / "cut.tif"
    data = path.read_bytes()
    cut.write_bytes(data[: len(data) - 1000])
    (problem,) = cog.validate_cog(cut, Settings(), zoom_level=z)
    assert problem.startswith("last block doesn't decode")
