"""The reaper against real Postgres sessions standing in for workers (D39)."""

import logging
import time
import uuid

import psycopg
import pytest
import shapely

from ortopol.db.migrate import migrate
from ortopol.reaper import reap

SQUARE = shapely.Polygon([(20.0, 52.0), (20.1, 52.0), (20.1, 52.1), (20.0, 52.1)])


@pytest.fixture
def conn(connect_in_schema) -> psycopg.Connection:
    c = connect_in_schema()
    migrate(c)
    return c


def _worker_session(connect_in_schema, conn, *, app_name=None, stale=False):
    """Open a session for a worker, register it, and give it a claimed sheet."""
    worker_id = uuid.uuid4()
    session = connect_in_schema()
    session.execute("SELECT set_config('application_name', %s, false)",
                    (app_name or str(worker_id),))
    session.execute(
        "INSERT INTO worker (id, hostname, os_pid, code_version, backend_pid, last_seen_at)"
        " VALUES (%s, 'h', 1, 'dev', pg_backend_pid(),"
        "         now() - CASE WHEN %s THEN interval '11 min' ELSE interval '0' END)",
        (worker_id, stale),
    )
    (sheet_id,) = conn.execute(
        "INSERT INTO sheet (source, layer, godlo, url_do_pobrania, geom_index, status,"
        "                   claimed_by)"
        " VALUES ('orto', 'l', %s, 'https://example.invalid/x.tif',"
        "         ST_GeomFromWKB(%s, 4326), 'running', %s) RETURNING id",
        (str(worker_id), shapely.to_wkb(SQUARE), worker_id),
    ).fetchone()
    session.execute("SELECT pg_advisory_lock(%s)", (sheet_id,))
    # An earlier, finished attempt (must stay as it is) and the one in progress.
    conn.execute(
        "INSERT INTO attempt (sheet_id, worker_id, hostname, code_version,"
        "                     profile_version, started_at, finished_at, outcome)"
        " VALUES (%s, %s, 'h', 'dev', 'p-x', now() - interval '2 h',"
        "         now() - interval '1 h', 'transient')",
        (sheet_id, worker_id),
    )
    conn.execute(
        "INSERT INTO attempt (sheet_id, worker_id, hostname, code_version,"
        "                     profile_version, started_at)"
        " VALUES (%s, %s, 'h', 'dev', 'p-x', now() - interval '20 min')",
        (sheet_id, worker_id),
    )
    return worker_id, session, sheet_id


def _attempts(conn, worker_id):
    """``(outcome, error, finished_at, started_at)`` per attempt, oldest first."""
    return conn.execute(
        "SELECT outcome, error, finished_at, started_at FROM attempt"
        " WHERE worker_id = %s ORDER BY id",
        (worker_id,),
    ).fetchall()


def _assert_history_untouched(conn, worker_id) -> None:
    earlier = _attempts(conn, worker_id)[0]
    assert earlier[:2] == ("transient", None)


def _sheet(conn, sheet_id):
    return conn.execute(
        "SELECT claimed_by, last_error FROM sheet WHERE id = %s", (sheet_id,)
    ).fetchone()


def _lock_held(conn, sheet_id) -> bool:
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
        " AND classid = (%(k)s::bigint >> 32)::oid AND objid = (%(k)s::bigint & 4294967295)::oid"
        " AND objsubid = 1"
        # pg_locks lists every database's locks, and other tests' sheets are id 1 too.
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))",
        {"k": sheet_id},
    ).fetchone()[0]


def _wait_gone(conn, pid: int) -> None:
    for _ in range(50):
        if not conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = %s)", (pid,)
        ).fetchone()[0]:
            return
        time.sleep(0.05)
    raise AssertionError(f"backend {pid} still running")


def test_live_worker_with_fresh_heartbeat_is_left_alone(connect_in_schema, conn, caplog) -> None:
    worker_id, session, sheet_id = _worker_session(connect_in_schema, conn)
    with caplog.at_level(logging.INFO, logger="ortopol.reaper"):
        assert reap(conn).terminated == reap(conn).deleted == []
    assert caplog.records == []  # a quiet run says nothing: cron mails any output
    assert _sheet(conn, sheet_id) == (worker_id, None)
    assert session.execute("SELECT 1").fetchone() == (1,)
    assert _attempts(conn, worker_id)[1][0] is None  # still running


def test_worker_whose_session_ended_is_removed(connect_in_schema, conn, caplog) -> None:
    worker_id, session, sheet_id = _worker_session(connect_in_schema, conn)
    (last_seen,) = conn.execute(
        "SELECT last_seen_at FROM worker WHERE id = %s", (worker_id,)
    ).fetchone()
    conn.execute(  # an earlier attempt's error, which the note must replace
        "UPDATE sheet SET last_error = 'timed out' WHERE id = %s", (sheet_id,)
    )
    pid = session.info.backend_pid
    session.close()  # a crash or SIGKILL looks the same from the server
    _wait_gone(conn, pid)

    with caplog.at_level(logging.INFO, logger="ortopol.reaper"):
        result = reap(conn)
    assert result.terminated == []
    assert result.deleted == [worker_id]
    (logged,) = caplog.records
    assert logged.levelno == logging.WARNING
    assert logged.getMessage().startswith(f"removed dead worker {worker_id} on h: ")
    claimed_by, last_error = _sheet(conn, sheet_id)
    assert claimed_by is None
    assert last_error == f"worker {worker_id} on h ended without finishing"
    assert not _lock_held(conn, sheet_id)
    outcome, error, finished_at, _ = _attempts(conn, worker_id)[1]
    assert outcome == "died" and error == last_error
    assert finished_at == last_seen  # its last sign of life, not the reaper's clock
    _assert_history_untouched(conn, worker_id)


def test_hung_worker_is_terminated_and_its_sheet_freed(connect_in_schema, conn) -> None:
    worker_id, session, sheet_id = _worker_session(connect_in_schema, conn, stale=True)
    assert _lock_held(conn, sheet_id)

    result = reap(conn)
    assert result.terminated == [worker_id]
    assert result.deleted == [worker_id]  # pg_terminate_backend waited for the exit
    claimed_by, last_error = _sheet(conn, sheet_id)
    assert claimed_by is None
    assert last_error.startswith("reaped:")  # not overwritten by the dead-worker note
    assert not _lock_held(conn, sheet_id)
    outcome, error, finished_at, started_at = _attempts(conn, worker_id)[1]
    assert outcome == "reaped"  # not overwritten as "died" when the row is deleted
    assert error.startswith("no heartbeat since") and finished_at > started_at
    _assert_history_untouched(conn, worker_id)
    with pytest.raises(psycopg.OperationalError):
        session.execute("SELECT 1")


def test_recycled_backend_pid_does_not_keep_a_worker_alive(connect_in_schema, conn) -> None:
    # The row's backend_pid belongs to a live session that isn't the worker.
    worker_id, session, _ = _worker_session(
        connect_in_schema, conn, app_name="some-other-client", stale=True
    )
    result = reap(conn)
    assert result.terminated == []  # never terminates a session it can't match
    assert result.deleted == [worker_id]
    assert session.execute("SELECT 1").fetchone() == (1,)
    assert _attempts(conn, worker_id)[1][0] == "died"
