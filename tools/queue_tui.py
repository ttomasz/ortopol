#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "psycopg[binary]>=3.2",
#     "textual>=1.0",
# ]
# ///
"""Live view of the ingest queue and the workers, straight from Postgres.

    uv run tools/queue_tui.py
    uv run tools/queue_tui.py --dsn postgresql://user:pass@host/ortopol --interval 5

Standalone on purpose: it depends only on psycopg and textual, not on the
``ortopol`` package, so it runs from any machine that can reach the database.
The price is that a few things are copied from the package and must follow it:
the claimable/orphan rules from ``ortopol.worker._CLAIMABLE``, the worker
clocks from ``ortopol.worker.Timing`` and ``STALE_AFTER`` from
``ortopol.reaper``.

Read-only: the session sets ``default_transaction_read_only``, so it can be
pointed at production and run as a role with only SELECT. Such a role still
sees what this needs: another role's ``pg_stat_activity.application_name``
and its advisory locks in ``pg_locks`` (checked on PostgreSQL 18).

The DSN comes from ``--dsn``, else ``ORTOPOL_DATABASE_URL`` in the file
given by ``--env-file``, else that variable in the environment, else in
``./.env``, else ortopol's default. Without ``--env-file`` that is the order
of ``ortopol.config.Settings``. ``--env-file`` beats the environment on
purpose: it names another database (e.g. production through an SSH tunnel)
from a shell whose environment points at the dev one.

Keys: q quit, r refresh now, p pause, + / - refresh interval.
"""

import argparse
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar

import psycopg
from psycopg.rows import dict_row
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import DataTable, Footer, Header, Static
from textual.widgets.data_table import RowDoesNotExist

DEFAULT_DSN = "postgresql://ortopol:ortopol@localhost:5432/ortopol"

# Copied from ortopol.worker.Timing and ortopol.reaper (see the module docstring).
#: A busy worker writes its heartbeat at most every 10 s, an idle one on each
#: 60 s poll for work, so anything older than a poll plus slack is late.
HEARTBEAT_LATE = timedelta(seconds=90)
#: The parent kills a child with no progress for this long.
STUCK_AFTER = timedelta(minutes=5)
#: The reaper terminates the session of a worker this silent.
STALE_AFTER = timedelta(minutes=10)

#: Throughput windows only scan attempts that started this long before the
#: window, so the query can use ix_attempt_started_at instead of reading the
#: whole history. An attempt that ran longer than this is missed from the rates.
MAX_JOB = timedelta(hours=24)

RECENT_ATTEMPTS = 50
FAILURE_GROUPS = 30

# --- queries --------------------------------------------------------------
# All run in one REPEATABLE READ transaction per refresh, so the panels agree.

Q_QUEUE = """
SELECT
  count(*)                                                       AS total,
  count(*) FILTER (WHERE status = 'pending')                     AS pending,
  count(*) FILTER (WHERE status = 'pending'
                     AND (next_attempt_at IS NULL OR next_attempt_at <= now())) AS claimable,
  count(*) FILTER (WHERE status = 'pending' AND next_attempt_at > now())         AS backoff,
  min(next_attempt_at) FILTER (WHERE status = 'pending' AND next_attempt_at > now())
                                                                 AS next_retry,
  count(*) FILTER (WHERE status = 'running')                     AS running,
  count(*) FILTER (WHERE status = 'ready')                       AS ready,
  count(*) FILTER (WHERE status = 'skipped')                     AS skipped,
  count(*) FILTER (WHERE status = 'failed')                      AS failed,
  count(*) FILTER (WHERE processed_at IS NOT NULL)               AS published,
  coalesce(sum(wlk_pliku_mb) FILTER (WHERE status IN ('pending', 'running')), 0)
                                                                 AS remaining_mb
FROM sheet
"""

# A running sheet nobody holds the advisory lock on: its worker died and the
# next claim will give it D11's transient transition. Same test as
# ortopol.worker._CLAIMABLE.
Q_ORPHANS = """
SELECT count(*) AS orphans
FROM sheet s
WHERE s.status = 'running' AND NOT EXISTS (
    SELECT 1 FROM pg_locks l
    WHERE l.locktype = 'advisory'
      AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND l.classid = (s.id >> 32)::oid
      AND l.objid = (s.id & 4294967295)::oid
      AND l.objsubid = 1)
"""

# The session match is the reaper's: pid *and* application_name, so a recycled
# backend pid doesn't make a dead worker look alive.
Q_WORKERS = """
SELECT w.id, w.hostname, w.os_pid, w.code_version, w.phase, w.progress,
       now() - w.started_at   AS uptime,
       now() - w.last_seen_at AS heartbeat_age,
       EXISTS (SELECT 1 FROM pg_stat_activity a
               WHERE a.pid = w.backend_pid AND a.application_name = w.id::text)
                              AS session_alive,
       s.id AS sheet_id, s.godlo, s.layer, s.attempts, s.wlk_pliku_mb,
       now() - at.started_at  AS job_age
FROM worker w
LEFT JOIN sheet s ON s.claimed_by = w.id AND s.status = 'running'
LEFT JOIN LATERAL (
    SELECT started_at FROM attempt
    WHERE worker_id = w.id AND outcome IS NULL
    ORDER BY started_at DESC LIMIT 1
) at ON true
ORDER BY w.hostname, w.started_at
"""

Q_ATTEMPTS = """
SELECT a.id, a.sheet_id, s.godlo, a.worker_id, a.hostname, a.started_at,
       a.outcome, a.error,
       coalesce(a.finished_at, now()) - a.started_at AS duration,
       a.source_bytes, a.output_bytes
FROM attempt a JOIN sheet s ON s.id = a.sheet_id
ORDER BY a.started_at DESC
LIMIT %(n)s
"""

Q_RATES = """
SELECT outcome,
       count(*) FILTER (WHERE finished_at >= now() - interval '15 minutes') AS n15,
       count(*)                                                           AS n60,
       coalesce(sum(source_bytes), 0)                                     AS source_bytes,
       coalesce(sum(output_bytes), 0)                                     AS output_bytes,
       avg(extract(epoch FROM finished_at - started_at))                  AS avg_s
FROM attempt
WHERE started_at >= now() - interval '1 hour' - %(max_job)s
  AND finished_at >= now() - interval '1 hour'
GROUP BY outcome
"""

# Errors grouped by their shape: ids, the host in the worker/reaper notes
# ("worker <id> on <host> ..."), timestamps and long numbers masked, short
# numbers such as HTTP statuses kept. Retrying = pending with an error from its
# last attempt; that includes rate-limit and shutdown notes.
Q_FAILURES = r"""
WITH e AS (
    SELECT status,
           left(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(
               coalesce(last_error, '(no error recorded)'),
               '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', '<id>', 'gi'),
               '(worker <id> on )\S+', '\1<host>', 'g'),
               '\d{4}-\d{2}-\d{2}[ T][0-9:.]+([+-]\d{2}(:?\d{2})?)?( [A-Z]{2,5})?', '<time>', 'g'),
               '\d+\.\d+', '<n>', 'g'),
               '\d{4,}', '<n>', 'g'), 200) AS pattern,
           last_error, updated_at
    FROM sheet
    WHERE status = 'failed' OR (status = 'pending' AND last_error IS NOT NULL)
)
SELECT pattern,
       count(*) FILTER (WHERE status = 'failed')  AS failed,
       count(*) FILTER (WHERE status = 'pending') AS retrying,
       max(updated_at)                            AS latest,
       (array_agg(last_error ORDER BY updated_at DESC))[1] AS example
FROM e
GROUP BY pattern
ORDER BY count(*) DESC, max(updated_at) DESC
LIMIT %(n)s
"""


@dataclass
class Snapshot:
    taken_at: datetime
    query_ms: float
    queue: dict
    orphans: int
    workers: list[dict]
    attempts: list[dict]
    rates: dict[str, dict]
    failures: list[dict]


async def fetch(conn: psycopg.AsyncConnection) -> Snapshot:
    t0 = time.perf_counter()
    async with conn.transaction():
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        await cur.execute("SELECT now() AS now")
        taken_at = (await cur.fetchone())["now"]
        await cur.execute(Q_QUEUE)
        queue = await cur.fetchone()
        await cur.execute(Q_ORPHANS)
        orphans = (await cur.fetchone())["orphans"]
        await cur.execute(Q_WORKERS)
        workers = await cur.fetchall()
        await cur.execute(Q_ATTEMPTS, {"n": RECENT_ATTEMPTS})
        attempts = await cur.fetchall()
        await cur.execute(Q_RATES, {"max_job": MAX_JOB})
        rates = {r["outcome"]: r for r in await cur.fetchall()}
        await cur.execute(Q_FAILURES, {"n": FAILURE_GROUPS})
        failures = await cur.fetchall()
    return Snapshot(
        taken_at=taken_at,
        query_ms=(time.perf_counter() - t0) * 1000,
        queue=queue,
        orphans=orphans,
        workers=workers,
        attempts=attempts,
        rates=rates,
        failures=failures,
    )


# --- formatting -----------------------------------------------------------


def fmt_n(n: float | None) -> str:
    return "–" if n is None else f"{n:,.0f}".replace(",", " ")


def fmt_age(td: timedelta | None) -> str:
    if td is None:
        return "–"
    s = int(td.total_seconds())
    if s < 0:
        return "0s"
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 86400}d{s % 86400 // 3600:02d}h"


def fmt_bytes(b: float | None) -> str:
    if b is None:
        return "–"
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(b) < 1000 or unit == "TB":
            return f"{b:.0f} {unit}" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1000
    raise AssertionError


def bar(fraction: float | None, width: int = 10) -> str:
    if fraction is None:
        return " " * width
    filled = round(max(0.0, min(1.0, fraction)) * width)
    return "█" * filled + "░" * (width - filled)


OUTCOME_STYLE = {
    "ready": "green",
    "skipped": "cyan",
    "transient": "yellow",
    "rate_limited": "magenta",
    "shutdown": "dim",
    "permanent": "red",
    "died": "bold red",
    "reaped": "bold red",
    None: "bold blue",
}

PHASE_STYLE = {
    "idle": "dim",
    "downloading": "cyan",
    "converting": "yellow",
    "publishing": "green",
}


def heartbeat_cell(age: timedelta, alive: bool) -> Text:
    if not alive:
        return Text(f"{fmt_age(age)} session gone", style="bold red")
    if age >= STALE_AFTER:
        return Text(f"{fmt_age(age)} STALE", style="bold red")
    if age >= STUCK_AFTER:
        return Text(fmt_age(age), style="red")
    if age >= HEARTBEAT_LATE:
        return Text(fmt_age(age), style="yellow")
    return Text(fmt_age(age), style="green")


def queue_panel(snap: Snapshot) -> Table:
    q = snap.queue
    total = q["total"] or 1
    t = Table.grid(padding=(0, 2))
    t.add_column(justify="left")
    t.add_column(justify="right")
    t.add_column(justify="right", style="dim")
    t.add_column(justify="left")

    def row(label, n, style="", note=""):
        t.add_row(Text(label, style=style), fmt_n(n), f"{100 * n / total:5.1f}%", note)

    row("pending", q["pending"], "bold")
    row("  claimable now", q["claimable"])
    retry_note = (
        f"next in {fmt_age(q['next_retry'] - snap.taken_at)}" if q["next_retry"] else ""
    )
    row(
        "  in retry backoff", q["backoff"], "yellow" if q["backoff"] else "", retry_note
    )
    row("running", q["running"], "bold blue")
    row(
        "  orphaned",
        snap.orphans,
        "bold red" if snap.orphans else "",
        "no lock: worker died" if snap.orphans else "",
    )
    row("ready", q["ready"], "green")
    row("skipped", q["skipped"], "cyan")
    row("failed", q["failed"], "red" if q["failed"] else "")
    t.add_row("", "", "", "")
    t.add_row(Text("total", style="bold"), fmt_n(q["total"]), "", "")
    t.add_row(
        "published COGs",
        fmt_n(q["published"]),
        f"{100 * q['published'] / total:5.1f}%",
        "",
    )
    t.add_row(
        "left to download",
        fmt_bytes(q["remaining_mb"] * 1e6),
        "",
        "per WFS wlk_pliku_mb",
    )
    return t


def rates_panel(snap: Snapshot) -> Table:
    r = snap.rates
    t = Table(box=None, padding=(0, 1), show_edge=False)
    t.add_column("outcome")
    t.add_column("15 min", justify="right")
    t.add_column("1 h", justify="right")
    t.add_column("avg", justify="right")
    for outcome, style in OUTCOME_STYLE.items():
        if outcome is None or outcome not in r:
            continue
        x = r[outcome]
        avg = timedelta(seconds=float(x["avg_s"])) if x["avg_s"] is not None else None
        t.add_row(
            Text(outcome, style=style),
            fmt_n(x["n15"]),
            fmt_n(x["n60"]),
            fmt_age(avg),
        )
    if not r:
        t.add_row(
            Text("no attempts finished in the last hour", style="dim"), "", "", ""
        )

    done_h = sum(r[o]["n60"] for o in ("ready", "skipped") if o in r)
    src_h = sum(x["source_bytes"] for x in r.values())
    out_h = sum(x["output_bytes"] for x in r.values())
    remaining = snap.queue["pending"] + snap.queue["running"]
    if remaining == 0:
        eta = Text("queue empty", style="green")
    elif done_h == 0:
        eta = Text("∞ (nothing finished in 1 h)", style="yellow")
    else:
        eta = Text(fmt_age(timedelta(hours=remaining / done_h)))

    s = Table.grid(padding=(0, 2))
    s.add_column()
    s.add_column(justify="right")
    s.add_row("ready+skipped / h", fmt_n(done_h))
    s.add_row("downloaded / h", fmt_bytes(src_h))
    s.add_row("written / h", fmt_bytes(out_h))
    s.add_row("ETA pending+running", eta)

    outer = Table.grid()
    outer.add_row(t)
    outer.add_row("")
    outer.add_row(s)
    return outer


# --- app ------------------------------------------------------------------


@dataclass
class Detail:
    """Full text for the highlighted row of each table, keyed by row key."""

    attempts: dict[str, str] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)


class QueueTUI(App):
    TITLE = "ortopol ingest"
    CSS = """
    #top { height: auto; }
    #queue, #rates {
        width: 1fr; height: auto; border: round $primary; padding: 0 1;
    }
    #workers { height: auto; max-height: 45%; border: round $primary; }
    #bottom { height: 1fr; min-height: 8; }
    #attempts { width: 3fr; border: round $primary; }
    #failures { width: 2fr; border: round $primary; }
    #detail {
        height: auto; max-height: 8; border: round $secondary; padding: 0 1;
    }
    DataTable:focus { border: round $accent; }
    """
    BINDINGS: ClassVar = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("p", "pause", "Pause"),
        Binding("plus,equals_sign", "slower", "+interval"),
        Binding("minus", "faster", "-interval"),
    ]

    def __init__(self, dsn: str, interval: float) -> None:
        super().__init__()
        self.dsn = dsn
        self.interval = interval
        self.paused = False
        self.conn: psycopg.AsyncConnection | None = None
        self.busy = False
        self.last: Snapshot | None = None
        self.error: str | None = None
        self.detail = Detail()
        self._timer = None
        info = psycopg.conninfo.conninfo_to_dict(dsn)
        self.target = f"{info.get('dbname', '?')}@{info.get('host', 'localhost')}"

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="top"):
            yield Static(id="queue")
            yield Static(id="rates")
        yield DataTable(id="workers", cursor_type="row", zebra_stripes=True)
        with Horizontal(id="bottom"):
            yield DataTable(id="attempts", cursor_type="row", zebra_stripes=True)
            yield DataTable(id="failures", cursor_type="row", zebra_stripes=True)
        yield Static(id="detail")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#queue").border_title = "Queue"
        self.query_one("#rates").border_title = "Throughput"
        self.query_one("#detail").border_title = "Detail"
        workers = self.query_one("#workers", DataTable)
        workers.add_columns(
            "worker", "host", "pid", "version", "up", "heartbeat",
            "phase", "progress", "sheet", "godło", "layer", "try", "MB", "job",
        )  # fmt: skip
        attempts = self.query_one("#attempts", DataTable)
        attempts.add_columns(
            "started", "sheet", "godło", "host", "outcome", "took", "in", "out", "error"
        )
        failures = self.query_one("#failures", DataTable)
        failures.add_columns("failed", "retrying", "latest", "error")
        self.query_one("#detail", Static).update(
            Text(
                "Highlight a row in the attempts or errors table for its full text.",
                style="dim",
            )
        )
        self._reschedule()
        self.call_later(self.action_refresh)

    def _reschedule(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        self._timer = self.set_interval(self.interval, self.action_refresh)
        self._update_subtitle()

    def _update_subtitle(self) -> None:
        parts = [self.target]
        if self.error:
            parts.append(f"ERROR: {self.error}")
        elif self.last:
            parts.append(
                f"as of {self.last.taken_at.astimezone():%H:%M:%S} "
                f"({self.last.query_ms:.0f} ms)"
            )
        parts.append("PAUSED" if self.paused else f"every {self.interval:g}s")
        self.sub_title = " · ".join(parts)

    async def action_refresh(self) -> None:
        if self.busy or (self.paused and self.last is not None):
            return
        self.busy = True
        try:
            if self.conn is None or self.conn.closed:
                self.conn = await psycopg.AsyncConnection.connect(
                    self.dsn,
                    autocommit=True,
                    application_name="ortopol-tui",
                    connect_timeout=5,
                )
                await self.conn.execute("SET default_transaction_read_only = on")
                await self.conn.execute("SET statement_timeout = '15s'")
            snap = await fetch(self.conn)
        except psycopg.Error as e:
            self.error = (
                str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            )
            if self.conn is not None and self.conn.broken:
                await self.conn.close()
                self.conn = None
        else:
            self.error = None
            self.last = snap
            self.render_snapshot(snap)
        finally:
            self.busy = False
            self._update_subtitle()

    def action_pause(self) -> None:
        self.paused = not self.paused
        self._update_subtitle()

    def action_slower(self) -> None:
        self.interval = min(self.interval * 2, 120)
        self._reschedule()

    def action_faster(self) -> None:
        self.interval = max(self.interval / 2, 0.5)
        self._reschedule()

    async def on_unmount(self) -> None:
        if self.conn is not None:
            await self.conn.close()

    # --- rendering --------------------------------------------------------

    def render_snapshot(self, snap: Snapshot) -> None:
        self.query_one("#queue", Static).update(queue_panel(snap))
        self.query_one("#rates", Static).update(rates_panel(snap))
        self._fill_workers(snap)
        self._fill_attempts(snap)
        self._fill_failures(snap)

    @staticmethod
    def _refill(table: DataTable, rows: list[tuple[str, tuple]]) -> None:
        """Replace the rows, keeping the cursor on the same key if it survives."""
        old_key = None
        if table.row_count and table.cursor_row < table.row_count:
            old_key = table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value
        table.clear()
        for key, cells in rows:
            table.add_row(*cells, key=key)
        if old_key is not None:
            try:
                table.move_cursor(row=table.get_row_index(old_key), animate=False)
            except RowDoesNotExist:
                pass  # that row is gone; the cursor stays where clear() put it

    def _fill_workers(self, snap: Snapshot) -> None:
        table = self.query_one("#workers", DataTable)
        rows = []
        stale = 0
        for w in snap.workers:
            hb = heartbeat_cell(w["heartbeat_age"], w["session_alive"])
            if not w["session_alive"] or w["heartbeat_age"] >= STALE_AFTER:
                stale += 1
            phase = w["phase"]
            progress = (
                f"{bar(w['progress'])} {100 * w['progress']:3.0f}%"
                if w["progress"] is not None
                else ""
            )
            rows.append((
                str(w["id"]),
                (
                    str(w["id"])[:8], w["hostname"], str(w["os_pid"]), w["code_version"],
                    fmt_age(w["uptime"]), hb,
                    Text(phase, style=PHASE_STYLE.get(phase, "")), progress,
                    fmt_n(w["sheet_id"]) if w["sheet_id"] else "", w["godlo"] or "",
                    w["layer"] or "", fmt_n(w["attempts"]) if w["sheet_id"] else "",
                    fmt_n(w["wlk_pliku_mb"]), fmt_age(w["job_age"]),
                ),
            ))  # fmt: skip
        self._refill(table, rows)
        busy = sum(1 for w in snap.workers if w["sheet_id"])
        title = f"Workers: {len(snap.workers)}, {busy} busy"
        if stale:
            title += f", [bold red]{stale} dead or stale[/]"
        table.border_title = title

    def _fill_attempts(self, snap: Snapshot) -> None:
        table = self.query_one("#attempts", DataTable)
        rows = []
        self.detail.attempts.clear()
        for a in snap.attempts:
            key = str(a["id"])
            outcome = a["outcome"]
            err = a["error"] or ""
            self.detail.attempts[key] = (
                f"attempt {a['id']} · sheet {a['sheet_id']} {a['godlo']} · "
                f"worker {a['worker_id']} on {a['hostname']} · "
                f"started {a['started_at'].astimezone():%Y-%m-%d %H:%M:%S} · "
                f"{outcome or 'running'} after {fmt_age(a['duration'])}"
                + (f"\n{err}" if err else "")
            )
            rows.append((
                key,
                (
                    f"{a['started_at'].astimezone():%H:%M:%S}", fmt_n(a["sheet_id"]),
                    a["godlo"], a["hostname"],
                    Text(outcome or "running", style=OUTCOME_STYLE.get(outcome, "")),
                    fmt_age(a["duration"]), fmt_bytes(a["source_bytes"]),
                    fmt_bytes(a["output_bytes"]), err.splitlines()[0][:80] if err else "",
                ),
            ))  # fmt: skip
        self._refill(table, rows)
        table.border_title = f"Recent attempts (last {RECENT_ATTEMPTS})"

    def _fill_failures(self, snap: Snapshot) -> None:
        table = self.query_one("#failures", DataTable)
        rows = []
        self.detail.failures.clear()
        for f in snap.failures:
            key = f["pattern"]
            self.detail.failures[key] = (
                f"{f['failed']} failed, {f['retrying']} retrying · "
                f"latest {f['latest'].astimezone():%Y-%m-%d %H:%M:%S}\n"
                f"pattern: {f['pattern']}\nlatest:  {f['example'] or ''}"
            )
            rows.append((
                key,
                (
                    Text(fmt_n(f["failed"]), style="red" if f["failed"] else "dim"),
                    Text(fmt_n(f["retrying"]), style="yellow" if f["retrying"] else "dim"),
                    fmt_age(snap.taken_at - f["latest"]),
                    f["pattern"].splitlines()[0][:80],
                ),
            ))  # fmt: skip
        self._refill(table, rows)
        table.border_title = "Errors on failed and retrying sheets"

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        source = {
            "attempts": self.detail.attempts,
            "failures": self.detail.failures,
        }.get(event.data_table.id or "")
        if source is None or event.row_key is None:
            return
        text = source.get(event.row_key.value)
        if text is not None:
            self.query_one("#detail", Static).update(Text(text))


def dotenv_dsn(path: Path) -> str | None:
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == "ORTOPOL_DATABASE_URL":
            return value.strip().strip("'\"")
    return None


def resolve_dsn(cli: str | None, env_file: Path | None) -> str:
    if cli:
        return cli
    if env_file is not None:
        if not env_file.is_file():
            raise SystemExit(f"--env-file {env_file}: no such file")
        if dsn := dotenv_dsn(env_file):
            return dsn
        raise SystemExit(f"--env-file {env_file}: no ORTOPOL_DATABASE_URL")
    if env := os.environ.get("ORTOPOL_DATABASE_URL"):
        return env
    if Path(".env").is_file() and (dsn := dotenv_dsn(Path(".env"))):
        return dsn
    return DEFAULT_DSN


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--dsn", help="Postgres URL (default: ORTOPOL_DATABASE_URL, then .env)"
    )
    p.add_argument(
        "--env-file",
        type=Path,
        help="read ORTOPOL_DATABASE_URL from this file; beats the environment",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="seconds between refreshes (default 5)",
    )
    args = p.parse_args()
    QueueTUI(resolve_dsn(args.dsn, args.env_file), args.interval).run()


if __name__ == "__main__":
    main()
