"""Valid-data footprints: shape, CRS handling, the empty case and the read factor.

Agreement with the PoC is checked on real COGs outside the suite (all 67 PoC
sheets came out identical to the PoC footprint benchmark's ``1m`` variant). These
tests cover what that sample can't: every PoC sheet sits at ~52.2°N, and none is
empty.
"""

import math
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from rasterio.warp import transform as warp_transform
from shapely.geometry import MultiPolygon

from ortopol.processing.footprint import GROUND_PIXEL_M, extract, read_factor

Z = {17: 1.194328566955879, 18: 0.5971642834779395, 19: 0.29858214173896974,
     20: 0.14929107086948487, 21: 0.07464553543474244}  # fmt: skip

#: Web-mercator y of 52.2°N, near the PoC bbox.
Y_52 = 6378137 * math.log(math.tan(math.pi / 4 + math.radians(52.2) / 2))
X_21 = 6378137 * math.radians(21.0)


def _write(
    path: Path, alpha: np.ndarray, *, res: float, crs: str = "EPSG:3857"
) -> Path:
    h, w = alpha.shape
    with rasterio.open(
        path, "w", driver="GTiff", width=w, height=h, count=4, dtype="uint8",
        crs=crs, transform=from_origin(X_21, Y_52, res, res),
    ) as ds:  # fmt: skip
        ds.write(np.full((3, h, w), 128, np.uint8), [1, 2, 3])
        ds.write(alpha, 4)
    return path


@pytest.mark.parametrize(
    ("zoom", "lat", "factor"),
    [
        (17, 49.0, 1),  # coarser than 1 m already: read as is
        (17, 54.9, 1),
        (19, 49.0, 5),
        (19, 54.9, 5),
        (20, 49.0, 10),
        (20, 54.9, 11),
        (21, 49.0, 20),
        (21, 52.2, 21),
        (21, 54.9, 23),
    ],
)
def test_read_factor_uses_latitude(zoom: int, lat: float, factor: int) -> None:
    assert read_factor(Z[zoom], lat) == factor


@pytest.mark.parametrize("zoom", sorted(Z))
@pytest.mark.parametrize("lat", [49.0, 52.2, 54.9])
def test_read_is_at_or_under_target(zoom: int, lat: float) -> None:
    ground = Z[zoom] * math.cos(math.radians(lat))
    read = ground * read_factor(Z[zoom], lat)
    assert read <= max(GROUND_PIXEL_M, ground)
    if ground < GROUND_PIXEL_M:
        assert read > GROUND_PIXEL_M / 2


def test_rectangle_round_trips(tmp_path: Path) -> None:
    # z19 at 52.2°N reads at factor 5; edges on multiples of 5 survive exactly.
    alpha = np.zeros((400, 400), np.uint8)
    alpha[100:300, 50:350] = 255
    fp = extract(_write(tmp_path / "rect.tif", alpha, res=Z[19]))

    assert isinstance(fp, MultiPolygon)
    assert fp.is_valid and len(fp.geoms) == 1
    xs = [X_21 + 50 * Z[19], X_21 + 350 * Z[19]]
    ys = [Y_52 - 300 * Z[19], Y_52 - 100 * Z[19]]
    lons, lats = warp_transform("EPSG:3857", "EPSG:4326", xs, ys)
    assert fp.bounds == pytest.approx((lons[0], lats[0], lons[1], lats[1]), abs=1e-9)
    assert len(fp.geoms[0].exterior.coords) == 5


def test_disjoint_parts_stay_separate(tmp_path: Path) -> None:
    alpha = np.zeros((400, 400), np.uint8)
    alpha[0:100, 0:100] = 255
    alpha[200:400, 200:400] = 255
    fp = extract(_write(tmp_path / "two.tif", alpha, res=Z[19]))

    assert isinstance(fp, MultiPolygon) and fp.is_valid
    assert len(fp.geoms) == 2


def test_all_collar_sheet_is_none(tmp_path: Path) -> None:
    alpha = np.zeros((400, 400), np.uint8)
    assert extract(_write(tmp_path / "empty.tif", alpha, res=Z[19])) is None


def test_rejects_non_mercator(tmp_path: Path) -> None:
    alpha = np.full((10, 10), 255, np.uint8)
    path = _write(tmp_path / "2180.tif", alpha, res=1.0, crs="EPSG:2180")
    with pytest.raises(ValueError, match="EPSG:3857"):
        extract(path)
