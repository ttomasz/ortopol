"""Client for the GUGiK "skorowidze" WFS services.

Quirks of the live service, verified against it — see docs/architecture.md:

* The ortho index is split into one layer *per year*, ``gugik:SkorowidzOrtofomapy{year}``,
  spanning 1957-2026. There is no combined layer; enumerate via GetCapabilities.
  True ortho is a single layer, ``gugik:SkorowidzPrawdziwejOrtofomapy``.
* ``Ortofomapy`` is GUGiK's own typo (no second ``t``) and appears in every layer
  name. The true-ortho *service path* is spelled correctly, the layer is not.
* ``numberMatched`` is usually the literal string ``unknown`` on GetFeature (1,349
  of the 1,399 archived pages; a count on the other 50), but is a real count
  when ``resultType=hits``. Paging therefore stops on ``numberReturned < count``,
  never on a running total.
* The data is regular: across all 1,365,071 archived features every geometry is
  a single 2D ``gml:Polygon`` with no interior rings, and the only field ever
  missing is ``wlk_pliku_mb``, on the 27,987 true-ortho sheets.
* Coordinates come back **latitude first**: the server answers ``SRSNAME=EPSG:4326``
  with ``urn:ogc:def:crs:EPSG::4326`` and ``lowerCorner`` of the form ``lat lon``.
* ``akt_data`` and ``dt_pzgik`` are wrapped in a ``gml:timePosition`` child.
* Only GML is offered; there is no GeoJSON output format.
"""

import asyncio
import re
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import date
from xml.sax.saxutils import escape

import httpx2

from ortopol.db.models import Source
from ortopol.httputil import USER_AGENT, retry_after

ORTO_SERVICE = "https://mapy.geoportal.gov.pl/wss/service/PZGIK/ORTO/WFS/Skorowidze"
TRUE_ORTO_SERVICE = (
    "https://mapy.geoportal.gov.pl/wss/service/PZGIK/ORTO/WFS"
    "/SkorowidzPrawdziwejOrtofotomapy"
)
PAGE_SIZE = 1000

#: Deep ``STARTINDEX`` pages are slow to answer (D43); the 2015 layer's full
#: sweep took 17 min.
READ_TIMEOUT_S = 300.0
#: Attempts per request on 429, 5xx or a transport error, with exponential
#: backoff (1, 2, 4 ... s) or ``Retry-After`` on a 429.
MAX_TRIES = 6

WFS = "{http://www.opengis.net/wfs/2.0}"
GML = "{http://www.opengis.net/gml/3.2}"
GUGIK = "{http://www.gugik.gov.pl}"

_ORTO_LAYER = re.compile(r"^gugik:SkorowidzOrtofomapy(\d{4})$")
_TRUE_ORTO_LAYER = "gugik:SkorowidzPrawdziwejOrtofomapy"


@dataclass(frozen=True, slots=True)
class WfsLayer:
    """One queryable layer, e.g. ``gugik:SkorowidzOrtofomapy2020``."""

    source: Source
    service_url: str
    typename: str
    year: int | None


@dataclass(frozen=True, slots=True)
class SheetRecord:
    """One parsed ``wfs:member``, before it reaches the database."""

    source: Source
    layer: str
    godlo: str
    url_do_pobrania: str
    akt_rok: int | None
    akt_data: date | None
    dt_pzgik: date | None
    piksel: float | None
    kolor: str | None
    zrodlo_danych: str | None
    uklad_xy: str | None
    modul_archiwizacji: str | None
    nr_zglosz: str | None
    czy_ark_wypelniony: bool | None
    wlk_pliku_mb: int | None
    geom_wkt: str


class WfsError(RuntimeError):
    """The WFS kept failing, or answered with something unparseable."""


def make_client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        timeout=httpx2.Timeout(60.0, read=READ_TIMEOUT_S),
        headers={"User-Agent": USER_AGENT},
    )


async def discover_layers(client: httpx2.AsyncClient) -> list[WfsLayer]:
    """GetCapabilities on both services, returning every ortho layer, oldest first.

    Ortho layers are matched by name and carry their year; the single true-ortho
    layer has none. Anything else a service advertises is ignored.
    """
    layers: list[WfsLayer] = []
    for source, url in (
        (Source.ORTO, ORTO_SERVICE),
        (Source.TRUE_ORTO, TRUE_ORTO_SERVICE),
    ):
        raw = await _get(
            client,
            url,
            {"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetCapabilities"},
        )
        for name in parse_capabilities(raw):
            if match := _ORTO_LAYER.match(name):
                if source is Source.ORTO:
                    layers.append(WfsLayer(source, url, name, int(match[1])))
            elif name == _TRUE_ORTO_LAYER and source is Source.TRUE_ORTO:
                layers.append(WfsLayer(source, url, name, None))
    return sorted(layers, key=lambda layer: (layer.source, layer.year or 0))


def parse_capabilities(raw: bytes) -> list[str]:
    """Every ``FeatureType/Name`` in a WFS 2.0 GetCapabilities document."""
    root = _parse(raw)
    return [
        (name.text or "").strip()
        for feature_type in root.iter(f"{WFS}FeatureType")
        for name in feature_type.findall(f"{WFS}Name")
    ]


async def count_features(client: httpx2.AsyncClient, layer: WfsLayer) -> int | None:
    """Exact feature count via ``resultType=hits``, with the same filter as paging.

    Cheap enough to call for every layer on every sync, and the only way to get a
    real total out of this service. Matched a full sorted sweep feature for
    feature on all 50 layers (D43). ``None`` if the server doesn't say.
    """
    raw = await _get(
        client,
        layer.service_url,
        _getfeature_params(layer)
        | {"RESULTTYPE": "hits", "FILTER": build_filter(None)},
    )
    matched = _parse(raw).get("numberMatched", "")
    return int(matched) if matched.isdigit() else None


async def fetch_page(
    client: httpx2.AsyncClient,
    layer: WfsLayer,
    *,
    start_index: int,
    count: int = PAGE_SIZE,
    since: date | None = None,
) -> bytes:
    """Fetch one raw GML page, unparsed.

    Returned verbatim; ``parse_page`` turns it into records.
    Always ``SORTBY=url_do_pobrania``: paging without a unique sort key drops
    and repeats features on layers over ~30k (see docs/poc_bbox_results.md).
    ``since`` filters on ``dt_pzgik`` for incremental syncs; CIR is always
    filtered out (``build_filter``).
    """
    params = _getfeature_params(layer) | {
        "COUNT": str(count),
        "STARTINDEX": str(start_index),
        "SORTBY": "url_do_pobrania",
        "SRSNAME": "urn:ogc:def:crs:EPSG::4326",
        "FILTER": build_filter(since),
    }
    return await _get(client, layer.service_url, params)


async def iter_pages(
    client: httpx2.AsyncClient,
    layer: WfsLayer,
    *,
    since: date | None = None,
    count: int = PAGE_SIZE,
) -> AsyncIterator[tuple[int, bytes]]:
    """Yield ``(start_index, raw_gml)`` until a short page ends the layer.

    Serial on purpose: one request at a time is what GUGiK gets from us.
    """
    start = 0
    while True:
        raw = await fetch_page(
            client, layer, start_index=start, count=count, since=since
        )
        yield start, raw
        if number_returned(raw) < count:
            return
        start += count


def build_filter(since: date | None) -> str:
    """OGC filter for every GetFeature and ``hits`` request.

    Always excludes CIR, ``fes:PropertyIsNotEqualTo`` on ``kolor`` (D24): on the
    2025 layer that leaves 50,506 of 88,648 features. With ``since``, also
    ``dt_pzgik >= since`` as ``fes:PropertyIsGreaterThanOrEqualTo``, inside a
    ``fes:And``. ``>=`` rather than ``>`` because ``dt_pzgik`` is a date: a sheet
    registered later on the watermark's own day would otherwise never be fetched,
    and the upsert makes re-fetching that day harmless (D43).

    tt_orto_wfs_bot nests ``LowerBoundary``/``UpperBoundary`` inside
    ``PropertyIsGreaterThan``; those are ``PropertyIsBetween`` children, so that
    filter is malformed and only works through server leniency.
    """
    not_cir = (
        "<fes:PropertyIsNotEqualTo><fes:ValueReference>kolor</fes:ValueReference>"
        "<fes:Literal>CIR</fes:Literal></fes:PropertyIsNotEqualTo>"
    )
    if since is None:
        body = not_cir
    else:
        newer = (
            "<fes:PropertyIsGreaterThanOrEqualTo>"
            "<fes:ValueReference>dt_pzgik</fes:ValueReference>"
            f"<fes:Literal>{escape(since.isoformat())}</fes:Literal>"
            "</fes:PropertyIsGreaterThanOrEqualTo>"
        )
        body = f"<fes:And>{not_cir}{newer}</fes:And>"
    return f'<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0">{body}</fes:Filter>'


def parse_page(raw: bytes, layer: WfsLayer) -> Iterator[SheetRecord]:
    """Parse one raw GML page into records.

    Coordinates are swapped to lon/lat for ``geom_wkt``. Empty or missing fields
    become ``None``; ``czy_ark_wypelniony`` is ``TAK``/``NIE``.
    """
    for member in _parse(raw).iter(f"{WFS}member"):
        feature = member[0]
        yield SheetRecord(
            source=layer.source,
            layer=layer.typename,
            godlo=_required(feature, "godlo"),
            url_do_pobrania=_required(feature, "url_do_pobrania"),
            akt_rok=_int(_text(feature, "akt_rok")),
            akt_data=_date(_text(feature, "akt_data")),
            dt_pzgik=_date(_text(feature, "dt_pzgik")),
            piksel=_float(_text(feature, "piksel")),
            kolor=_text(feature, "kolor"),
            zrodlo_danych=_text(feature, "zrodlo_danych"),
            uklad_xy=_text(feature, "uklad_xy"),
            modul_archiwizacji=_text(feature, "modul_archiwizacji"),
            nr_zglosz=_text(feature, "nr_zglosz"),
            czy_ark_wypelniony={"TAK": True, "NIE": False}.get(
                _text(feature, "czy_ark_wypelniony") or ""
            ),
            wlk_pliku_mb=_int(_text(feature, "wlk_pliku_mb")),
            geom_wkt=_polygon_wkt(feature),
        )


def number_returned(raw: bytes) -> int:
    """``numberReturned`` off the FeatureCollection root."""
    value = _parse(raw).get("numberReturned", "")
    if not value.isdigit():
        raise WfsError(f"no numberReturned on the response root: {value!r}")
    return int(value)


async def _get(client: httpx2.AsyncClient, url: str, params: dict[str, str]) -> bytes:
    """GET with retries on 429, 5xx and transport errors; raise on anything else."""
    for attempt in range(MAX_TRIES):
        wait = 2.0**attempt
        try:
            response = await client.get(url, params=params)
        except httpx2.TransportError as exc:
            error: str = f"{type(exc).__name__}: {exc}"
        else:
            if response.status_code == 200:
                return response.content
            error = f"HTTP {response.status_code}"
            if response.status_code == 429:
                wait = retry_after(response.headers)
            elif response.status_code < 500:
                raise WfsError(f"{url}: {error}: {response.text[:200]}")
        if attempt + 1 < MAX_TRIES:
            await asyncio.sleep(wait)
    raise WfsError(f"{url}: gave up after {MAX_TRIES} tries, last {error}")


def _getfeature_params(layer: WfsLayer) -> dict[str, str]:
    return {
        "SERVICE": "WFS",
        "VERSION": "2.0.0",
        "REQUEST": "GetFeature",
        "TYPENAMES": layer.typename,
    }


def _parse(raw: bytes) -> ET.Element:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise WfsError(f"not XML: {raw[:200]!r}") from exc
    if root.tag.endswith("ExceptionReport"):
        raise WfsError(f"WFS exception: {raw[:500]!r}")
    return root


def _text(feature: ET.Element, name: str) -> str | None:
    """Field text, unwrapping ``gml:timePosition`` for the date fields."""
    el = feature.find(f"{GUGIK}{name}")
    if el is None:
        return None
    position = el.find(f"{GML}timePosition")
    text = (position.text if position is not None else el.text) or ""
    return text.strip() or None


def _required(feature: ET.Element, name: str) -> str:
    value = _text(feature, name)
    if value is None:
        raise WfsError(f"feature {feature.get(f'{GML}id')} has no {name}")
    return value


def _int(value: str | None) -> int | None:
    return int(value) if value is not None else None


def _float(value: str | None) -> float | None:
    return float(value) if value is not None else None


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def _polygon_wkt(feature: ET.Element) -> str:
    """``POLYGON((lon lat, ...))`` from the feature's lat-first ``gml:posList``."""
    poslist = feature.find(
        f"{GUGIK}msGeometry/{GML}Polygon/{GML}exterior//{GML}posList"
    )
    if poslist is None or not (poslist.text or "").strip():
        raise WfsError(f"feature {feature.get(f'{GML}id')} has no exterior posList")
    numbers = poslist.text.split()
    if len(numbers) % 2:
        raise WfsError(f"feature {feature.get(f'{GML}id')}: odd coordinate count")
    pairs = (f"{numbers[i + 1]} {numbers[i]}" for i in range(0, len(numbers), 2))
    return f"POLYGON(({', '.join(pairs)}))"
