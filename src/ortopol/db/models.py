"""Row types for the catalog schema.

The schema itself lives in ``db/migrations/*.sql`` (D23); these dataclasses only
give query results a type. Field names match column names, so
``psycopg.rows.class_row(Sheet)`` builds them from a ``SELECT *``. Geometry
columns arrive as shapely objects once :func:`ortopol.db.geometry.register` has
run on the connection.

``Sheet`` is the source of truth for what exists and what state it is in, and
it is also the ingest queue: workers claim sheets from it directly, with no
separate job table to keep in sync — see docs/architecture.md (D19, D39).
"""

import enum
import uuid
from dataclasses import dataclass
from datetime import date, datetime

from shapely import MultiPolygon, Polygon


class Source(enum.StrEnum):
    """Which GUGiK WFS the sheet came from."""

    ORTO = "orto"
    TRUE_ORTO = "true_orto"


class SheetStatus(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"
    SKIPPED = "skipped"


class WorkerPhase(enum.StrEnum):
    IDLE = "idle"
    DOWNLOADING = "downloading"
    CONVERTING = "converting"
    PUBLISHING = "publishing"


@dataclass(frozen=True, slots=True)
class Sheet:
    """One ``sheet`` row: a sheet as advertised by the WFS index, plus its state."""

    id: int

    # Identity, as published by the WFS.
    source: Source
    layer: str
    godlo: str
    url_do_pobrania: str

    # Metadata carried straight from the index.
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

    geom_index: Polygon
    geom_footprint: MultiPolygon | None

    # Work still to do. Independent of the published output below: a sheet being
    # reprocessed keeps serving its previous COG (D42).
    status: SheetStatus
    attempts: int
    last_error: str | None
    next_attempt_at: datetime | None
    claimed_by: uuid.UUID | None

    # The published COG: all set or all None (CHECK sheet_published_together).
    local_path: str | None
    output_bytes: int | None
    profile_version: str | None
    processed_at: datetime | None

    first_seen_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        # Columns are text with CHECK constraints, so psycopg returns ``str``.
        object.__setattr__(self, "source", Source(self.source))
        object.__setattr__(self, "status", SheetStatus(self.status))


class AttemptOutcome(enum.StrEnum):
    """How an attempt ended (D48). The first five are D11's classes."""

    READY = "ready"
    SKIPPED = "skipped"
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    RATE_LIMITED = "rate_limited"
    #: A stop signal: spot notice, deploy, ``systemctl stop``. Not counted.
    SHUTDOWN = "shutdown"
    #: The worker's session ended mid-job; closed by the reaper.
    DIED = "died"
    #: The worker's heartbeat went stale; terminated and closed by the reaper.
    REAPED = "reaped"


@dataclass(frozen=True, slots=True)
class Attempt:
    """One ``attempt`` row: one execution of one sheet, and what it cost (D48).

    Metric fields are ``None`` for phases the attempt never reached.
    """

    id: int
    sheet_id: int
    worker_id: uuid.UUID
    hostname: str
    code_version: str
    profile_version: str
    started_at: datetime
    finished_at: datetime | None
    outcome: AttemptOutcome | None
    error: str | None

    source_bytes: int | None
    http_status: int | None
    first_byte_s: float | None
    max_read_gap_s: float | None
    resumes: int | None
    download_s: float | None

    grayscale_s: float | None
    collar_s: float | None
    collar_fraction: float | None
    convert_s: float | None
    footprint_s: float | None
    zoom: int | None
    output_megapixels: float | None
    output_bytes: int | None

    peak_rss_mb: int | None
    cpu_s: float | None

    def __post_init__(self) -> None:
        if self.outcome is not None:
            object.__setattr__(self, "outcome", AttemptOutcome(self.outcome))


@dataclass(frozen=True, slots=True)
class LayerWatermark:
    """Highest ``dt_pzgik`` already synced for one WFS layer."""

    layer: str
    source: Source
    dt_pzgik: date | None
    last_synced_at: datetime | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", Source(self.source))


@dataclass(frozen=True, slots=True)
class Worker:
    """One running ingest worker process; liveness and monitoring only (D39).

    The worker's current sheet is not stored here; it is the ``sheet`` row with
    ``claimed_by = id`` and status ``RUNNING``.
    """

    id: uuid.UUID
    hostname: str
    os_pid: int
    code_version: str
    backend_pid: int
    started_at: datetime
    #: The heartbeat. The parent writes it only while its child process reports
    #: progress; a timer would keep ticking while the job was stuck (D39).
    last_seen_at: datetime
    phase: WorkerPhase
    progress: float | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase", WorkerPhase(self.phase))
