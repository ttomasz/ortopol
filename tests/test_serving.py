"""Serving: ranking, the footprint walk, ETags, tile maths, and real tiles end to end.

The end-to-end tests build two real COGs with ``to_cog`` (a red 2020 sheet at
0.25 m, and a blue 2023 sheet at 0.5 m shifted half a sheet east), store them in
PostGIS with footprints from ``extract``, and request tiles through the API.
Which colour a tile comes out tells which sheet won.
"""

import math
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import morecantile
import numpy as np
import psycopg
import pytest
import rasterio
import shapely
from fastapi.testclient import TestClient
from rasterio.io import MemoryFile
from rasterio.transform import from_origin
from shapely.geometry import MultiPolygon, box

from ortopol.api import create_app, deps, tiles
from ortopol.config import Settings
from ortopol.db import geometry
from ortopol.db.migrate import migrate
from ortopol.db.models import Sheet, SheetStatus, Source
from ortopol.processing.cog import to_cog
from ortopol.processing.footprint import extract

TMS = morecantile.tms.get("WebMercatorQuad")
NOW = datetime(2026, 11, 24, tzinfo=timezone.utc)


def _sheet(id: int, **kw) -> Sheet:
    base = dict(
        id=id, source=Source.ORTO, layer="gugik:SkorowidzOrtofomapy2020", godlo=f"g{id}",
        url_do_pobrania=f"https://example.invalid/{id}.tif", akt_rok=2020,
        akt_data=date(2020, 5, 1), dt_pzgik=date(2020, 9, 1), piksel=0.25, kolor="RGB",
        zrodlo_danych=None, uklad_xy=None, modul_archiwizacji=None, nr_zglosz=None,
        czy_ark_wypelniony=True, wlk_pliku_mb=None, geom_index=box(0, 0, 1, 1),
        geom_footprint=None, status=SheetStatus.READY, attempts=1, last_error=None,
        next_attempt_at=None, claimed_by=None, local_path=f"/{id}.tif", output_bytes=1,
        profile_version="p-x", processed_at=NOW, first_seen_at=NOW, updated_at=NOW,
    )  # fmt: skip
    return Sheet(**(base | kw))


def _ids(rows) -> list[int]:
    return [s.id for s in rows]


# --- ranking -----------------------------------------------------------------


@pytest.mark.parametrize("ranking", ["latest", "sharpest", "balanced"])
def test_colour_then_filled_come_first_in_every_ranking(ranking: str) -> None:
    rows = [
        _sheet(1, kolor="B/W", akt_data=date(2024, 1, 1), piksel=0.05),
        _sheet(2, czy_ark_wypelniony=False, akt_data=date(2024, 1, 1), piksel=0.05),
        _sheet(3, akt_data=date(2010, 1, 1), piksel=0.75),
    ]
    assert _ids(tiles.rank(rows, 19, ranking)) == [3, 2, 1]


def test_latest_and_sharpest_disagree() -> None:
    new_coarse = _sheet(1, akt_data=date(2024, 6, 1), piksel=0.25)
    old_fine = _sheet(2, akt_data=date(2023, 6, 1), piksel=0.05)
    assert _ids(tiles.rank([old_fine, new_coarse], 21, "latest")) == [1, 2]
    assert _ids(tiles.rank([new_coarse, old_fine], 21, "sharpest")) == [2, 1]


def test_balanced_prefers_recent_and_fine_enough() -> None:
    # At z21 the band limit is ~0.098 m: 0.05 m qualifies, 0.25 m doesn't.
    newest_coarse = _sheet(1, akt_data=date(2024, 6, 1), piksel=0.25)
    recent_fine = _sheet(2, akt_data=date(2023, 9, 1), piksel=0.05)  # within 1 year
    old_fine = _sheet(3, akt_data=date(2020, 6, 1), piksel=0.05)  # outside the window
    rows = [old_fine, newest_coarse, recent_fine]
    assert _ids(tiles.rank(rows, 21, "balanced")) == [2, 1, 3]
    # At z18 (limit ~0.78 m) both recent sheets qualify, so newest wins.
    assert _ids(tiles.rank(rows, 18, "balanced")) == [1, 2, 3]


def test_balanced_window_is_measured_from_colour_sheets() -> None:
    bw_newest = _sheet(1, kolor="B/W", akt_data=date(2025, 1, 1), piksel=0.05)
    rgb = _sheet(2, akt_data=date(2022, 1, 1), piksel=0.25)
    rgb_older = _sheet(3, akt_data=date(2021, 6, 1), piksel=0.25)
    # Window is from 2022-01-01 (newest RGB), not 2025: both RGB sheets fall in it.
    ranked = tiles.rank([bw_newest, rgb_older, rgb], 19, "balanced")
    assert _ids(ranked) == [2, 3, 1]


def test_ties_break_on_newer_registration_then_id() -> None:
    a = _sheet(5, dt_pzgik=date(2021, 1, 1))
    b = _sheet(4, dt_pzgik=date(2022, 1, 1))  # registered later: likely the correction
    c = _sheet(3, dt_pzgik=date(2021, 1, 1))
    for ranking in ("latest", "sharpest", "balanced"):
        assert _ids(tiles.rank([a, b, c], 19, ranking)) == [4, 3, 5]


# --- footprint walk ----------------------------------------------------------


def _lonlat_box(z: int, x: int, y: int, *, left=0.0, right=1.0) -> MultiPolygon:
    """A footprint covering a horizontal fraction of a tile, in lon/lat."""
    b = TMS.bounds(morecantile.Tile(x, y, z))
    w = b.right - b.left
    return MultiPolygon([box(b.left + left * w, b.bottom, b.left + right * w, b.top)])


Z, X, Y = 18, 146275, 86343


def test_walk_gains_stop_when_covered() -> None:
    rows = [
        _sheet(1, geom_footprint=_lonlat_box(Z, X, Y, right=0.5)),
        _sheet(2, geom_footprint=_lonlat_box(Z, X, Y)),
        _sheet(3, geom_footprint=_lonlat_box(Z, X, Y)),  # never reached
    ]
    walk = tiles.contributors(rows, Z, X, Y, min_share=0.0)
    assert [(s.id, round(share, 3)) for s, share in walk] == [(1, 0.5), (2, 0.5)]


def test_sliver_is_left_out_but_counts_as_covering() -> None:
    rows = [
        _sheet(1, geom_footprint=_lonlat_box(Z, X, Y, right=0.002)),
        _sheet(2, geom_footprint=_lonlat_box(Z, X, Y)),
    ]
    walk = tiles.contributors(rows, Z, X, Y, min_share=tiles.MIN_CONTRIBUTOR_SHARE)
    assert [s.id for s, _ in walk] == [2]
    assert walk[0][1] == pytest.approx(0.998, abs=1e-3)


def test_growing_reaches_a_footprint_just_short_of_the_tile() -> None:
    # A footprint ending 0.3 m (ground) west of the tile: not a contributor
    # unless grown by 1 m.
    b = tiles.tile_bounds(Z, X, Y)
    lat = math.degrees(2 * math.atan(math.exp(b[1] / 6378137.0)) - math.pi / 2)
    gap = 0.3 / math.cos(math.radians(lat))
    west = shapely.transform(box(b[0] - 50, b[1], b[0] - gap, b[3]), _to_lonlat)
    rows = [_sheet(1, geom_footprint=MultiPolygon([west]))]
    assert tiles.contributors(rows, Z, X, Y, min_share=0.0) == []
    assert _ids(s for s, _ in tiles.contributors(rows, Z, X, Y, min_share=0.0, grow_m=1.0)) == [1]


def test_growing_clips_first_with_the_same_result() -> None:
    # Many small parts across and around the tile, as on a noisy partial scan.
    b = tiles.tile_bounds(Z, X, Y)
    size = b[2] - b[0]
    rng = np.random.default_rng(5)
    corners = rng.uniform(-0.5, 1.5, (400, 2)) * size + (b[0], b[1])
    parts = [box(x, y, x + size / 40, y + size / 40) for x, y in corners]
    fp = shapely.transform(shapely.unary_union(parts), _to_lonlat)
    fp = MultiPolygon(list(getattr(fp, "geoms", [fp])))
    rows = [_sheet(1, geom_footprint=fp), _sheet(2, geom_footprint=_lonlat_box(Z, X, Y))]
    walk = tiles.contributors(rows, Z, X, Y, min_share=0.0, grow_m=1.0)

    # The pre-clip computation: buffer the whole footprint, then cut the tile.
    grow = 1.0 / math.cos(math.radians(tiles._lat((b[1] + b[3]) / 2)))
    whole = tiles.to_mercator(fp).buffer(grow).intersection(box(*b))
    assert walk[0][0].id == 1
    assert walk[0][1] == pytest.approx(whole.area / box(*b).area, rel=1e-9)
    assert walk[1][1] == pytest.approx(1 - walk[0][1], rel=1e-9)


def _to_lonlat(coords: np.ndarray) -> np.ndarray:
    r = 6378137.0
    return np.column_stack([
        np.degrees(coords[:, 0] / r),
        np.degrees(2 * np.arctan(np.exp(coords[:, 1] / r)) - np.pi / 2),
    ])  # fmt: skip


# --- tile maths, ETags, padding ----------------------------------------------


@pytest.mark.parametrize(("z", "x", "y"), [(12, 2285, 1349), (18, 146275, 86343), (21, 1170210, 690690)])
def test_tile_bounds_match_morecantile(z: int, x: int, y: int) -> None:
    expected = TMS.xy_bounds(morecantile.Tile(x, y, z))
    assert tiles.tile_bounds(z, x, y) == pytest.approx(tuple(expected), abs=1e-6)


@pytest.mark.parametrize(("lon", "lat", "z"), [(20.88, 52.20, 19), (14.2, 49.1, 12), (24.1, 54.8, 21)])
def test_tile_containing_matches_morecantile(lon: float, lat: float, z: int) -> None:
    t = TMS.tile(lon, lat, z)
    assert tiles.tile_containing(lon, lat, z) == (t.x, t.y)


def test_etag_tracks_render_list_and_order() -> None:
    a, b = _sheet(1), _sheet(2)
    tag = tiles.tile_etag([a, b])
    assert tag.startswith(f'W/"{tiles.RENDER_VERSION}-') and tag == tiles.tile_etag([a, b])
    assert tiles.tile_etag([b, a]) != tag  # first to cover a pixel wins
    assert tiles.tile_etag([a, replace(b, processed_at=datetime(2027, 1, 1))]) != tag
    assert tiles.tile_etag([a, replace(b, updated_at=datetime(2027, 1, 1))]) == tag


@pytest.mark.parametrize(
    ("header", "matches"),
    [(None, False), ("*", True), ('W/"r1-abc"', True), ('"r1-abc"', True),
     ('"x", W/"r1-abc"', True), ('"r1-abd"', False)],
)  # fmt: skip
def test_if_none_match(header: str | None, matches: bool) -> None:
    assert tiles.etag_matches(header, 'W/"r1-abc"') is matches


class _Dataset:
    def __init__(self, z: int, x: int, y: int, tiles_wide: int) -> None:
        b = tiles.tile_bounds(z, x, y)
        res = (b[2] - b[0]) / 256
        self.transform = from_origin(b[0], b[3], res, res)
        self.width = self.height = 256 * tiles_wide


def test_padding_only_where_the_tile_overhangs() -> None:
    ds = _Dataset(18, 100, 100, tiles_wide=2)  # covers tiles (100..101, 100..101)
    assert not tiles.needs_padding(ds, 18, 100, 100)
    assert not tiles.needs_padding(ds, 18, 101, 101)
    assert tiles.needs_padding(ds, 18, 102, 100)
    assert not tiles.needs_padding(ds, 17, 50, 50)  # exactly the parent tile
    one = _Dataset(18, 100, 100, tiles_wide=1)
    assert tiles.needs_padding(one, 17, 50, 50)  # the parent is bigger than the sheet


# --- end to end ---------------------------------------------------------------

#: EPSG:2180 near Warsaw.
ORIGIN = (636000.0, 487000.0)


def _cog(tmp: Path, name: str, rgb: tuple[int, int, int], *, res: float, east: float) -> Path:
    size = round(500 / res)  # a 500 m sheet
    data = np.empty((3, size, size), np.uint8)
    for band, value in enumerate(rgb):
        data[band] = value
    src = tmp / f"{name}.src.tif"
    with rasterio.open(
        src, "w", driver="GTiff", width=size, height=size, count=3, dtype="uint8",
        crs="EPSG:2180", transform=from_origin(ORIGIN[0] + east, ORIGIN[1], res, res),
    ) as ds:  # fmt: skip
        ds.write(data)
    from ortopol import zoom

    dst = tmp / f"{name}.tif"
    to_cog(src, dst, Settings(), zoom_level=zoom.target_zoom(res))
    return dst


@pytest.fixture(scope="module")
def cogs(tmp_path_factory) -> dict[str, Path]:
    tmp = tmp_path_factory.mktemp("cogs")
    return {
        "red": _cog(tmp, "red", (200, 30, 30), res=0.25, east=0.0),
        "blue": _cog(tmp, "blue", (30, 30, 200), res=0.5, east=250.0),
    }


@pytest.fixture
def served(connect_in_schema, cogs, database_url):
    conn = connect_in_schema()
    migrate(conn)
    geometry.register(conn)
    schema = conn.execute("SELECT current_schema()").fetchone()[0]
    rows = {
        "red": dict(akt=date(2020, 5, 1), piksel=0.25, path=cogs["red"]),
        "blue": dict(akt=date(2023, 5, 1), piksel=0.5, path=cogs["blue"]),
    }
    footprints = {}
    for name, r in rows.items():
        fp = extract(r["path"])
        footprints[name] = fp
        conn.execute(
            """INSERT INTO sheet (source, layer, godlo, url_do_pobrania, akt_rok, akt_data,
                 dt_pzgik, piksel, kolor, czy_ark_wypelniony, geom_index, status,
                 local_path, output_bytes, geom_footprint, profile_version, processed_at)
               VALUES ('orto', 'l', %s, %s, %s, %s, %s, %s, 'RGB', true,
                 ST_GeomFromWKB(%s, 4326), 'ready', %s, 1, ST_GeomFromWKB(%s, 4326),
                 'p-x', now())""",
            (name, f"https://example.invalid/{name}.tif", r["akt"].year, r["akt"],
             r["akt"], r["piksel"], shapely.to_wkb(fp.geoms[0].envelope), str(r["path"]),
             shapely.to_wkb(fp)),
        )  # fmt: skip

    async def conn_dep():
        aconn = await psycopg.AsyncConnection.connect(
            database_url, autocommit=True, options=f"-c search_path={schema},public"
        )
        await geometry.register_async(aconn)
        try:
            yield aconn
        finally:
            await aconn.close()

    app = create_app()
    app.dependency_overrides[deps.get_conn] = conn_dep
    overlap = footprints["red"].intersection(footprints["blue"])
    only_red = footprints["red"].difference(footprints["blue"])
    return TestClient(app), overlap, only_red


def _tile_in(region, z: int) -> tuple[int, int]:
    c = region.representative_point()
    x, y = tiles.tile_containing(c.x, c.y, z)
    t = TMS.bounds(morecantile.Tile(x, y, z))
    assert region.contains(box(t.left, t.bottom, t.right, t.top)), "tile not inside region"
    return x, y


def _decode(body: bytes) -> tuple[np.ndarray, np.ndarray]:
    with MemoryFile(body) as mem, mem.open() as ds:
        data = ds.read()
    return data[:3], data[3] if data.shape[0] == 4 else np.full(data.shape[1:], 255)


def _winner(body: bytes) -> str:
    rgb, alpha = _decode(body)
    opaque = alpha > 0
    red, blue = rgb[0][opaque].mean(), rgb[2][opaque].mean()
    return "red" if red > blue else "blue"


def test_ranking_decides_the_overlap(served) -> None:
    client, overlap, _ = served
    x, y = _tile_in(overlap, 18)
    latest = client.get(f"/tiles/latest/18/{x}/{y}.webp")
    sharpest = client.get(f"/tiles/sharpest/18/{x}/{y}.webp")
    assert latest.status_code == sharpest.status_code == 200
    assert latest.headers["content-type"] == "image/webp"
    assert _winner(latest.content) == "blue"  # 2023 beats 2020
    assert _winner(sharpest.content) == "red"  # 0.25 m beats 0.5 m
    # as_of before 2023 leaves only the red sheet, whatever the ranking.
    past = client.get(f"/tiles/latest/18/{x}/{y}.webp?as_of=2021-01-01")
    assert _winner(past.content) == "red"


def test_tile_is_fully_opaque_inside_a_sheet(served) -> None:
    client, _, only_red = served
    x, y = _tile_in(only_red, 18)
    for fmt in ("webp", "png"):
        _, alpha = _decode(client.get(f"/tiles/latest/18/{x}/{y}.{fmt}").content)
        assert (alpha == 255).all()


def test_hidpi_tile_is_512(served) -> None:
    client, overlap, _ = served
    x, y = _tile_in(overlap, 18)
    rgb, _ = _decode(client.get(f"/tiles/latest/18/{x}/{y}@2x.png").content)
    assert rgb.shape[1:] == (512, 512)


def test_etag_and_304(served) -> None:
    client, overlap, _ = served
    x, y = _tile_in(overlap, 18)
    first = client.get(f"/tiles/latest/18/{x}/{y}.webp")
    etag = first.headers["etag"]
    assert first.headers["cache-control"] == tiles.CACHE_CONTROL
    again = client.get(f"/tiles/latest/18/{x}/{y}.webp", headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.headers["etag"] == etag and not again.content
    other = client.get(f"/tiles/sharpest/18/{x}/{y}.webp")
    assert other.headers["etag"] != etag  # a different render list


def test_empty_tile_is_a_transparent_200(served) -> None:
    client, _, _ = served
    x, y = tiles.tile_containing(18.0, 50.0, 18)  # nowhere near the sheets
    r = client.get(f"/tiles/latest/18/{x}/{y}.png")
    assert r.status_code == 200 and "etag" in r.headers
    _, alpha = _decode(r.content)
    assert (alpha == 0).all()
    rgb, _ = _decode(client.get(f"/tiles/latest/18/{x}/{y}.jpg").content)
    assert (rgb < 8).all()  # JPEG has no alpha: black


def test_jpeg_gaps_are_black(served) -> None:
    # A tile across the red sheet's west edge: half imagery, half nothing.
    client, _, only_red = served
    west = only_red.bounds[0]
    c = only_red.representative_point()
    x, y = tiles.tile_containing(west, c.y, 18)
    rgb, _ = _decode(client.get(f"/tiles/latest/18/{x}/{y}.jpg").content)
    _, alpha = _decode(client.get(f"/tiles/latest/18/{x}/{y}.png").content)
    gap, image = alpha == 0, alpha == 255
    assert gap.mean() > 0.1 and image.mean() > 0.1
    assert np.percentile(rgb[:, gap], 99) < 16  # JPEG ringing at the edge, else black
    assert rgb[0][image].mean() > 150  # and red where the sheet is


def test_point(served) -> None:
    client, overlap, only_red = served
    c = overlap.representative_point()
    body = client.get(f"/point/latest?lon={c.x}&lat={c.y}&z=18").json()
    assert body["at_point"]["godlo"] == "blue"
    assert body["tile"]["contributors"][0]["godlo"] == "blue"
    c = only_red.representative_point()
    body = client.get(f"/point/sharpest?lon={c.x}&lat={c.y}&z=18").json()
    assert body["at_point"]["godlo"] == "red"
    assert sum(item["share"] for item in body["tile"]["contributors"]) == pytest.approx(1, abs=0.01)
    nowhere = client.get("/point/latest?lon=18.0&lat=50.0&z=18").json()
    assert nowhere["at_point"] is None and nowhere["tile"]["contributors"] == []


def test_tilejson(served) -> None:
    client, _, _ = served
    r = client.get("/tiles/balanced/tilejson.json?format=png&tile_size=512&as_of=2015-01-01")
    body = r.json()
    assert r.headers["cache-control"] == tiles.CACHE_CONTROL_TILEJSON
    assert body["tiles"] == [
        "http://testserver/tiles/balanced/{z}/{x}/{y}@2x.png?as_of=2015-01-01"
    ]
    assert (body["minzoom"], body["maxzoom"]) == (tiles.MIN_ZOOM, tiles.MAX_ZOOM_2X)
