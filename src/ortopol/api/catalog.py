"""Catalog and pipeline-status endpoints: operator-only, guarded by the proxy (D35)."""

from datetime import timedelta

from fastapi import APIRouter, Response
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from ortopol.api.deps import ConnDep
from ortopol.db.models import AttemptOutcome
from ortopol.reaper import STALE_AFTER

router = APIRouter(tags=["catalog"])

#: Operator data is live and not for shared caches.
CACHE_CONTROL_STATUS = "no-store"

#: The ``attempt`` windows ``/status`` reports (D17).
WINDOWS = {"1h": timedelta(hours=1), "1d": timedelta(days=1)}

#: Windows count attempts by ``finished_at`` but only scan those that started
#: this long before the window, so the query uses ix_attempt_started_at rather
#: than the whole history (measured on 1.44 M attempts: 21 ms against 76 ms).
#: An attempt that ran longer than this is left out. Same bound as
#: tools/queue_tui.py.
MAX_JOB = timedelta(hours=24)

#: Error groups listed per window.
TOP_ERRORS = 5

#: Ingest steps whose seconds ``attempt`` records, in pipeline order.
STEPS = ("download_s", "grayscale_s", "collar_s", "convert_s", "footprint_s")


@router.get("/sheets")
async def list_sheets(
    conn: ConnDep,
    bbox: str | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    """Browse the catalog."""
    raise NotImplementedError


@router.get("/sheets/{sheet_id}")
async def get_sheet(conn: ConnDep, sheet_id: int):
    """One sheet with its pipeline state."""
    raise NotImplementedError


# --- /status --------------------------------------------------------------------

_Q_SHEETS = """
SELECT
  count(*)                                                     AS total,
  count(*) FILTER (WHERE status = 'pending')                   AS pending,
  count(*) FILTER (WHERE status = 'pending'
                     AND (next_attempt_at IS NULL OR next_attempt_at <= now()))
                                                               AS claimable,
  count(*) FILTER (WHERE status = 'pending' AND next_attempt_at > now())
                                                               AS backoff,
  min(next_attempt_at) FILTER (WHERE status = 'pending' AND next_attempt_at > now())
                                                               AS next_retry_at,
  count(*) FILTER (WHERE status = 'running')                   AS running,
  count(*) FILTER (WHERE status = 'ready')                     AS ready,
  count(*) FILTER (WHERE status = 'skipped')                   AS skipped,
  count(*) FILTER (WHERE status = 'failed')                    AS failed,
  count(*) FILTER (WHERE processed_at IS NOT NULL)             AS published,
  coalesce(sum(wlk_pliku_mb) FILTER (WHERE status IN ('pending', 'running')), 0)
                                                               AS remaining_mb
FROM sheet
"""

# A running sheet nobody holds the advisory lock on: its worker died, and the
# next claim gives it D11's transient transition. Same test as
# ortopol.worker._CLAIMABLE.
_Q_ORPHANS = """
SELECT count(*) AS orphaned
FROM sheet s
WHERE s.status = 'running' AND NOT EXISTS (
    SELECT 1 FROM pg_locks l
    WHERE l.locktype = 'advisory'
      AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND l.classid = (s.id >> 32)::oid
      AND l.objid = (s.id & 4294967295)::oid
      AND l.objsubid = 1)
"""

# Session matched on pid *and* application_name, as the reaper does, so a
# recycled backend pid doesn't make a dead worker look alive.
_Q_WORKERS = """
SELECT w.id, w.hostname, w.os_pid, w.code_version, w.phase, w.progress,
       w.started_at, w.last_seen_at,
       extract(epoch FROM now() - w.last_seen_at)::float8 AS heartbeat_age_s,
       w.last_seen_at < now() - %(stale_after)s           AS stale,
       EXISTS (SELECT 1 FROM pg_stat_activity a
               WHERE a.pid = w.backend_pid AND a.application_name = w.id::text)
                                                          AS session_alive,
       s.id AS sheet_id, s.godlo, at.id AS attempt_id, at.started_at AS job_started_at
FROM worker w
LEFT JOIN sheet s ON s.claimed_by = w.id AND s.status = 'running'
LEFT JOIN LATERAL (
    SELECT id, started_at FROM attempt
    WHERE worker_id = w.id AND outcome IS NULL
    ORDER BY started_at DESC LIMIT 1
) at ON true
ORDER BY w.hostname, w.started_at
"""

_WINDOW = """
started_at >= now() - %(window)s - %(max_job)s
AND finished_at >= now() - %(window)s
"""

_Q_TOTALS = f"""
SELECT outcome, count(*) AS n,
       count(*) FILTER (WHERE http_status = 429)         AS http_429,
       count(*) FILTER (WHERE http_status BETWEEN 500 AND 599) AS http_5xx
FROM attempt
WHERE {_WINDOW}
GROUP BY outcome
"""

_Q_DOWNLOAD = f"""
SELECT count(*) AS attempts,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY source_bytes / download_s / 1e6)
           AS mb_per_s,
       percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY first_byte_s) AS first_byte_s
FROM attempt
WHERE {_WINDOW} AND source_bytes IS NOT NULL AND download_s > 0
"""

_STEP_QUANTILES = ", ".join(
    f"percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY {s}) AS {s}"
    for s in STEPS
)

# Every attempt that reached a step counts for it, whatever its outcome. zoom is
# set at conversion, so downloads that failed before it group under NULL.
_Q_STEPS = f"""
SELECT zoom, count(*) AS attempts, {_STEP_QUANTILES}
FROM attempt
WHERE {_WINDOW}
GROUP BY zoom
ORDER BY zoom NULLS FIRST
"""

# Errors grouped by the shape of their first line (the child's stderr follows on
# later lines): URLs, ids, the host in worker/reaper notes, timestamps and long
# numbers masked; short numbers such as HTTP statuses kept. The masks are
# tools/queue_tui.py's plus URLs, since a download error starts with the sheet's.
_Q_ERRORS = rf"""
WITH e AS (
    SELECT left(regexp_replace(regexp_replace(regexp_replace(regexp_replace(
               regexp_replace(regexp_replace(
               split_part(error, E'\n', 1),
               'https?://[^\s]*[^\s:]', '<url>', 'g'),
               '[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}', '<id>', 'gi'),
               '(worker <id> on )\S+', '\1<host>', 'g'),
               '\d{{4}}-\d{{2}}-\d{{2}}[ T][0-9:.]+([+-]\d{{2}}(:?\d{{2}})?)?( [A-Z]{{2,5}})?',
               '<time>', 'g'),
               '\d+\.\d+', '<n>', 'g'),
               '\d{{4,}}', '<n>', 'g'), 200) AS pattern,
           error, finished_at
    FROM attempt
    WHERE {_WINDOW} AND error IS NOT NULL
)
SELECT pattern, count(*) AS count, max(finished_at) AS latest_at,
       (array_agg(error ORDER BY finished_at DESC))[1] AS example
FROM e
GROUP BY pattern
ORDER BY count(*) DESC, max(finished_at) DESC
LIMIT %(top)s
"""


def _quantiles(values: list[float] | None) -> dict[str, float | None]:
    p50, p95 = values or (None, None)
    return {"p50": p50, "p95": p95}


async def _window(conn: AsyncConnection, window: timedelta) -> dict:
    params = {"window": window, "max_job": MAX_JOB, "top": TOP_ERRORS}
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_Q_TOTALS, params)
        totals = await cur.fetchall()
        await cur.execute(_Q_DOWNLOAD, params)
        download = await cur.fetchone()
        await cur.execute(_Q_STEPS, params)
        steps = await cur.fetchall()
        await cur.execute(_Q_ERRORS, params)
        errors = await cur.fetchall()
    outcomes = {o.value: 0 for o in AttemptOutcome}
    outcomes.update({r["outcome"]: r["n"] for r in totals})
    return {
        "finished": sum(outcomes.values()),
        "outcomes": outcomes,
        "http": {
            "429": sum(r["http_429"] for r in totals),
            "5xx": sum(r["http_5xx"] for r in totals),
        },
        "download": {
            "attempts": download["attempts"],
            "mb_per_s": _quantiles(download["mb_per_s"]),
            "first_byte_s": _quantiles(download["first_byte_s"]),
        },
        "steps_by_zoom": [
            {
                "zoom": r["zoom"],
                "attempts": r["attempts"],
                **{s: _quantiles(r[s]) for s in STEPS},
            }
            for r in steps
        ],
        "top_errors": errors,
    }


@router.api_route("/status", methods=["GET", "HEAD"])
async def status(conn: ConnDep, response: Response) -> dict:
    """Pipeline health (D17): the queue, the workers and recent attempts.

    Reads ``sheet``, which is also the queue (D19), ``worker`` (D39) and
    ``attempt`` (D48), in one read-only snapshot so the sections agree.
    ``attempts`` has a section per window in ``WINDOWS``, counting attempts
    that finished in it: outcomes, 429 and 5xx responses, download rate and
    first-byte time, median and p95 seconds per step by zoom, and the most
    common errors.
    """
    response.headers["Cache-Control"] = CACHE_CONTROL_STATUS
    async with conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT now() AS as_of")
            as_of = (await cur.fetchone())["as_of"]
            await cur.execute(_Q_SHEETS)
            sheets = await cur.fetchone()
            await cur.execute(_Q_ORPHANS)
            sheets |= await cur.fetchone()
            await cur.execute(_Q_WORKERS, {"stale_after": STALE_AFTER})
            workers = await cur.fetchall()
        attempts = {name: await _window(conn, w) for name, w in WINDOWS.items()}
    return {"as_of": as_of, "sheets": sheets, "workers": workers, "attempts": attempts}
