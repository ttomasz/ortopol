"""The ingest worker's parent process (D39, D48).

    ortopol worker

One process is one conversion slot. It claims a sheet, runs a child process
(``ortopol.processing.run``) that downloads, converts and publishes it, and
records the outcome. The parent owns the database connection, the sheet's
advisory lock, the ``worker`` row, the heartbeat and every write; the child
never touches the database. docs/architecture.md, "Worker lifecycle", is the
specification this follows step by step.

Database state per job, all in single transactions:

* **claim**: a claimable sheet is ``pending`` with ``next_attempt_at`` passed.
  Lock it, set ``running``, ``claimed_by``, ``attempts + 1``, insert the
  ``attempt``. A ``running`` sheet with no advisory lock on its id (its owner
  died) is given D11's transient transition instead.
* **finish**: the sheet's D11 transition and closing the ``attempt``, guarded
  by ``claimed_by = me`` and ``outcome IS NULL`` respectively, so a worker
  that lost its claim to the reaper changes nothing.
"""

import faulthandler
import json
import logging
import os
import selectors
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
from psycopg import Connection
from psycopg.rows import class_row

from ortopol import __version__
from ortopol.config import Settings
from ortopol.db.connect import connect
from ortopol.db.migrate import migrate
from ortopol.db.models import Sheet
from ortopol.processing import cog, storage
from ortopol.processing.run import Job

log = logging.getLogger(__name__)

#: D11: a sheet fails after this many counted attempts.
MAX_ATTEMPTS = 3
#: D11: wait after the first and second transient failure.
RETRY_DELAYS = (timedelta(minutes=10), timedelta(hours=1))

#: ``attempt`` columns the child's metrics may fill (D48).
METRIC_COLUMNS = (
    "source_bytes", "http_status", "first_byte_s", "max_read_gap_s", "resumes",
    "download_s", "grayscale_s", "collar_s", "collar_fraction", "convert_s",
    "footprint_s", "zoom", "output_megapixels", "output_bytes",
)  # fmt: skip

#: The child's stderr lines a failed attempt's error keeps: the first ones and
#: the last ones. A faulthandler dump's headline, Python frames and innermost C
#: frames (where GDAL crashed) come first; a Python exception comes last.
STDERR_HEAD_LINES = 12
STDERR_TAIL_LINES = 8
#: Longest stderr line kept, in characters; longer ones are cut.
STDERR_LINE_MAX = 500
#: Most stderr read after the child exits (a grandchild could hold it open).
STDERR_DRAIN_MAX = 1 << 20

#: Child phase -> ``worker.phase``.
WORKER_PHASE = {
    "starting": "downloading",
    "download": "downloading",
    "grayscale": "converting",
    "collar": "converting",
    "convert": "converting",
    "footprint": "converting",
    "publish": "publishing",
}


@dataclass(frozen=True, slots=True)
class Timing:
    """The worker's clocks. Defaults are the decided values; tests shrink them."""

    #: Heartbeat at most this often during a job, and only after progress (D39).
    heartbeat_s: float = 10.0
    #: Poll for work this often while the queue is empty.
    idle_poll_s: float = 60.0
    #: Kill a child that reports no progress for this long (D39's stuck rule).
    stuck_s: float = 300.0
    #: ``faulthandler`` exits a parent whose loop stops for this long (D39).
    watchdog_s: float = 60.0
    #: Longest the loop waits before servicing the flag and the watchdog.
    tick_s: float = 1.0


@dataclass(frozen=True, slots=True)
class Claim:
    sheet: Sheet
    attempt_id: int


class LostDatabase(Exception):
    """The connection, the claim or the worker row is gone: abandon and exit."""


def code_version() -> str:
    """Package version plus the git commit when known: ``0.1.0+g1a2b3c4``."""
    sha = os.environ.get("ORTOPOL_GIT_SHA")
    if not sha:
        try:
            sha = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=Path(__file__).parent, capture_output=True, text=True, timeout=5,
                check=True,
            ).stdout.strip()  # fmt: skip
        except OSError, subprocess.SubprocessError:
            sha = ""
    return f"{__version__}+g{sha}" if sha else __version__


# --- SQL steps ------------------------------------------------------------------

_CLAIMABLE = """
SELECT s.id, s.status
FROM sheet s
WHERE (s.status = 'pending' AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= now()))
   OR (s.status = 'running' AND NOT EXISTS (
        SELECT 1 FROM pg_locks l
        WHERE l.locktype = 'advisory'
          AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND l.classid = (s.id >> 32)::oid
          AND l.objid = (s.id & 4294967295)::oid
          AND l.objsubid = 1))
LIMIT 1
FOR UPDATE SKIP LOCKED
"""

# D11 for a sheet whose worker died: its attempt counted at claim time, so the
# same transition as a transient failure. The reaper may not have run yet, so
# the death is noted here unless the reaper already explained it. Its notes
# start with the worker id; once it has deleted the row, ``claimed_by`` is NULL
# and its note is the one in place.
_RETURN_ORPHAN = """
UPDATE sheet s SET
  status = CASE WHEN s.attempts >= %(max)s THEN 'failed' ELSE 'pending' END,
  next_attempt_at = CASE WHEN s.attempts >= %(max)s THEN NULL
                         WHEN s.attempts <= 1 THEN now() + %(first)s
                         ELSE now() + %(second)s END,
  last_error = CASE
      WHEN s.claimed_by IS NULL
        OR starts_with(s.last_error, 'reaped: worker ' || s.claimed_by || ' ')
      THEN coalesce(s.last_error, 'worker ended without finishing')
      ELSE format('worker %%s on %%s ended without finishing', s.claimed_by,
                  (SELECT w.hostname FROM worker w WHERE w.id = s.claimed_by))
      END
    || CASE WHEN s.attempts >= %(max)s
            THEN format(' (gave up after %%s attempts)', s.attempts) ELSE '' END,
  claimed_by = NULL, updated_at = now()
WHERE s.id = %(id)s
RETURNING s.status, s.next_attempt_at, s.last_error
"""


def claim(
    conn: Connection, worker_id: uuid.UUID, hostname: str, code_ver: str, profile: str
) -> Claim | None:
    """Claim one sheet, or ``None`` if nothing is claimable (D39).

    The lock is looked up in ``pg_locks`` rather than tried in the ``WHERE``,
    which could lock more rows than ``LIMIT`` returns. No priority order.
    An orphaned ``running`` sheet (its worker died) isn't claimed: it goes
    back to ``pending`` with D11's wait, or to ``failed`` once its attempts are
    used up, so a sheet that kills workers can't take out the next one within
    seconds.
    """
    while True:
        locked: int | None = None
        orphan = False
        try:
            with conn.transaction():
                row = conn.execute(_CLAIMABLE).fetchone()
                if row is None:
                    return None
                sheet_id, status = row
                if not conn.execute(
                    "SELECT pg_try_advisory_lock(%s)", (sheet_id,)
                ).fetchone()[0]:
                    continue  # an owner appeared since the lookup
                locked = sheet_id
                if status == "running":
                    new_status, next_at, error = conn.execute(
                        _RETURN_ORPHAN,
                        {"max": MAX_ATTEMPTS, "first": RETRY_DELAYS[0],
                         "second": RETRY_DELAYS[1], "id": sheet_id},
                    ).fetchone()  # fmt: skip
                    orphan = True
                else:
                    sheet = (
                        conn.cursor(row_factory=class_row(Sheet))
                        .execute(
                            "UPDATE sheet SET status = 'running', claimed_by = %s,"
                            " attempts = attempts + 1, updated_at = now()"
                            " WHERE id = %s RETURNING *",
                            (worker_id, sheet_id),
                        )
                        .fetchone()
                    )
                    (attempt_id,) = conn.execute(
                        "INSERT INTO attempt (sheet_id, worker_id, hostname, code_version,"
                        " profile_version) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                        (sheet_id, worker_id, hostname, code_ver, profile),
                    ).fetchone()
        except BaseException:
            if locked is not None and not conn.closed:
                _unlock(conn, locked)
            raise
        if orphan:
            _unlock(conn, locked)
            log.info(
                "sheet %s: its worker died: %s; %s", sheet_id, error,
                "failed" if new_status == "failed"
                else f"pending again from {next_at:%Y-%m-%d %H:%M:%S %Z}",
            )  # fmt: skip
            continue
        return Claim(sheet, attempt_id)


def heartbeat(
    conn: Connection, worker_id: uuid.UUID, phase: str, progress: float | None
) -> None:
    """Write the heartbeat. A missing row means the reaper thought us dead."""
    cur = conn.execute(
        "UPDATE worker SET last_seen_at = now(), phase = %s, progress = %s WHERE id = %s",
        (phase, progress, worker_id),
    )
    if cur.rowcount == 0:
        raise LostDatabase("worker row is gone")


def close_attempt(
    conn: Connection, attempt_id: int, outcome: str, error: str | None, metrics: dict
) -> None:
    """Close an attempt with its outcome and metrics, unless already closed."""
    values = {k: metrics.get(k) for k in (*METRIC_COLUMNS, "peak_rss_mb", "cpu_s")}
    assignments = ", ".join(f"{k} = %({k})s" for k in values)
    conn.execute(
        f"UPDATE attempt SET outcome = %(outcome)s, error = %(error)s,"
        f" finished_at = now(), {assignments}"
        " WHERE id = %(attempt_id)s AND outcome IS NULL",
        values | {"outcome": outcome, "error": error, "attempt_id": attempt_id},
    )


def finish_ready(
    conn: Connection,
    c: Claim,
    worker_id: uuid.UUID,
    *,
    local_path: str,
    output_bytes: int,
    footprint_wkb: bytes,
    profile: str,
    metrics: dict,
) -> bool:
    """Publish: swap in all five output columns (D42) and close the attempt.

    False if the claim was lost; the file is then left for GC.
    """
    with conn.transaction():
        cur = conn.execute(
            "UPDATE sheet SET status = 'ready', claimed_by = NULL, last_error = NULL,"
            " next_attempt_at = NULL, local_path = %s, output_bytes = %s,"
            " geom_footprint = ST_Multi(ST_GeomFromWKB(%s, 4326)),"
            " profile_version = %s, processed_at = now(), updated_at = now()"
            " WHERE id = %s AND claimed_by = %s",
            (local_path, output_bytes, footprint_wkb, profile, c.sheet.id, worker_id),
        )
        if cur.rowcount == 0:
            return False
        close_attempt(conn, c.attempt_id, "ready", None, metrics)
    return True


def finish_skipped(
    conn: Connection, c: Claim, worker_id: uuid.UUID, metrics: dict
) -> bool:
    """Nothing valid to publish. A previously published COG is left serving."""
    with conn.transaction():
        cur = conn.execute(
            "UPDATE sheet SET status = 'skipped', claimed_by = NULL, last_error = NULL,"
            " next_attempt_at = NULL, updated_at = now()"
            " WHERE id = %s AND claimed_by = %s",
            (c.sheet.id, worker_id),
        )
        if cur.rowcount == 0:
            return False
        close_attempt(conn, c.attempt_id, "skipped", None, metrics)
    return True


def finish_failure(
    conn: Connection,
    c: Claim,
    worker_id: uuid.UUID,
    *,
    outcome: str,
    error: str,
    metrics: dict,
    retry_after_s: float | None = None,
) -> tuple[str, datetime | None] | None:
    """D11's transitions for every way a job can fail or be given back.

    Returns the sheet's new ``(status, next_attempt_at)``, or ``None`` if the
    claim was lost.

    * ``transient``: ``pending`` again after 10 min, then 1 h; ``failed`` once
      the attempts are used up;
    * ``permanent``: ``failed`` at once;
    * ``rate_limited`` and ``shutdown``: not the sheet's fault, so the attempt
      isn't counted; ``rate_limited`` waits ``retry_after_s``.
    """
    if outcome == "transient":
        sql = """
            UPDATE sheet SET
              status = CASE WHEN attempts >= %(max)s THEN 'failed' ELSE 'pending' END,
              next_attempt_at = CASE WHEN attempts >= %(max)s THEN NULL
                                     WHEN attempts <= 1 THEN now() + %(first)s
                                     ELSE now() + %(second)s END,
              last_error = %(error)s, claimed_by = NULL, updated_at = now()
            WHERE id = %(id)s AND claimed_by = %(me)s"""
    elif outcome == "permanent":
        sql = """
            UPDATE sheet SET status = 'failed', next_attempt_at = NULL,
              last_error = %(error)s, claimed_by = NULL, updated_at = now()
            WHERE id = %(id)s AND claimed_by = %(me)s"""
    elif outcome in ("rate_limited", "shutdown"):
        sql = """
            UPDATE sheet SET status = 'pending', attempts = attempts - 1,
              next_attempt_at = CASE WHEN %(wait)s::float8 IS NULL THEN NULL
                                     ELSE now() + make_interval(secs => %(wait)s) END,
              last_error = %(error)s, claimed_by = NULL, updated_at = now()
            WHERE id = %(id)s AND claimed_by = %(me)s"""
    else:
        raise ValueError(f"not a failure outcome: {outcome}")
    params = {
        "max": MAX_ATTEMPTS, "first": RETRY_DELAYS[0], "second": RETRY_DELAYS[1],
        "error": error, "id": c.sheet.id, "me": worker_id, "wait": retry_after_s,
    }  # fmt: skip
    with conn.transaction():
        row = conn.execute(
            sql + " RETURNING status, next_attempt_at", params
        ).fetchone()
        close_attempt(conn, c.attempt_id, outcome, error, metrics)
    return row


def _unlock(conn: Connection, sheet_id: int) -> None:
    conn.execute("SELECT pg_advisory_unlock(%s)", (sheet_id,))


# --- the process ----------------------------------------------------------------


@dataclass(slots=True)
class ChildOutcome:
    """How a child ended, as the parent saw it."""

    message: dict | None  # the final result/failure line, if one arrived
    reason: str | None  # "stuck" or "shutdown" when the parent killed it
    exit_code: int
    peak_rss_mb: int
    cpu_s: float
    phase: str
    #: The child's stderr as kept for a failed attempt's error (``_StderrRelay``).
    stderr: tuple[str, ...] = ()


class _StderrRelay:
    """The child's stderr, re-logged line by line with the job's ids.

    Keeps the first ``STDERR_HEAD_LINES`` and the last ``STDERR_TAIL_LINES`` so
    a crash's error can say why: a Python traceback, ``faulthandler``'s dump
    after a segfault (23 lines on Python 3.14, C stack included), a GDAL message.
    The parent reads the pipe in the same loop as stdout, so it never fills:
    a full pipe would block the child mid-write and look like a stall.
    """

    def __init__(self, jlog: logging.LoggerAdapter | logging.Logger) -> None:
        self.jlog = jlog
        self.partial = b""
        self.head: list[str] = []
        self.tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self.count = 0

    def kept(self) -> tuple[str, ...]:
        """The lines for the attempt's error, with a marker for any left out."""
        omitted = self.count - len(self.head) - len(self.tail)
        gap = (f"... {omitted} lines left out ...",) if omitted else ()
        return (*self.head, *gap, *self.tail)

    def feed(self, chunk: bytes) -> None:
        *lines, self.partial = (self.partial + chunk).split(b"\n")
        for line in lines:
            self._emit(line)
        if len(self.partial) > 4 * STDERR_LINE_MAX:  # a line without end
            self._emit(self.partial)
            self.partial = b""

    def drain(self, fd: int) -> None:
        """Read what's left once the child has exited, up to ``STDERR_DRAIN_MAX``."""
        left = STDERR_DRAIN_MAX
        while left > 0:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            self.feed(chunk)
            left -= len(chunk)
        if self.partial:
            self._emit(self.partial)
            self.partial = b""

    def _emit(self, raw: bytes) -> None:
        text = raw.decode(errors="replace").rstrip()
        if not text:
            return
        if len(text) > STDERR_LINE_MAX:
            text = text[:STDERR_LINE_MAX] + "…"
        self.count += 1
        if len(self.head) < STDERR_HEAD_LINES:
            self.head.append(text)
        else:
            self.tail.append(text)
        self.jlog.warning("child: %s", text)


class _JobLog(logging.LoggerAdapter):
    """Prefixes a job's lines with its sheet and attempt.

    The ids also go on each record as ``sheet_id`` and ``attempt_id``, so a
    structured formatter can emit them as fields without touching call sites.
    """

    def process(self, msg, kwargs):
        kwargs["extra"] = {**kwargs.get("extra", {}), **self.extra}
        return (
            f"sheet {self.extra['sheet_id']} attempt {self.extra['attempt_id']}: {msg}",
            kwargs,
        )


def _summary(metrics: dict) -> str:
    """The finish line's numbers, from whatever the attempt measured."""
    parts = [
        f"{label} {metrics[key]:.1f} s"
        for key, label in (
            ("download_s", "download"), ("grayscale_s", "grayscale"),
            ("collar_s", "collar"), ("convert_s", "convert"),
            ("footprint_s", "footprint"),
        )
        if metrics.get(key) is not None
    ]  # fmt: skip
    if metrics.get("source_bytes") is not None:
        parts.append(f"{metrics['source_bytes'] / 1e6:.0f} MB in")
    if metrics.get("zoom") is not None:
        parts.append(f"z{metrics['zoom']}")
    if metrics.get("output_megapixels") is not None:
        parts.append(f"{metrics['output_megapixels']:.0f} Mpx")
    if metrics.get("output_bytes") is not None:
        parts.append(f"{metrics['output_bytes'] / 1e6:.0f} MB out")
    parts.append(f"peak {metrics['peak_rss_mb']} MB, CPU {metrics['cpu_s']:.1f} s")
    return ", ".join(parts)


class Worker:
    """One worker process. ``run`` is the whole lifecycle; the rest are its steps."""

    def __init__(
        self,
        settings: Settings,
        *,
        timing: Timing = Timing(),
        child_command: list[str] | None = None,
        hostname: str | None = None,
    ) -> None:
        self.settings = settings
        self.timing = timing
        self.child_command = child_command or [
            sys.executable,
            "-m",
            "ortopol.processing.run",
        ]
        self.id = uuid.uuid4()
        self.hostname = hostname or socket.gethostname()
        self.code_version = code_version()
        self.profile = cog.profile_version(settings)
        self.conn: Connection | None = None
        self.stopping = False
        #: The signal that set ``stopping``, for the log.
        self.stop_signal: int | None = None
        #: Monotonic time until which downloads are paused after a 429 (D40).
        self.paused_until = 0.0
        #: Why the loop is waiting ("idle", "disk:tmp_dir", "disk:data_dir",
        #: "paused"), so a wait is logged
        #: when it starts and ends rather than on every poll.
        self.waiting: str | None = None

    # Lifecycle -----------------------------------------------------------------

    def run(self) -> int:
        """Start up, loop until a stop signal, shut down. The exit code."""
        self._install_signal_handlers()
        self._pet_watchdog()
        code = 1
        log.info(
            "worker %s starting on %s (pid %s): code %s, profile %s, tmp_dir %s, data_dir %s",
            self.id, self.hostname, os.getpid(), self.code_version, self.profile,
            self.settings.tmp_dir, self.settings.data_dir,
        )  # fmt: skip
        log.info(
            "watchdog armed: exit if the loop stalls for %.0f s", self.timing.watchdog_s
        )
        try:
            removed = storage.sweep_scratch(self.settings.tmp_dir)
            for path in removed:
                log.info("removed scratch left by a dead worker: %s", path)
            log.info(
                "swept %s: %d stale workspace(s) removed",
                self.settings.tmp_dir,
                len(removed),
            )
            self.start()
            if self.conn is None:
                return code
            while not self.stopping:
                self.step()
            name = signal.Signals(self.stop_signal).name if self.stop_signal else "stop"
            log.info("%s: shutting down", name)
            code = 0
            return code
        except (LostDatabase, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            # Never reconnect mid-job (D39): exit for the supervisor to restart.
            log.error("lost the database: %s; exiting for a restart", exc)
            return code
        finally:
            self.stop()
            log.info("worker %s stopped, exit code %d", self.id, code)

    def start(self) -> None:
        """Connect, refuse an unmigrated schema, register the ``worker`` row."""
        conn = connect(self.settings, application_name=str(self.id))
        log.info("connected to the database (backend pid %s)", conn.info.backend_pid)
        pending = migrate(conn, dry_run=True)
        if pending:
            log.error(
                "schema has pending migrations (%s); run `ortopol migrate` first",
                ", ".join(f"{m.version:04d}_{m.name}" for m in pending),
            )
            conn.close()
            return
        log.info("schema is up to date")
        self.register(conn)
        log.info("registered; looking for work")

    def register(self, conn: Connection) -> None:
        conn.execute(
            "INSERT INTO worker (id, hostname, os_pid, code_version, backend_pid)"
            " VALUES (%s, %s, %s, %s, pg_backend_pid())",
            (self.id, self.hostname, os.getpid(), self.code_version),
        )
        self.conn = conn

    def stop(self) -> None:
        """Delete our row and close the connection, if we still have one."""
        conn, self.conn = self.conn, None
        if conn is not None and not conn.closed:
            try:
                conn.execute("DELETE FROM worker WHERE id = %s", (self.id,))
                log.info("deleted the worker row")
            except psycopg.Error as exc:
                log.warning("could not delete the worker row: %s", exc)
            conn.close()
            log.info("disconnected")
        faulthandler.cancel_dump_traceback_later()

    def step(self) -> bool:
        """One pass of the main loop. True if a job ran."""
        self._pet_watchdog()
        if time.monotonic() < self.paused_until:
            self._wait(
                "paused",
                "downloads paused after a 429 for %.0f s more",
                self.paused_until - time.monotonic(),
            )
            self._sleep(
                min(self.timing.idle_poll_s, self.paused_until - time.monotonic())
            )
            return False
        if (short := self._short_of_space()) is not None:
            name, path, free, need = short
            self._wait(
                f"disk:{name}",
                "%.1f GB free in %s (%s), under the %.1f GB needed; not claiming",
                free / 1e9, name, path, need / 1e9,
                level=logging.WARNING,
            )  # fmt: skip
            heartbeat(self.conn, self.id, "idle", None)
            self._sleep(self.timing.idle_poll_s)
            return False
        c = claim(self.conn, self.id, self.hostname, self.code_version, self.profile)
        if c is None:
            self._wait(
                "idle",
                "nothing to claim; checking every %.0f s",
                self.timing.idle_poll_s,
            )
            heartbeat(self.conn, self.id, "idle", None)
            self._sleep(self.timing.idle_poll_s)
            return False
        if self.waiting is not None:
            log.info("done waiting (%s)", self.waiting)
            self.waiting = None
        try:
            self.run_job(c)
        finally:
            if self.conn is not None and not self.conn.closed:
                _unlock(self.conn, c.sheet.id)
                log.debug("released the lock on sheet %s", c.sheet.id)
                heartbeat(self.conn, self.id, "idle", None)
        return True

    # One job -------------------------------------------------------------------

    def run_job(self, c: Claim) -> None:
        sheet = c.sheet
        jlog = _JobLog(log, {"sheet_id": sheet.id, "attempt_id": c.attempt_id})
        local_path = storage.output_path(
            sheet.source, sheet.layer, sheet.godlo, sheet.id, c.attempt_id
        )
        jlog.info(
            "claimed %s %s (%s, %s m, %s MiB), attempt %d of %d",
            sheet.layer, sheet.godlo, sheet.kolor, sheet.piksel, sheet.wlk_pliku_mb,
            sheet.attempts, MAX_ATTEMPTS,
        )  # fmt: skip
        started = time.monotonic()
        heartbeat(self.conn, self.id, "downloading", None)
        with storage.workspace(self.settings) as workdir:
            jlog.debug("workspace %s", workdir)
            job = Job(
                url=sheet.url_do_pobrania,
                workdir=workdir,
                dest=(self.settings.data_dir / local_path).resolve(),
                piksel=sheet.piksel,
                wlk_pliku_mb=sheet.wlk_pliku_mb,
            )
            result = self.supervise(job, jlog)
        jlog.debug("workspace removed")
        self.record(c, result, str(local_path), jlog, time.monotonic() - started)

    def supervise(
        self, job: Job, jlog: logging.LoggerAdapter | None = None
    ) -> ChildOutcome:
        """Run the child to the end, or kill it when stuck or on a stop signal."""
        jlog = jlog or log
        proc = subprocess.Popen(
            [*self.child_command, job.to_json()],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        jlog.info("started child pid %s: %s", proc.pid, job.url)
        fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
        os.set_blocking(fd, False)
        os.set_blocking(err_fd, False)
        selector = selectors.DefaultSelector()
        selector.register(fd, selectors.EVENT_READ, "out")
        selector.register(err_fd, selectors.EVENT_READ, "err")
        stderr = _StderrRelay(jlog)
        buffer = b""
        final: dict | None = None
        reason: str | None = None
        phase = "starting"
        step: str | None = None
        progress: float | None = None
        last_progress = last_beat = phase_started = step_started = time.monotonic()
        beat_due = False
        eof = False

        def beat_if_due(now: float) -> None:
            # Only after progress: a timer would keep ticking while stuck.
            nonlocal last_beat, beat_due
            if beat_due and now - last_beat >= self.timing.heartbeat_s:
                heartbeat(
                    self.conn, self.id, WORKER_PHASE.get(phase, "converting"), progress
                )
                jlog.debug("heartbeat: %s, progress %s", phase, progress)
                last_beat, beat_due = now, False

        try:
            while True:
                self._pet_watchdog()
                eof = False
                for key, _ in selector.select(self.timing.tick_s):
                    chunk = os.read(key.fd, 65536)
                    if key.data == "err":
                        if chunk:
                            stderr.feed(chunk)
                        else:
                            selector.unregister(key.fd)  # closed; stop polling it
                        continue
                    eof = not chunk
                    buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                for line in lines:
                    message = _parse(line)
                    if message is None:
                        continue
                    if "result" in message or "failure" in message:
                        final = message
                        continue
                    now = last_progress = time.monotonic()
                    new_phase = message.get("phase", phase)
                    if message.get("total"):
                        progress = min(1.0, message["done"] / message["total"])
                    if new_phase != phase:
                        if phase != "starting":
                            jlog.info("%s done in %.1f s", phase, now - phase_started)
                        jlog.info("%s", new_phase)
                        phase, step, progress, beat_due = new_phase, None, None, False
                        phase_started = step_started = now
                        heartbeat(
                            self.conn,
                            self.id,
                            WORKER_PHASE.get(phase, "converting"),
                            None,
                        )
                        last_beat = now
                    else:
                        beat_due = True
                        # Per line, not per read: how lines batch into reads
                        # depends on scheduling, and the next line may change
                        # phase and reset progress before a per-read check.
                        beat_if_due(now)
                    if message.get("step") and message["step"] != step:
                        if step is not None:
                            jlog.info(
                                "%s: %s done in %.1f s", phase, step, now - step_started
                            )
                        step, step_started = message["step"], now
                        jlog.info("%s: %s", phase, step)
                now = time.monotonic()
                # Progress that arrived inside the interval, once the child goes
                # quiet long enough for it to fall due.
                beat_if_due(now)
                if eof:
                    break
                if self.stopping and final is None:
                    reason = "shutdown"
                    jlog.info("stop signal during %s: killing the child", phase)
                    proc.kill()
                    break
                if now - last_progress > self.timing.stuck_s:
                    reason = "stuck"
                    jlog.warning(
                        "no progress for %.0f s in %s: killing the child",
                        now - last_progress, phase,
                    )  # fmt: skip
                    proc.kill()
                    break
        finally:
            selector.close()
            if not eof and reason is None:
                proc.kill()  # leaving on an exception: never orphan the child
            # Reap with wait4, never poll() or wait(): those would reap it first
            # and lose its peak memory and CPU, which only wait4 reports (D48).
            _, status, usage = os.wait4(proc.pid, 0)
            proc.returncode = os.waitstatus_to_exitcode(status)
            proc.stdout.close()
            stderr.drain(err_fd)
            proc.stderr.close()
        outcome = ChildOutcome(
            message=final,
            reason=reason,
            exit_code=proc.returncode,
            peak_rss_mb=usage.ru_maxrss // 1024,
            cpu_s=usage.ru_utime + usage.ru_stime,
            phase=phase,
            stderr=stderr.kept(),
        )
        jlog.info(
            "child exited %s: peak %d MB, CPU %.1f s",
            f"with code {proc.returncode}" if proc.returncode >= 0
            else f"on signal {signal.Signals(-proc.returncode).name}",
            outcome.peak_rss_mb, outcome.cpu_s,
        )  # fmt: skip
        return outcome

    def record(
        self,
        c: Claim,
        out: ChildOutcome,
        local_path: str,
        jlog: logging.LoggerAdapter | None = None,
        elapsed_s: float | None = None,
    ) -> None:
        """Turn what the child did into the sheet's and the attempt's final state."""
        jlog = jlog or log
        took = f" in {elapsed_s:.1f} s" if elapsed_s is not None else ""
        body = (
            (out.message or {}).get("result")
            or (out.message or {}).get("failure")
            or {}
        )
        metrics = dict(body.get("metrics") or {}) | {
            "peak_rss_mb": out.peak_rss_mb,
            "cpu_s": out.cpu_s,
        }
        if out.message and "result" in out.message:
            if body["outcome"] == "ready":
                ok = finish_ready(
                    self.conn, c, self.id,
                    local_path=local_path,
                    output_bytes=body["output_bytes"],
                    footprint_wkb=bytes.fromhex(body["footprint_wkb"]),
                    profile=self.profile,
                    metrics=metrics,
                )  # fmt: skip
            else:
                ok = finish_skipped(self.conn, c, self.id, metrics)
            if ok:
                where = f" -> {local_path}" if body["outcome"] == "ready" else ""
                jlog.info(
                    "finished: %s%s%s (%s)",
                    body["outcome"],
                    took,
                    where,
                    _summary(metrics),
                )
            else:
                jlog.warning(
                    "finished: %s%s, but the claim was lost; output left for GC (%s)",
                    body["outcome"], took, _summary(metrics),
                )  # fmt: skip
            return
        if out.reason == "shutdown":
            outcome, error, wait = "shutdown", "stopped by a signal", None
        elif out.reason == "stuck":
            outcome = "transient"
            error = f"stuck: no progress for {self.timing.stuck_s:.0f} s in {out.phase}"
            wait = None
        elif out.message and "failure" in out.message:
            outcome, error = body["kind"], body["message"]
            wait = body.get("retry_after") if outcome == "rate_limited" else None
            if outcome == "rate_limited":
                self.paused_until = time.monotonic() + wait
                jlog.warning(
                    "429 from GUGiK: pausing this worker's downloads for %.0f s", wait
                )
        elif out.exit_code < 0:
            outcome = "transient"
            error = f"child killed by signal {-out.exit_code} in {out.phase}"
            wait = None
        else:
            outcome = "transient"
            error = f"child exited {out.exit_code} without a result in {out.phase}"
            wait = None
        # The stored error carries the child's stderr, so a crash says
        # why in the database too. Not for a shutdown or a 429: no fault there.
        stored = error
        if out.stderr and outcome not in ("shutdown", "rate_limited"):
            stored = f"{error}\nchild stderr:\n" + "\n".join(out.stderr)
        state = finish_failure(
            self.conn, c, self.id,
            outcome=outcome, error=stored, metrics=metrics, retry_after_s=wait,
        )  # fmt: skip
        if state is None:
            then = "the claim was lost; nothing changed"
        elif state[0] == "failed":
            then = "sheet failed"
        elif state[1] is None:
            then = "pending again now"
        else:
            then = f"pending again from {state[1]:%Y-%m-%d %H:%M:%S %Z}"
        level = (
            logging.INFO if outcome in ("shutdown", "rate_limited") else logging.WARNING
        )
        jlog.log(level, "finished: %s%s: %s; %s (%s)", outcome, took, error, then,
                 _summary(metrics))  # fmt: skip

    # Helpers -------------------------------------------------------------------

    def _wait(self, why: str, msg: str, *args, level: int = logging.INFO) -> None:
        """Log a wait when it begins, not on every poll."""
        if self.waiting != why:
            self.waiting = why
            log.log(level, msg, *args)

    def _short_of_space(self) -> tuple[str, Path, int, int] | None:
        """The first directory under its minimum free space, or None.

        Returns ``(setting name, path, free, needed)``. Both are created if
        missing, as the job would create them; on the VM a missing ``data_dir``
        means an unmounted volume, which the unit's ``RequiresMountsFor`` stops
        before the worker starts.
        """
        s = self.settings
        for name, path, need in (
            ("tmp_dir", s.tmp_dir, s.min_free_bytes),
            ("data_dir", s.data_dir, s.min_free_data_bytes),
        ):
            path.mkdir(parents=True, exist_ok=True)
            free = storage.free_bytes(path)
            if free < need:
                return name, path, free, need
        return None

    def _sleep(self, seconds: float) -> None:
        """Sleep in ticks, so the stop flag and the watchdog are serviced."""
        end = time.monotonic() + seconds
        while not self.stopping and (left := end - time.monotonic()) > 0:
            self._pet_watchdog()
            time.sleep(min(self.timing.tick_s, left))

    def _pet_watchdog(self) -> None:
        # Re-armed from the main loop only, never a thread: a thread would keep
        # it quiet while the loop it vouches for hangs (D39).
        faulthandler.dump_traceback_later(self.timing.watchdog_s, exit=True)

    def _install_signal_handlers(self) -> None:
        # Only flags: logging from a handler could deadlock on the logging
        # module's lock, if the signal lands while the main thread holds it.
        def handler(signum, frame):
            if self.stopping:
                os._exit(1)  # a second signal: leave the rest to the reaper
            self.stopping, self.stop_signal = True, signum

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, handler)


def _parse(line: bytes) -> dict | None:
    try:
        message = json.loads(line)
    except ValueError:
        log.warning("unparseable line from child: %r", line[:200])
        return None
    return message if isinstance(message, dict) else None
