"""``/status`` (D17) against a real PostGIS."""

import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from ortopol.api import catalog, create_app, deps
from ortopol.db import geometry
from ortopol.db.migrate import migrate
from ortopol.db.models import AttemptOutcome, SheetStatus


def _sheet(conn, n: int, status: str, **cols) -> int:
    names = ", ".join(cols)
    values = "".join(f", %({c})s" for c in cols)
    (sheet_id,) = conn.execute(
        f"""INSERT INTO sheet (source, layer, godlo, url_do_pobrania, wlk_pliku_mb,
              geom_index, status{", " + names if cols else ""})
            VALUES ('orto', 'l', %(godlo)s, %(url)s, 10,
              ST_MakeEnvelope(20, 52, 20.01, 52.01, 4326), %(status)s{values})
            RETURNING id""",
        {"godlo": f"g{n}", "url": f"https://example.invalid/{n}.tif", "status": status,
         **cols},
    ).fetchone()  # fmt: skip
    return sheet_id


def _worker(conn, *, backend_pid: int, seen_ago: str) -> uuid.UUID:
    wid = uuid.uuid4()
    conn.execute(
        """INSERT INTO worker (id, hostname, os_pid, code_version, backend_pid, last_seen_at,
             phase, progress)
           VALUES (%s, 'h1', 1, 'v', %s, now() - %s::interval, 'converting', 0.5)""",
        (wid, backend_pid, seen_ago),
    )  # fmt: skip
    return wid


def _attempt(conn, sheet_id: int, *, started: str, finished: str | None, outcome: str | None,
             **metrics) -> None:  # fmt: skip
    cols = "".join(f", {c}" for c in metrics)
    values = "".join(f", %({c})s" for c in metrics)
    conn.execute(
        f"""INSERT INTO attempt (sheet_id, worker_id, hostname, code_version, profile_version,
              started_at, finished_at, outcome{cols})
            VALUES (%(sheet_id)s, gen_random_uuid(), 'h1', 'v', 'p',
              now() - %(started)s::interval,
              now() - %(finished)s::interval, %(outcome)s{values})""",
        {"sheet_id": sheet_id, "started": started, "finished": finished, "outcome": outcome,
         **metrics},
    )  # fmt: skip


@pytest.fixture
def seeded(connect_in_schema, database_url):
    conn = connect_in_schema()
    migrate(conn)
    schema = conn.execute("SELECT current_schema()").fetchone()[0]

    # The sheet lock and live session of one worker; ``conn`` is the other
    # worker's session, kept alive by the fixture.
    holder = connect_in_schema()
    holder_pid = holder.execute("SELECT pg_backend_pid()").fetchone()[0]
    live = _worker(conn, backend_pid=holder_pid, seen_ago="5 s")
    holder.execute("SELECT set_config('application_name', %s, false)", (str(live),))
    stale = _worker(conn, backend_pid=2_000_000_000, seen_ago="11 min")

    ids = {
        "pending_due": _sheet(conn, 1, "pending"),
        "pending_past": _sheet(conn, 2, "pending", next_attempt_at="2000-01-01T00:00Z"),
        "pending_backoff": _sheet(
            conn, 3, "pending", next_attempt_at="2999-01-01T00:00Z"
        ),
        "running_held": _sheet(conn, 4, "running", claimed_by=live),
        "running_orphan": _sheet(conn, 5, "running", claimed_by=stale),
        "ready": _sheet(conn, 6, "ready"),
        "skipped": _sheet(conn, 7, "skipped"),
        "failed": _sheet(conn, 8, "failed"),
    }
    # A published sheet being reprocessed: pending, and still serving (D42).
    conn.execute(
        """UPDATE sheet SET local_path = 'x', output_bytes = 1, profile_version = 'p',
             processed_at = now(),
             geom_footprint = ST_Multi(geom_index)
           WHERE id IN (%s, %s)""",
        (ids["ready"], ids["pending_due"]),
    )  # fmt: skip
    holder.execute("SELECT pg_advisory_lock(%s)", (ids["running_held"],))

    s = ids["ready"]
    # In both windows.
    _attempt(conn, s, started="20 min", finished="10 min", outcome="ready",
             source_bytes=100_000_000, download_s=10.0, first_byte_s=0.5, http_status=200,
             zoom=19, convert_s=100.0, footprint_s=2.0)  # fmt: skip
    _attempt(conn, s, started="15 min", finished="12 min", outcome="ready",
             source_bytes=300_000_000, download_s=10.0, first_byte_s=1.5, http_status=200,
             zoom=19, convert_s=300.0, footprint_s=4.0)  # fmt: skip
    _attempt(conn, s, started="9 min", finished="8 min", outcome="transient",
             http_status=503, first_byte_s=0.1,
             error="https://example.invalid/a/1.tif: HTTP 503\nchild stderr:\nfoo")  # fmt: skip
    _attempt(conn, s, started="7 min", finished="6 min", outcome="transient",
             http_status=503,
             error="https://example.invalid/b/22.tif: HTTP 503")  # fmt: skip
    # In the day only.
    _attempt(conn, s, started="3 hours", finished="170 min", outcome="rate_limited",
             http_status=429, error="https://example.invalid/c.tif: HTTP 429")  # fmt: skip
    # Started in the day, finished in the hour: counted in both.
    _attempt(conn, s, started="2 hours", finished="30 min", outcome="permanent",
             error="sheet is unreadable")  # fmt: skip
    # Outside both.
    _attempt(conn, s, started="3 days", finished="2 days", outcome="ready")
    # Still running: in no window.
    _attempt(conn, s, started="5 min", finished=None, outcome=None)
    # Ran 26 h: past the hour window's scan (1 h + MAX_JOB), so left out of it
    # by design; inside the day's (1 day + MAX_JOB).
    _attempt(conn, s, started="26 hours", finished="5 min", outcome="died")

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
    return TestClient(app), ids, live, stale


def test_status_sheets(seeded) -> None:
    client, *_ = seeded

    response = client.get("/status")

    assert response.status_code == 200
    assert response.headers["cache-control"] == catalog.CACHE_CONTROL_STATUS
    sheets = response.json()["sheets"]
    assert {s.value for s in SheetStatus} <= sheets.keys()
    assert sheets == sheets | {
        "total": 8, "pending": 3, "claimable": 2, "backoff": 1, "running": 2,
        "ready": 1, "skipped": 1, "failed": 1, "published": 2, "orphaned": 1,
        "remaining_mb": 50,
    }  # fmt: skip
    assert sheets["next_retry_at"].startswith("2999-01-01")


def test_status_workers(seeded) -> None:
    client, ids, live, stale = seeded

    workers = {w["id"]: w for w in client.get("/status").json()["workers"]}

    assert workers.keys() == {str(live), str(stale)}
    assert workers[str(live)] | {"heartbeat_age_s": None} == workers[str(live)] | {
        "stale": False, "session_alive": True, "sheet_id": ids["running_held"],
        "godlo": "g4", "phase": "converting", "progress": 0.5, "heartbeat_age_s": None,
    }  # fmt: skip
    assert 4 <= workers[str(live)]["heartbeat_age_s"] < 60
    assert workers[str(stale)]["stale"] is True
    assert workers[str(stale)]["session_alive"] is False
    assert workers[str(stale)]["sheet_id"] == ids["running_orphan"]


def test_status_attempt_windows(seeded) -> None:
    client, *_ = seeded

    attempts = client.get("/status").json()["attempts"]

    assert attempts.keys() == catalog.WINDOWS.keys()
    hour, day = attempts["1h"], attempts["1d"]
    assert hour["outcomes"].keys() == {o.value for o in AttemptOutcome}
    assert {k: v for k, v in hour["outcomes"].items() if v} == {
        "ready": 2, "transient": 2, "permanent": 1}  # fmt: skip
    assert {k: v for k, v in day["outcomes"].items() if v} == {
        "ready": 2, "transient": 2, "permanent": 1, "rate_limited": 1,
        "died": 1}  # fmt: skip
    assert (hour["finished"], day["finished"]) == (5, 7)
    assert hour["http"] == {"429": 0, "5xx": 2}
    assert day["http"] == {"429": 1, "5xx": 2}

    # 10 MB/s and 30 MB/s.
    assert hour["download"]["attempts"] == 2
    assert hour["download"]["mb_per_s"] == {"p50": 20.0, "p95": pytest.approx(29.0)}
    assert hour["download"]["first_byte_s"]["p50"] == 1.0

    steps = {s["zoom"]: s for s in hour["steps_by_zoom"]}
    assert steps.keys() == {None, 19}
    assert steps[19]["attempts"] == 2
    assert steps[19]["convert_s"] == {"p50": 200.0, "p95": pytest.approx(290.0)}
    assert steps[19]["grayscale_s"] == {"p50": None, "p95": None}
    assert steps[None]["attempts"] == 3


def test_status_groups_errors_by_shape(seeded) -> None:
    client, *_ = seeded

    errors = client.get("/status").json()["attempts"]["1h"]["top_errors"]

    assert [(e["pattern"], e["count"]) for e in errors] == [
        ("<url>: HTTP 503", 2),
        ("sheet is unreadable", 1),
    ]
    assert errors[0]["example"] == "https://example.invalid/b/22.tif: HTTP 503"


def test_status_on_an_empty_database(connect_in_schema, database_url) -> None:
    conn = connect_in_schema()
    migrate(conn)
    schema = conn.execute("SELECT current_schema()").fetchone()[0]

    async def conn_dep():
        aconn = await psycopg.AsyncConnection.connect(
            database_url, autocommit=True, options=f"-c search_path={schema},public"
        )
        try:
            yield aconn
        finally:
            await aconn.close()

    app = create_app()
    app.dependency_overrides[deps.get_conn] = conn_dep
    body = TestClient(app).get("/status").json()

    assert body["sheets"]["total"] == 0
    assert body["sheets"]["next_retry_at"] is None
    assert body["workers"] == []
    assert body["attempts"]["1d"]["download"] == {
        "attempts": 0,
        "mb_per_s": {"p50": None, "p95": None},
        "first_byte_s": {"p50": None, "p95": None},
    }
    assert body["attempts"]["1d"]["steps_by_zoom"] == []
    assert body["attempts"]["1d"]["top_errors"] == []
