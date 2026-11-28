"""The initial schema's constraints, and reading rows back as typed dataclasses."""

import uuid

import psycopg
import pytest
import shapely
from psycopg.rows import class_row

from ortopol.db import geometry
from ortopol.db.migrate import migrate
from ortopol.db.models import (
    Attempt,
    AttemptOutcome,
    Sheet,
    SheetStatus,
    Source,
    Worker,
    WorkerPhase,
)

SQUARE = shapely.Polygon([(20.0, 52.0), (20.1, 52.0), (20.1, 52.1), (20.0, 52.1)])

INSERT_SHEET = """
INSERT INTO sheet (source, layer, godlo, url_do_pobrania, dt_pzgik, geom_index, status)
VALUES (%s, 'gugik:SkorowidzOrtofomapy2024', %s, %s, %s, ST_GeomFromWKB(%s, 4326), %s)
ON CONFLICT (url_do_pobrania) DO NOTHING
RETURNING id
"""


@pytest.fixture
def conn(connect_in_schema) -> psycopg.Connection:
    c = connect_in_schema()
    migrate(c)
    geometry.register(c)
    return c


def _insert(
    conn,
    *,
    godlo="N-34-1",
    dt=None,
    status="pending",
    source="orto",
    url="https://example.invalid/x.tif",
):
    return conn.execute(
        INSERT_SHEET, (source, godlo, url, dt, shapely.to_wkb(SQUARE), status)
    ).fetchone()


def test_sheet_reads_back_as_typed_dataclass(conn) -> None:
    _insert(conn)
    sheet = conn.cursor(row_factory=class_row(Sheet)).execute("SELECT * FROM sheet").fetchone()
    assert sheet.source is Source.ORTO
    assert sheet.status is SheetStatus.PENDING
    assert sheet.attempts == 0
    assert sheet.geom_index.equals(SQUARE)
    assert shapely.get_srid(sheet.geom_index) == 4326
    assert sheet.geom_footprint is None


def test_geometry_loads_in_binary_mode_too(conn) -> None:
    _insert(conn)
    cur = conn.cursor(binary=True, row_factory=class_row(Sheet))
    assert cur.execute("SELECT * FROM sheet").fetchone().geom_index.equals(SQUARE)


@pytest.mark.parametrize(
    ("column", "bad"),
    [("status", "RUNNING"), ("status", "queued"), ("source", "ORTO")],
)
def test_enum_columns_store_lowercase_values_only(conn, column, bad) -> None:
    kwargs = {"status": "pending", "source": "orto", column: bad}
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(conn, **kwargs)


def test_natural_key_is_the_url(conn) -> None:
    # Same layer, godlo and registration date but two files: both are kept (D50).
    assert _insert(conn, dt="2025-06-02", url="https://example.invalid/a.tif")
    assert _insert(conn, dt="2025-06-02", url="https://example.invalid/b.tif")
    # The same URL again is the same sheet, whatever else differs.
    assert _insert(conn, godlo="N-34-2", url="https://example.invalid/a.tif") is None
    assert conn.execute("SELECT count(*) FROM sheet").fetchone()[0] == 2


def test_deleting_a_worker_clears_claimed_by(conn) -> None:
    worker_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO worker (id, hostname, os_pid, code_version, backend_pid)"
        " VALUES (%s, 'h', 1, 'dev', pg_backend_pid())",
        (worker_id,),
    )
    (sheet_id,) = _insert(conn, status="running")
    conn.execute("UPDATE sheet SET claimed_by = %s WHERE id = %s", (worker_id, sheet_id))

    worker = conn.cursor(row_factory=class_row(Worker)).execute("SELECT * FROM worker").fetchone()
    assert worker.phase is WorkerPhase.IDLE

    conn.execute("DELETE FROM worker WHERE id = %s", (worker_id,))
    row = conn.execute("SELECT status, claimed_by FROM sheet").fetchone()
    assert row == ("running", None)


def test_published_output_is_all_or_nothing(conn) -> None:
    (sheet_id,) = _insert(conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE sheet SET local_path = '/x.tif' WHERE id = %s", (sheet_id,))
    conn.execute(
        "UPDATE sheet SET local_path = '/x.tif', output_bytes = 1, profile_version = 'p1',"
        " processed_at = now(), geom_footprint = ST_Multi(geom_index) WHERE id = %s",
        (sheet_id,),
    )
    # Reprocessing queues work without unpublishing: the COG keeps serving.
    conn.execute("UPDATE sheet SET status = 'pending', attempts = 0 WHERE id = %s", (sheet_id,))
    sheet = conn.cursor(row_factory=class_row(Sheet)).execute("SELECT * FROM sheet").fetchone()
    assert sheet.status is SheetStatus.PENDING
    assert sheet.local_path == "/x.tif"
    assert sheet.geom_footprint.equals(shapely.MultiPolygon([SQUARE]))


def test_worker_progress_is_a_fraction(conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO worker (id, hostname, os_pid, code_version, backend_pid, progress)"
            " VALUES (%s, 'h', 1, 'dev', 1, 1.5)",
            (uuid.uuid4(),),
        )


def test_attempt_is_open_until_it_has_an_outcome(conn) -> None:
    (sheet_id,) = _insert(conn)
    insert = (
        "INSERT INTO attempt (sheet_id, worker_id, hostname, code_version, profile_version,"
        " finished_at, outcome) VALUES (%s, %s, 'h', 'dev', 'p-x', %s, %s) RETURNING id"
    )
    (open_id,) = conn.execute(insert, (sheet_id, uuid.uuid4(), None, None)).fetchone()
    for finished, outcome in [("2026-01-01", None), (None, "ready")]:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert, (sheet_id, uuid.uuid4(), finished, outcome))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(insert, (sheet_id, uuid.uuid4(), "2026-01-01", "done"))

    attempt = (
        conn.cursor(row_factory=class_row(Attempt))
        .execute("SELECT * FROM attempt WHERE id = %s", (open_id,))
        .fetchone()
    )
    assert attempt.outcome is None and attempt.peak_rss_mb is None
    conn.execute(
        "UPDATE attempt SET outcome = 'rate_limited', finished_at = now() WHERE id = %s",
        (open_id,),
    )
    attempt = (
        conn.cursor(row_factory=class_row(Attempt))
        .execute("SELECT * FROM attempt WHERE id = %s", (open_id,))
        .fetchone()
    )
    assert attempt.outcome is AttemptOutcome.RATE_LIMITED


def test_attempt_outlives_its_worker(conn) -> None:
    # No foreign key to worker: deleting the worker row keeps the history.
    (sheet_id,) = _insert(conn)
    worker_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO worker (id, hostname, os_pid, code_version, backend_pid)"
        " VALUES (%s, 'h', 1, 'dev', 1)",
        (worker_id,),
    )
    conn.execute(
        "INSERT INTO attempt (sheet_id, worker_id, hostname, code_version, profile_version)"
        " VALUES (%s, %s, 'h', 'dev', 'p-x')",
        (sheet_id, worker_id),
    )
    conn.execute("DELETE FROM worker WHERE id = %s", (worker_id,))
    assert conn.execute("SELECT count(*) FROM attempt").fetchone() == (1,)
