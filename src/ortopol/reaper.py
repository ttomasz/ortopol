"""Clean up after ingest workers that died or hung (D39).

Runs as ``ortopol reap`` from cron or a systemd timer, once a minute, under an
advisory lock. It never signals a worker *process*: it can't reach other
machines, and it doesn't need to. What it acts on is the worker's Postgres
session, a backend process on the database server:

* **Dead:** the session is gone (crash, SIGKILL, a spot machine that vanished
  once TCP keepalives give up). Its sheet's advisory lock went with the
  session, so the sheet is already claimable; only the ``worker`` row is left.
  The reaper deletes it, after noting on the sheet what happened and closing
  the worker's open ``attempt`` as ``died``, ending at its last heartbeat.
* **Hung:** the session is alive but the heartbeat is older than
  ``STALE_AFTER``. The reaper notes it on the sheet, closes the open
  ``attempt`` as ``reaped``, and calls ``pg_terminate_backend``, which ends the
  session and so releases the lock.
  The worker process itself keeps running. Its next database call fails, and
  since a worker never reconnects mid-job it abandons the job, kills its child
  and exits for its supervisor to restart. A parent hung outside the database
  is beyond the reaper's reach; its in-process watchdog exits it (D39).

A session is matched on ``pid`` *and* ``application_name`` (the worker's id),
so a backend PID recycled by an unrelated session doesn't keep a dead worker
looking alive. ``pg_terminate_backend`` needs the reaper to connect as the same
role as the workers (measured: another non-superuser role sees the session but
gets "permission denied to terminate process").
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from psycopg import Connection

log = logging.getLogger(__name__)

#: Longer than the child's 5-minute stuck rule plus a heartbeat, so a parent
#: that is about to kill its own stuck child is never terminated for it.
STALE_AFTER = timedelta(minutes=10)

#: How long ``pg_terminate_backend`` waits for the session to exit, so the same
#: run can delete the row of a worker it just terminated.
TERMINATE_WAIT_MS = 5000

_TERMINATE_HUNG = """
WITH hung AS (
    SELECT w.id, w.hostname, w.backend_pid, w.last_seen_at
    FROM worker w
    JOIN pg_stat_activity a
      ON a.pid = w.backend_pid AND a.application_name = w.id::text
    WHERE w.last_seen_at < now() - %(stale_after)s
      AND w.backend_pid <> pg_backend_pid()
), noted AS (
    UPDATE sheet s
    SET last_error = format('reaped: worker %%s on %%s sent no heartbeat since %%s',
                            hung.id, hung.hostname, hung.last_seen_at),
        updated_at = now()
    FROM hung
    WHERE s.claimed_by = hung.id AND s.status = 'running'
), closed AS (
    UPDATE attempt a
    SET outcome = 'reaped', finished_at = now(),
        error = format('no heartbeat since %%s', hung.last_seen_at)
    FROM hung
    WHERE a.worker_id = hung.id AND a.outcome IS NULL
)
SELECT hung.id, hung.hostname, hung.last_seen_at,
       pg_terminate_backend(hung.backend_pid, %(wait_ms)s)
FROM hung
"""

# A separate statement from the one above: pg_stat_activity is a snapshot taken
# once per transaction, so a session terminated there would still look alive.
_DELETE_DEAD = """
WITH dead AS (
    SELECT w.id, w.hostname, w.last_seen_at
    FROM worker w
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_stat_activity a
        WHERE a.pid = w.backend_pid AND a.application_name = w.id::text
    )
), noted AS (
    -- Keep the note of a hung worker this reaper terminated; replace anything
    -- else, such as the error of an earlier attempt.
    UPDATE sheet s
    SET last_error = CASE
            WHEN starts_with(s.last_error, 'reaped: worker ' || dead.id || ' ')
            THEN s.last_error
            ELSE format('worker %%s on %%s ended without finishing',
                        dead.id, dead.hostname) END,
        updated_at = now()
    FROM dead
    WHERE s.claimed_by = dead.id AND s.status = 'running'
), closed AS (
    -- When it died is unknown; its last heartbeat is the best estimate.
    UPDATE attempt a
    SET outcome = 'died', finished_at = greatest(a.started_at, dead.last_seen_at),
        error = format('worker %%s on %%s ended without finishing',
                       dead.id, dead.hostname)
    FROM dead
    WHERE a.worker_id = dead.id AND a.outcome IS NULL
)
DELETE FROM worker w USING dead WHERE w.id = dead.id
RETURNING w.id, w.hostname, w.last_seen_at
"""


@dataclass(frozen=True, slots=True)
class ReapResult:
    terminated: list[uuid.UUID]
    deleted: list[uuid.UUID]


def reap(conn: Connection, *, stale_after: timedelta = STALE_AFTER) -> ReapResult:
    """One pass: terminate hung sessions, then delete rows of dead workers.

    ``conn`` must be in autocommit mode so each statement sees a fresh
    ``pg_stat_activity``. A terminated worker's row goes in the same pass if its
    session exited within ``TERMINATE_WAIT_MS``, otherwise in the next one.

    Logs each worker it acts on and nothing else, so a quiet run under cron
    prints nothing. Both cases are WARNINGs: a worker that stops cleanly deletes
    its own row, so anything the reaper touches ended badly.
    """
    terminated = []
    for worker_id, host, last_seen, ok in conn.execute(
        _TERMINATE_HUNG, {"stale_after": stale_after, "wait_ms": TERMINATE_WAIT_MS}
    ).fetchall():
        if ok:
            terminated.append(worker_id)
            log.warning(
                "terminated hung worker %s on %s: no heartbeat since %s",
                worker_id, host, last_seen,
            )  # fmt: skip
        else:
            log.warning(
                "could not terminate hung worker %s on %s within %d ms; retrying next run",
                worker_id, host, TERMINATE_WAIT_MS,
            )  # fmt: skip
    # ``{}``, not no params: without params psycopg sends ``%%`` through as is,
    # and format() would print a literal "%s" (measured).
    deleted = []
    for worker_id, host, last_seen in conn.execute(_DELETE_DEAD, {}).fetchall():
        deleted.append(worker_id)
        log.warning(
            "removed dead worker %s on %s: its session is gone, last heartbeat %s",
            worker_id, host, last_seen,
        )  # fmt: skip
    log.debug("reaped: %d terminated, %d removed", len(terminated), len(deleted))
    return ReapResult(terminated=terminated, deleted=deleted)
