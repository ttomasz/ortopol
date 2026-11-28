"""Fold WFS responses into the catalog.

Pages are parsed in memory and not kept (D18): rebuilding the catalog is a
``sync --full`` against GUGiK, about 2.1 h for every layer.
"""

from dataclasses import dataclass
from datetime import date

import httpx2
from psycopg import AsyncConnection

from ortopol.catalog.wfs import SheetRecord, WfsLayer
from ortopol.config import Settings


@dataclass(slots=True)
class SyncResult:
    layer: str
    pages_fetched: int
    features_seen: int
    rows_inserted: int
    rows_updated: int
    watermark: date | None


async def upsert_records(
    conn: AsyncConnection, records: list[SheetRecord]
) -> tuple[int, int]:
    """Upsert on ``url_do_pobrania``, returning ``(inserted, updated)``.

    ``COPY`` the batch into a temp table, then one
    ``INSERT … ON CONFLICT (url_do_pobrania) DO UPDATE``. The URL is the natural
    key (D50): ``(source, layer, godlo, dt_pzgik)`` and every other combination
    of attributes holds distinct files. One statement can't update a row twice,
    so the batch is deduplicated on the URL first. New rows land as ``PENDING``.
    An existing row gets its catalog columns updated and nothing else:
    ``status``, ``attempts``, ``next_attempt_at`` and the published output are
    never touched, so sync never re-queues a sheet. Reconverting a changed file
    is ``ortopol reprocess``'s job (D49).
    """
    raise NotImplementedError


async def sync_layer(
    conn: AsyncConnection,
    client: httpx2.AsyncClient,
    settings: Settings,
    layer: WfsLayer,
    *,
    full: bool = False,
) -> SyncResult:
    """Page one layer, upserting each page, then advance the watermark.

    ``full=True`` ignores the stored watermark and re-sweeps the whole layer, for
    when GUGiK restates history.
    """
    raise NotImplementedError


async def sync_all(
    conn: AsyncConnection, settings: Settings, *, full: bool = False
) -> list[SyncResult]:
    """Discover layers and sync each one in turn.

    Serial on purpose: this is a public government service and the whole index is
    only ~1.4M features across ~1400 pages.
    """
    raise NotImplementedError
