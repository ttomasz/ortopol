"""The worker loop against real PostGIS, real child processes and a local HTTP
server standing in for GUGiK.

Each test runs its own schema (``connect_in_schema``). The worker connects with
``search_path`` set through the database URL, so it sees the same tables.
"""

import faulthandler
import itertools
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest
import rasterio
import shapely
from rasterio.transform import from_origin

from ortopol.config import Settings
from ortopol.db import geometry
from ortopol.db.connect import connect
from ortopol.db.migrate import migrate
from ortopol.worker import MAX_ATTEMPTS, Timing, Worker, claim

SQUARE = shapely.Polygon([(20.0, 52.0), (20.1, 52.0), (20.1, 52.1), (20.0, 52.1)])
FAST = Timing(heartbeat_s=0.2, idle_poll_s=0.2, stuck_s=300, watchdog_s=600, tick_s=0.1)


@pytest.fixture(autouse=True)
def _no_watchdog_left_behind():
    yield
    faulthandler.cancel_dump_traceback_later()


# --- fixtures -------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    files: dict[str, bytes] = {}

    def do_GET(self) -> None:
        parts = self.path.strip("/").split("/")
        if parts[0] == "status":
            self.send_response(int(parts[1]))
            if parts[1] == "429":
                self.send_header("Retry-After", "120")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = self.files.get(parts[-1])
        if body is None:
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture(scope="module")
def gugik(tmp_path_factory):
    """A local server: ``/files/<name>`` from ``_Handler.files``, ``/status/<code>``."""
    tmp = tmp_path_factory.mktemp("src")
    src = tmp / "sheet.tif"
    size = 400  # 100 m at 0.25 m
    data = np.random.default_rng(5).integers(40, 200, (3, size, size), np.uint8)
    data[:, :, :40] = 0  # a black collar on the west edge
    with rasterio.open(
        src, "w", driver="GTiff", width=size, height=size, count=3, dtype="uint8",
        crs="EPSG:2180", transform=from_origin(636000, 487000, 0.25, 0.25),
    ) as ds:  # fmt: skip
        ds.write(data)
    _Handler.files = {"sheet.tif": src.read_bytes(), "page.tif": b"<html>sorry</html>"}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def db(connect_in_schema):
    conn = connect_in_schema()
    migrate(conn)
    geometry.register(conn)
    return conn


@pytest.fixture
def settings(db, database_url, tmp_path) -> Settings:
    schema = db.execute("SELECT current_schema()").fetchone()[0]
    options = urllib.parse.quote(f"-c search_path={schema},public")
    return Settings(
        database_url=f"{database_url}?options={options}",
        tmp_dir=tmp_path / "tmp",
        data_dir=tmp_path / "data",
        min_free_bytes=1,
        min_free_data_bytes=1,
    )


def _worker(settings: Settings, **kwargs) -> Worker:
    w = Worker(settings, timing=kwargs.pop("timing", FAST), **kwargs)
    w.register(connect(settings, application_name=str(w.id)))
    return w


_GODLO = itertools.count(1)


def _sheet(db, url: str, **kw) -> int:
    cols = {"status": "pending", "piksel": 0.25, "akt_data": "2020-05-01",
            "godlo": f"N-34-{next(_GODLO)}"} | kw  # fmt: skip
    names = ", ".join(cols)
    marks = ", ".join(["%s"] * len(cols))
    (sheet_id,) = db.execute(
        f"INSERT INTO sheet (source, layer, url_do_pobrania, geom_index, {names})"
        f" VALUES ('orto', 'gugik:SkorowidzOrtofomapy2020', %s,"
        f" ST_GeomFromWKB(%s, 4326), {marks}) RETURNING id",
        (url, shapely.to_wkb(SQUARE), *cols.values()),
    ).fetchone()
    return sheet_id


def _row(db, sheet_id: int) -> dict:
    cur = db.execute("SELECT * FROM sheet WHERE id = %s", (sheet_id,))
    names = [d.name for d in cur.description]
    return dict(zip(names, cur.fetchone(), strict=True))


def _attempts(db, sheet_id: int) -> list[dict]:
    cur = db.execute("SELECT * FROM attempt WHERE sheet_id = %s ORDER BY id", (sheet_id,))
    names = [d.name for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def _lock_held(db, sheet_id: int) -> bool:
    return db.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
        " AND classid = (%(k)s::bigint >> 32)::oid AND objid = (%(k)s::bigint & 4294967295)::oid"
        " AND objsubid = 1"
        # pg_locks lists every database's locks, and other tests' sheets are id 1 too.
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))",
        {"k": sheet_id},
    ).fetchone()[0]


def _soon(expected: timedelta, actual: datetime) -> bool:
    delta = actual - datetime.now(timezone.utc)
    return expected - timedelta(seconds=30) < delta <= expected


# --- claim ----------------------------------------------------------------------


def test_claim_locks_counts_and_records(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    a, b = _worker(settings), _worker(settings)
    c = claim(a.conn, a.id, "h", "dev", "p-x")
    assert c is not None and c.sheet.id == sheet_id
    row = _row(db, sheet_id)
    assert (row["status"], row["attempts"], row["claimed_by"]) == ("running", 1, a.id)
    assert _lock_held(db, sheet_id)
    (attempt,) = _attempts(db, sheet_id)
    assert attempt["id"] == c.attempt_id and attempt["outcome"] is None
    assert claim(b.conn, b.id, "h", "dev", "p-x") is None  # locked by a


def test_claim_waits_for_next_attempt_at(db, settings, gugik) -> None:
    later = _sheet(db, f"{gugik}/x", next_attempt_at=datetime.now(timezone.utc) + timedelta(hours=1))
    w = _worker(settings)
    assert claim(w.conn, w.id, "h", "dev", "p-x") is None
    db.execute("UPDATE sheet SET next_attempt_at = now() - interval '1 s' WHERE id = %s", (later,))
    assert claim(w.conn, w.id, "h", "dev", "p-x").sheet.id == later


def test_orphaned_running_sheet_backs_off_like_a_transient_failure(
    db, settings, gugik
) -> None:
    """D11 applies to a sheet whose worker died: not claimed again at once."""
    dead = _worker(settings, hostname="spot-7")  # its row is left, as before the reaper
    first = _sheet(db, f"{gugik}/a", status="running", attempts=1, claimed_by=dead.id,
                   last_error="timed out")  # an earlier attempt's error  # fmt: skip
    second = _sheet(db, f"{gugik}/b", status="running", attempts=2, claimed_by=dead.id)
    reaped = _sheet(db, f"{gugik}/c", status="running", attempts=MAX_ATTEMPTS,
                    claimed_by=dead.id,
                    last_error=f"reaped: worker {dead.id} on spot-7 sent no heartbeat")  # fmt: skip
    after_reaper = _sheet(db, f"{gugik}/d", status="running", attempts=1,
                          last_error="worker x on y ended without finishing")  # fmt: skip
    w = _worker(settings)
    assert claim(w.conn, w.id, "h", "dev", "p-x") is None

    note = f"worker {dead.id} on spot-7 ended without finishing"
    row = _row(db, first)
    assert (row["status"], row["attempts"], row["claimed_by"]) == ("pending", 1, None)
    assert _soon(timedelta(minutes=10), row["next_attempt_at"])
    assert row["last_error"] == note
    row = _row(db, second)
    assert row["status"] == "pending" and _soon(timedelta(hours=1), row["next_attempt_at"])
    assert row["last_error"] == note
    row = _row(db, reaped)  # the reaper's note survives, with the verdict appended
    assert row["status"] == "failed" and row["next_attempt_at"] is None
    assert row["last_error"] == (
        f"reaped: worker {dead.id} on spot-7 sent no heartbeat (gave up after 3 attempts)"
    )
    row = _row(db, after_reaper)  # the reaper deleted the row and left its note
    assert row["status"] == "pending"
    assert row["last_error"] == "worker x on y ended without finishing"
    assert not any(_lock_held(db, s) for s in (first, second, reaped, after_reaper))
    assert _attempts(db, first) == []  # the claim opens no attempt for an orphan

    db.execute("UPDATE sheet SET next_attempt_at = now() WHERE id = %s", (first,))
    c = claim(w.conn, w.id, "h", "dev", "p-x")
    assert c.sheet.id == first and c.sheet.attempts == 2


# --- one job --------------------------------------------------------------------


def test_a_sheet_goes_from_url_to_published_cog(db, settings, gugik, caplog) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif", wlk_pliku_mb=0, godlo="N-34-1")
    w = _worker(settings)
    with caplog.at_level(logging.INFO, logger="ortopol.worker"):
        assert w.step()
    row = _row(db, sheet_id)
    assert row["status"] == "ready" and row["claimed_by"] is None
    assert row["profile_version"] == w.profile and row["processed_at"] is not None
    cog_path = settings.data_dir / row["local_path"]
    assert row["local_path"].startswith("cog/orto/SkorowidzOrtofomapy2020/N-34-1_")
    with rasterio.open(cog_path) as ds:
        assert ds.crs.to_epsg() == 3857 and ds.count == 4
    assert row["output_bytes"] == cog_path.stat().st_size
    assert row["geom_footprint"].is_valid and row["geom_footprint"].geom_type == "MultiPolygon"
    assert not _lock_held(db, sheet_id)
    assert list((settings.tmp_dir).iterdir()) == []  # workspace removed

    (a,) = _attempts(db, sheet_id)
    assert a["outcome"] == "ready" and a["error"] is None
    assert a["source_bytes"] == len(_Handler.files["sheet.tif"]) and a["http_status"] == 200
    assert a["zoom"] == 19 and a["output_megapixels"] > 0 and a["collar_fraction"] > 0
    assert a["convert_s"] > 0 and a["download_s"] > 0 and a["resumes"] == 0
    assert a["peak_rss_mb"] > 50 and a["cpu_s"] > 0  # from os.wait4
    assert db.execute("SELECT phase FROM worker WHERE id = %s", (w.id,)).fetchone() == ("idle",)

    # Each action is logged, tagged with the sheet and attempt, and so is the finish.
    job = [r for r in caplog.records if getattr(r, "sheet_id", None) == sheet_id]
    assert all(r.attempt_id == a["id"] for r in job)
    text = [r.getMessage().split(": ", 1)[1] for r in job]
    assert text[0].startswith("claimed gugik:SkorowidzOrtofomapy2020 N-34-1 ")
    assert text[0].endswith("attempt 1 of 3")
    assert text[1].startswith("started child pid ")
    for phase in ("download", "grayscale", "collar", "convert", "footprint", "publish"):
        assert phase in text
    assert any(t.startswith("download done in ") for t in text)
    assert any(t.startswith("convert: ") for t in text)  # a pass; a tiny sheet shows one
    assert text[-2].startswith("child exited with code 0: peak ")
    assert text[-1].startswith("finished: ready in ")
    assert f"-> {row['local_path']} (download " in text[-1] and "z19" in text[-1]


def test_heartbeat_follows_the_child(db, settings, gugik, monkeypatch) -> None:
    import ortopol.worker as worker_module

    beats: list[tuple[str, float | None]] = []
    real = worker_module.heartbeat

    def spy(conn, worker_id, phase, progress):
        beats.append((phase, progress))
        real(conn, worker_id, phase, progress)

    monkeypatch.setattr(worker_module, "heartbeat", spy)
    _sheet(db, f"{gugik}/files/sheet.tif")
    _worker(settings, timing=Timing(heartbeat_s=0.0, idle_poll_s=0.2, stuck_s=300,
                                    watchdog_s=600, tick_s=0.05)).step()  # fmt: skip
    phases = [p for p, _ in beats]
    # Every phase change is written, in order, and the job ends idle.
    seen = [p for i, p in enumerate(phases) if i == 0 or phases[i - 1] != p]
    assert seen == ["downloading", "converting", "publishing", "idle"]
    # The download reports its fraction from Content-Length; strip-counting
    # steps report theirs.
    assert ("downloading", 1.0) in beats
    assert any(p == "converting" and v is not None and 0 < v <= 1 for p, v in beats)


@pytest.mark.parametrize(
    ("path", "error"), [("files/missing.tif", "HTTP 404"), ("files/page.tif", "not a TIFF")]
)
def test_permanent_failures_fail_at_once(db, settings, gugik, path, error) -> None:
    sheet_id = _sheet(db, f"{gugik}/{path}")
    _worker(settings).step()
    row = _row(db, sheet_id)
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert error in row["last_error"]
    (a,) = _attempts(db, sheet_id)
    assert a["outcome"] == "permanent" and error in a["error"]


def test_transient_failures_back_off_then_fail(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/status/503")
    w = _worker(settings)
    w.step()
    row = _row(db, sheet_id)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert _soon(timedelta(minutes=10), row["next_attempt_at"])

    db.execute("UPDATE sheet SET next_attempt_at = now() WHERE id = %s", (sheet_id,))
    w.step()
    row = _row(db, sheet_id)
    assert (row["status"], row["attempts"]) == ("pending", 2)
    assert _soon(timedelta(hours=1), row["next_attempt_at"])

    db.execute("UPDATE sheet SET next_attempt_at = now() WHERE id = %s", (sheet_id,))
    w.step()
    row = _row(db, sheet_id)
    assert (row["status"], row["attempts"], row["next_attempt_at"]) == ("failed", 3, None)
    attempts = _attempts(db, sheet_id)
    assert [a["outcome"] for a in attempts] == ["transient"] * 3
    assert all(a["http_status"] == 503 for a in attempts)


def test_429_is_not_counted_and_pauses_downloads(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/status/429")
    w = _worker(settings)
    w.step()
    row = _row(db, sheet_id)
    assert (row["status"], row["attempts"]) == ("pending", 0)
    assert _soon(timedelta(seconds=120), row["next_attempt_at"])
    assert w.paused_until - time.monotonic() > 100
    (a,) = _attempts(db, sheet_id)
    assert a["outcome"] == "rate_limited" and a["http_status"] == 429


def test_stuck_child_is_killed(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    w = _worker(
        settings,
        timing=Timing(heartbeat_s=0.2, idle_poll_s=0.2, stuck_s=1.0, watchdog_s=600, tick_s=0.1),
        child_command=[sys.executable, "-c", "import time; time.sleep(60)"],
    )
    started = time.monotonic()
    w.step()
    assert time.monotonic() - started < 10
    row = _row(db, sheet_id)
    assert row["status"] == "pending" and row["last_error"].startswith("stuck: no progress")
    (a,) = _attempts(db, sheet_id)
    assert a["outcome"] == "transient" and a["peak_rss_mb"] > 0


def test_crashed_child_is_a_transient_failure(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    # -X faulthandler, as the real child enables it: the segfault leaves a dump.
    crash = "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"
    w = _worker(settings, child_command=[sys.executable, "-X", "faulthandler", "-c", crash])
    w.step()
    error = _row(db, sheet_id)["last_error"]
    lines = error.splitlines()
    assert lines[:3] == ["child killed by signal 11 in starting", "child stderr:",
                         "Fatal Python error: Segmentation fault"]  # fmt: skip
    assert '  File "<string>", line 1 in <module>' in lines  # the Python frame
    assert any(line.startswith("... ") and line.endswith(" lines left out ...") for line in lines)


def test_child_stderr_is_logged_with_the_job_and_kept_on_failure(
    db, settings, gugik, caplog
) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    script = (
        "import sys\n"
        "for i in range(30): print(f'line {i}', file=sys.stderr)\n"
        "raise SystemExit(2)"
    )
    w = _worker(settings, child_command=[sys.executable, "-c", script])
    with caplog.at_level(logging.INFO, logger="ortopol.worker"):
        w.step()
    (attempt,) = _attempts(db, sheet_id)
    relayed = [r for r in caplog.records if "child: line" in r.getMessage()]
    assert len(relayed) == 30
    assert all(r.sheet_id == sheet_id and r.attempt_id == attempt["id"] for r in relayed)
    assert relayed[0].levelno == logging.WARNING
    error = _row(db, sheet_id)["last_error"]
    # The first 12 and the last 8 lines, after the parent's own explanation.
    assert error.splitlines() == [
        "child exited 2 without a result in starting",
        "child stderr:",
        *(f"line {i}" for i in range(12)),
        "... 10 lines left out ...",
        *(f"line {i}" for i in range(22, 30)),
    ]
    assert attempt["error"] == error
    # The finish line in the log stays one line: the tail was logged already.
    (finish,) = [r for r in caplog.records if "finished:" in r.getMessage()]
    assert "\n" not in finish.getMessage()


def test_a_flood_on_stderr_never_blocks_the_child(db, settings, gugik) -> None:
    """Far more than a pipe buffer (64 KB): undrained, the child would block on
    its write and the stuck rule would kill it instead of it exiting."""
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    script = "import sys\nsys.stderr.write(('x' * 99 + '\\n') * 20000)\nraise SystemExit(3)"
    w = _worker(
        settings,
        timing=Timing(heartbeat_s=0.2, idle_poll_s=0.2, stuck_s=5, watchdog_s=600, tick_s=0.1),
        child_command=[sys.executable, "-c", script],
    )
    logging.getLogger("ortopol.worker").setLevel(logging.ERROR)  # 20,000 relayed lines
    try:
        w.step()
    finally:
        logging.getLogger("ortopol.worker").setLevel(logging.NOTSET)
    assert _row(db, sheet_id)["last_error"].startswith("child exited 3 without a result")


def test_stop_signal_gives_the_sheet_back(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    w = _worker(settings, child_command=[sys.executable, "-c", "import time; time.sleep(60)"])
    threading.Timer(0.5, lambda: setattr(w, "stopping", True)).start()
    w.step()
    row = _row(db, sheet_id)
    assert (row["status"], row["attempts"], row["next_attempt_at"]) == ("pending", 0, None)
    (a,) = _attempts(db, sheet_id)
    assert a["outcome"] == "shutdown"
    assert not _lock_held(db, sheet_id)


def test_lost_claim_changes_nothing(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    w = _worker(settings)

    def reaper_strikes():
        # What the reaper does to a worker it decides is hung.
        db.execute("UPDATE sheet SET claimed_by = NULL WHERE id = %s", (sheet_id,))
        db.execute(
            "UPDATE attempt SET outcome = 'reaped', finished_at = now() WHERE sheet_id = %s",
            (sheet_id,),
        )

    threading.Timer(0.3, reaper_strikes).start()
    w.step()
    row = _row(db, sheet_id)
    assert row["status"] == "running" and row["local_path"] is None
    (a,) = _attempts(db, sheet_id)
    assert a["outcome"] == "reaped" and a["peak_rss_mb"] is None  # left as the reaper set it
    assert list((settings.data_dir / "cog").rglob("*.tif"))  # the file is left for GC


@pytest.mark.parametrize(
    ("setting", "waiting"),
    [("min_free_bytes", "disk:tmp_dir"), ("min_free_data_bytes", "disk:data_dir")],
)
def test_no_claim_without_free_space(db, settings, gugik, setting, waiting) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    w = _worker(settings.model_copy(update={setting: 1 << 60}))
    assert not w.step()
    assert w.waiting == waiting
    assert _row(db, sheet_id)["status"] == "pending"


# --- the process ----------------------------------------------------------------


def _start(settings: Settings, **env) -> subprocess.Popen:
    environ = os.environ | {
        "ORTOPOL_DATABASE_URL": settings.database_url,
        "ORTOPOL_TMP_DIR": str(settings.tmp_dir),
        "ORTOPOL_DATA_DIR": str(settings.data_dir),
        "ORTOPOL_MIN_FREE_BYTES": "1",
        "ORTOPOL_MIN_FREE_DATA_BYTES": "1",
    } | env
    return subprocess.Popen(
        [sys.executable, "-m", "ortopol", "worker"], env=environ,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )  # fmt: skip


def _wait_for(predicate, timeout: float = 30.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def test_worker_process_runs_a_job_and_stops_on_sigterm(db, settings, gugik) -> None:
    sheet_id = _sheet(db, f"{gugik}/files/sheet.tif")
    stale = settings.tmp_dir / "ortopol-left-by-a-dead-worker"
    stale.mkdir(parents=True)
    proc = _start(settings)
    try:
        _wait_for(lambda: _row(db, sheet_id)["status"] == "ready")
        assert not stale.exists()  # swept at start-up
        (worker_id,) = db.execute("SELECT id FROM worker").fetchone()
        assert _attempts(db, sheet_id)[0]["worker_id"] == worker_id
        proc.send_signal(signal.SIGTERM)  # while idle, polling for work
        assert proc.wait(timeout=10) == 0, proc.stdout.read()
    finally:
        proc.kill()
    assert db.execute("SELECT count(*) FROM worker").fetchone() == (0,)


def test_worker_process_refuses_an_unmigrated_schema(connect_in_schema, database_url, tmp_path) -> None:
    conn = connect_in_schema()  # an empty schema: nothing migrated
    schema = conn.execute("SELECT current_schema()").fetchone()[0]
    options = urllib.parse.quote(f"-c search_path={schema},public")
    settings = Settings(
        database_url=f"{database_url}?options={options}",
        tmp_dir=tmp_path / "tmp", data_dir=tmp_path / "data",
    )  # fmt: skip
    proc = _start(settings)
    assert proc.wait(timeout=30) == 1
    assert "pending migrations" in proc.stdout.read()


def test_job_spec_round_trips(tmp_path: Path) -> None:
    from ortopol.processing.run import Job

    job = Job("https://x/y.tif", tmp_path, tmp_path / "out.tif", 0.25, None)
    assert Job.from_json(job.to_json()) == job
    assert json.loads(job.to_json())["piksel"] == 0.25
