"""The WFS client: GML parsing, filters, paging, retries and layer discovery.

``tests/data/wfs_page_*.xml`` are real GUGiK pages cut down to two members each,
byte for byte otherwise. Two checks ran outside the suite. Against the full
archive, ``parse_page`` agreed with ``example_data/xml_to_csv.py`` on every field
and bound of all 1,365,071 features. Live, on 2026-11-24: 50 layers discovered;
the 2025 ``hits`` count, CIR excluded, was 50,506 as measured before; the
combined CIR and ``dt_pzgik >=`` filter returned 341 features on the 2026 layer,
the same as the full sweep's own count.
"""

import asyncio
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import httpx2
import pytest
import shapely.wkt

from ortopol.catalog import wfs
from ortopol.db.models import Source

DATA = Path(__file__).parent / "data"
ORTO_2026 = wfs.WfsLayer(Source.ORTO, wfs.ORTO_SERVICE, "gugik:SkorowidzOrtofomapy2026", 2026)
TRUE_ORTO = wfs.WfsLayer(
    Source.TRUE_ORTO, wfs.TRUE_ORTO_SERVICE, "gugik:SkorowidzPrawdziwejOrtofomapy", None
)


def _page(name: str) -> bytes:
    return (DATA / name).read_bytes()


def test_parses_a_real_member() -> None:
    records = list(wfs.parse_page(_page("wfs_page_orto_2026.xml"), ORTO_2026))
    assert len(records) == 2
    r = records[0]
    assert (r.source, r.layer, r.godlo) == (Source.ORTO, ORTO_2026.typename, "7.124.14.01")
    assert r.url_do_pobrania == (
        "https://opendata.geoportal.gov.pl/ortofotomapa/84044/84044_1596627_7.124.14.01.tif"
    )
    assert (r.akt_rok, r.akt_data, r.dt_pzgik) == (2026, date(2026, 2, 27), date(2026, 6, 23))
    assert (r.piksel, r.kolor, r.zrodlo_danych) == (0.03, "RGB", "Zdj. cyfrowe")
    assert (r.uklad_xy, r.modul_archiwizacji) == ("PL-2000:S7", "1:2000")
    assert (r.nr_zglosz, r.czy_ark_wypelniony, r.wlk_pliku_mb) == ("DFT.7201.008.2026", True, 1049)


def test_geometry_is_swapped_to_lon_lat() -> None:
    r = next(wfs.parse_page(_page("wfs_page_orto_2026.xml"), ORTO_2026))
    # The posList starts "50.038543 20.218232": latitude first.
    assert r.geom_wkt.startswith("POLYGON((20.218232 50.038543, ")
    polygon = shapely.wkt.loads(r.geom_wkt)
    assert polygon.is_valid
    assert polygon.bounds == pytest.approx((20.218232, 50.029552, 20.240708, 50.038691))


def test_true_ortho_has_no_file_size() -> None:
    records = list(wfs.parse_page(_page("wfs_page_true_orto.xml"), TRUE_ORTO))
    assert [r.source for r in records] == [Source.TRUE_ORTO] * 2
    assert all(r.wlk_pliku_mb is None for r in records)
    assert records[0].godlo == "N-34-50-C-a-4-3-2"


def test_number_returned() -> None:
    assert wfs.number_returned(_page("wfs_page_orto_2026.xml")) == 2


def test_exception_report_is_an_error() -> None:
    raw = b'<ows:ExceptionReport xmlns:ows="http://www.opengis.net/ows/1.1"/>'
    with pytest.raises(wfs.WfsError, match="exception"):
        wfs.number_returned(raw)


def test_not_xml_is_an_error() -> None:
    with pytest.raises(wfs.WfsError, match="not XML"):
        wfs.number_returned(b"<html")


FES = "{http://www.opengis.net/fes/2.0}"


def test_filter_always_excludes_cir() -> None:
    root = ET.fromstring(wfs.build_filter(None))
    (clause,) = list(root)
    assert clause.tag == f"{FES}PropertyIsNotEqualTo"
    assert [c.text for c in clause] == ["kolor", "CIR"]


def test_filter_with_since_is_inclusive() -> None:
    root = ET.fromstring(wfs.build_filter(date(2026, 9, 19)))
    (both,) = list(root)
    assert both.tag == f"{FES}And"
    not_cir, newer = list(both)
    assert not_cir.tag == f"{FES}PropertyIsNotEqualTo"
    assert newer.tag == f"{FES}PropertyIsGreaterThanOrEqualTo"  # >=, D43
    assert [c.text for c in newer] == ["dt_pzgik", "2026-09-19"]


def _capabilities(*names: str) -> bytes:
    types = "".join(f"<wfs:FeatureType><wfs:Name>{n}</wfs:Name></wfs:FeatureType>" for n in names)
    return (
        '<wfs:WFS_Capabilities xmlns:wfs="http://www.opengis.net/wfs/2.0">'
        f"<wfs:FeatureTypeList>{types}</wfs:FeatureTypeList></wfs:WFS_Capabilities>"
    ).encode()


def _collection(n: int) -> bytes:
    return (
        f'<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0" '
        f'numberMatched="unknown" numberReturned="{n}"/>'
    ).encode()


def _with(handler, coro_fn):
    async def go():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            return await coro_fn(client)

    return asyncio.run(go())


def test_discover_layers_keeps_only_ortho_layers() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url).startswith(wfs.TRUE_ORTO_SERVICE):
            return httpx2.Response(200, content=_capabilities("gugik:SkorowidzPrawdziwejOrtofomapy"))
        return httpx2.Response(200, content=_capabilities(
            "gugik:SkorowidzOrtofomapy2026", "gugik:SkorowidzOrtofomapy1957",
            "gugik:SomethingElse",
        ))  # fmt: skip

    layers = _with(handler, wfs.discover_layers)
    assert [(layer.typename, layer.year) for layer in layers] == [
        ("gugik:SkorowidzOrtofomapy1957", 1957),
        ("gugik:SkorowidzOrtofomapy2026", 2026),
        ("gugik:SkorowidzPrawdziwejOrtofomapy", None),
    ]
    assert layers[-1].source is Source.TRUE_ORTO


def test_paging_is_sorted_filtered_and_stops_on_a_short_page() -> None:
    seen: list[httpx2.QueryParams] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params)
        start = int(request.url.params["STARTINDEX"])
        return httpx2.Response(200, content=_collection(3 if start < 6 else 1))

    async def collect(client):
        return [s async for s, _ in wfs.iter_pages(client, ORTO_2026, count=3,
                                                   since=date(2026, 9, 19))]  # fmt: skip

    assert _with(handler, collect) == [0, 3, 6]
    for params in seen:
        assert params["SORTBY"] == "url_do_pobrania"
        assert params["SRSNAME"] == "urn:ogc:def:crs:EPSG::4326"
        assert params["FILTER"] == wfs.build_filter(date(2026, 9, 19))
        assert params["TYPENAMES"] == ORTO_2026.typename


def test_count_features_uses_hits_and_the_same_filter() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.params["RESULTTYPE"] == "hits"
        assert request.url.params["FILTER"] == wfs.build_filter(None)
        return httpx2.Response(200, content=(
            b'<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0" '
            b'numberMatched="50506" numberReturned="0"/>'
        ))  # fmt: skip

    assert _with(handler, lambda c: wfs.count_features(c, ORTO_2026)) == 50506


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    waited: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(wfs.asyncio, "sleep", fake_sleep)
    return waited


def test_retries_5xx_and_429_with_backoff(sleeps: list[float]) -> None:
    answers = iter([
        httpx2.Response(503),
        httpx2.Response(429, headers={"Retry-After": "7"}),
        httpx2.Response(200, content=_collection(0)),
    ])  # fmt: skip
    raw = _with(lambda r: next(answers), lambda c: wfs.fetch_page(c, ORTO_2026, start_index=0))
    assert wfs.number_returned(raw) == 0
    assert sleeps == [1.0, 7.0]  # exponential for the 503, Retry-After for the 429


def test_gives_up_after_max_tries(sleeps: list[float]) -> None:
    with pytest.raises(wfs.WfsError, match="gave up"):
        _with(lambda r: httpx2.Response(502), lambda c: wfs.fetch_page(c, ORTO_2026, start_index=0))
    assert len(sleeps) == wfs.MAX_TRIES - 1


def test_client_errors_are_not_retried(sleeps: list[float]) -> None:
    with pytest.raises(wfs.WfsError, match="HTTP 400"):
        _with(lambda r: httpx2.Response(400, text="bad filter"),
              lambda c: wfs.fetch_page(c, ORTO_2026, start_index=0))  # fmt: skip
    assert sleeps == []
