"""The child process: one sheet from URL to published COG (Ingest steps 2-7).

    python -m ortopol.processing.run '<job json>'

Started by the worker's parent once per job (D39). It never touches the
database. It reports on stdout as JSON lines:

* progress: ``{"phase": ..., "bytes": n}`` from a thread sampling the growth of
  the workdir every ``SAMPLE_S``, or ``{"phase": ..., "done": d, "total": t}``
  from steps that know their total: bytes of the download (``Content-Length``)
  and of a cross-volume publish, strips of the grayscale and collar passes.
  During the conversion the sampler adds ``"step"``: which of GDAL's three
  passes is writing, from its temp files' names (``CONVERT_STEPS``). GDAL gives
  no total for any of them, so the conversion has no fraction. A line is
  written only when something moved, so silence means a stall and the
  parent's stuck rule can act on it;
* last, exactly one of ``{"result": {...}}`` or ``{"failure": {...}}``, each
  with the attempt's metrics (D48) as far as the job got.

stderr goes to the parent too, which logs each line tagged with the job and
keeps the last ones for the attempt's error.

If the parent dies, the next write fails with ``BrokenPipeError`` and the child
exits at once (measured: 0.05 s after a parent SIGKILL). It ignores SIGINT and
SIGTERM: only the parent decides when it dies, and a supervisor that signals the
whole process group or cgroup would otherwise kill it mid-write.
"""

import asyncio
import faulthandler
import json
import os
import signal
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

import rasterio
import shapely

from ortopol import zoom
from ortopol.config import get_settings
from ortopol.processing import cog, collar, footprint, grayscale, storage

# By name: the package re-exports the function ``download``, which shadows the module.
from ortopol.processing.download import DownloadStats, download, make_client
from ortopol.processing.failures import JobFailure, Permanent, RateLimited, Transient

#: How often the sampler thread looks at the workdir.
SAMPLE_S = 0.25

#: The COG driver's passes, keyed by the suffix of the file each one writes.
#: Measured on a z21 conversion: the warped copy, then the overviews, then the
#: output, each growing only during its own pass (the warp took ~75% of 1,045 s).
CONVERT_STEPS = (
    (".warped.tif.tmp", "warp"),
    (".ovr.tmp", "overviews"),
    (".partial", "write"),
)

#: TIFF and BigTIFF signatures, little- and big-endian (D45).
TIFF_MAGIC = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")


@dataclass(frozen=True, slots=True)
class Job:
    url: str
    workdir: Path
    #: Absolute path to publish to (``data_dir`` / ``storage.output_path``).
    dest: Path
    piksel: float | None
    wlk_pliku_mb: int | None

    @classmethod
    def from_json(cls, text: str) -> Job:
        d = json.loads(text)
        return cls(
            url=d["url"],
            workdir=Path(d["workdir"]),
            dest=Path(d["dest"]),
            piksel=d.get("piksel"),
            wlk_pliku_mb=d.get("wlk_pliku_mb"),
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "url": self.url,
                "workdir": str(self.workdir),
                "dest": str(self.dest),
                "piksel": self.piksel,
                "wlk_pliku_mb": self.wlk_pliku_mb,
            }
        )


class Reporter:
    """Writes JSON lines to stdout from several threads; dies with the parent."""

    def __init__(self, out=None, *, min_interval: float = SAMPLE_S) -> None:
        self._out = out or sys.stdout
        self._lock = threading.Lock()
        self._min_interval = min_interval
        self._last_fraction = float("-inf")  # the first always gets through
        self.phase = "starting"
        #: The conversion's current pass, set by the sampler.
        self.step: str | None = None

    def emit(self, message: dict) -> None:
        line = json.dumps(message) + "\n"
        with self._lock:
            try:
                self._out.write(line)
                self._out.flush()
            except BrokenPipeError:
                os._exit(3)  # the parent is gone

    def start_phase(self, phase: str) -> None:
        self.phase, self.step = phase, None
        self.emit({"phase": phase})

    def fraction(self, done: int, total: int | None) -> None:
        """Report ``done`` of ``total``, at most once per ``min_interval``.

        A download calls this once per network read, which at 100 MB/s would
        be thousands of lines a second. The last call (``done == total``)
        always gets through. Without a total there's nothing to report beyond
        the sampler's byte count.
        """
        if not total:
            return
        now = time.monotonic()
        if done < total and now - self._last_fraction < self._min_interval:
            return
        self._last_fraction = now
        self.emit({"phase": self.phase, "done": done, "total": total})


def _sample(reporter: Reporter, workdir: Path, stop: threading.Event) -> None:
    """Report the workdir's total size whenever it changes (D39's progress signal).

    rasterio releases the GIL during the copy, so this keeps running through a
    conversion: measured, files grew throughout all three of the COG driver's
    phases with no pause over 5 s.
    """
    last = -1
    sizes: dict[str, int] = {}
    while not stop.wait(SAMPLE_S):
        previous, sizes = sizes, {}
        try:
            with os.scandir(workdir) as entries:
                for entry in entries:
                    try:
                        sizes[entry.name] = entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        pass
        except FileNotFoundError:
            return
        total = sum(sizes.values())
        step = _convert_step(sizes, previous) if reporter.phase == "convert" else None
        if step is not None and step != reporter.step:
            reporter.step = step
        elif total == last:
            continue
        last = total
        message = {"phase": reporter.phase, "bytes": total}
        if reporter.step is not None:
            message["step"] = reporter.step
        reporter.emit(message)


def _convert_step(sizes: dict[str, int], previous: dict[str, int]) -> str | None:
    """The latest of GDAL's passes whose file grew since the last sample."""
    found = None
    for name, size in sizes.items():
        if size <= previous.get(name, -1):
            continue
        for rank, (suffix, step) in enumerate(CONVERT_STEPS):
            if name.endswith(suffix) and (found is None or rank > found[0]):
                found = (rank, step)
    return found and found[1]


def process(job: Job, reporter: Reporter) -> dict:
    """Run steps 2-7; return the result message. Raises ``JobFailure`` subclasses.

    ``metrics`` is filled in as steps complete and is attached to a failure too.
    """
    settings = get_settings()
    metrics: dict = {}
    try:
        return _process(job, reporter, settings, metrics)
    except JobFailure as exc:
        exc.metrics = metrics
        raise
    except Exception as exc:
        failure = Transient(f"{type(exc).__name__}: {exc}")
        failure.metrics = metrics
        raise failure from exc


def _process(job: Job, reporter: Reporter, settings, metrics: dict) -> dict:
    source = job.workdir / "source.tif"

    # 2. Download, then check what arrived (D45).
    reporter.start_phase("download")
    try:
        stats = asyncio.run(_download(job.url, source, reporter.fraction))
    except JobFailure as exc:
        metrics["http_status"] = exc.http_status
        raise
    metrics.update(
        source_bytes=stats.bytes,
        http_status=stats.http_status,
        first_byte_s=stats.first_byte_s,
        max_read_gap_s=stats.max_read_gap_s,
        resumes=stats.resumes,
        download_s=stats.seconds,
    )
    with source.open("rb") as fh:
        if fh.read(4) not in TIFF_MAGIC:
            raise Permanent(f"{job.url}: not a TIFF")
    if job.wlk_pliku_mb is not None and stats.bytes // 2**20 != job.wlk_pliku_mb:
        # The file behind the URL isn't the one indexed. Logged, not failed (D45).
        print(
            f"size mismatch: {stats.bytes // 2**20} MiB downloaded, index says "
            f"{job.wlk_pliku_mb}: {job.url}",
            file=sys.stderr,
            flush=True,
        )

    # 3. Single-band to RGB.
    reporter.start_phase("grayscale")
    t = time.monotonic()
    rgb = job.workdir / "source.rgb.tif"
    if grayscale.expand_to_rgb(source, rgb, progress=reporter.fraction):
        source.unlink()
        source = rgb
    metrics["grayscale_s"] = time.monotonic() - t

    # 4. Collar mask.
    reporter.start_phase("collar")
    t = time.monotonic()
    try:
        metrics["collar_fraction"] = collar.write_collar_mask(
            source, progress=reporter.fraction
        )
    except ValueError as exc:  # the source already has a mask: fail visibly
        raise Permanent(str(exc)) from exc
    metrics["collar_s"] = time.monotonic() - t

    # 5. Convert.
    reporter.start_phase("convert")
    t = time.monotonic()
    piksel = job.piksel
    if piksel is None:
        with rasterio.open(source) as ds:
            piksel = abs(ds.res[0])
    z = zoom.target_zoom(piksel)
    metrics["zoom"] = z
    out = job.workdir / "out.tif"
    cog.to_cog(source, out, settings, zoom_level=z)
    metrics["convert_s"] = time.monotonic() - t
    # Deterministic: the same source and settings give the same file, so a
    # retry can't help. Permanent, and visible in /status at the first sheet.
    if problems := cog.validate_cog(out, settings, zoom_level=z):
        raise Permanent("invalid COG: " + "; ".join(problems))
    with rasterio.open(out) as ds:
        metrics["output_megapixels"] = ds.width * ds.height / 1e6
    metrics["output_bytes"] = out.stat().st_size

    # 6. Footprint; nothing valid means nothing to publish.
    reporter.start_phase("footprint")
    t = time.monotonic()
    fp = footprint.extract(out)
    metrics["footprint_s"] = time.monotonic() - t
    if fp is None:
        return {"result": {"outcome": "skipped", "metrics": metrics}}

    # 7. Publish the file. The parent's UPDATE makes it live.
    reporter.start_phase("publish")
    storage.publish(out, job.dest, progress=reporter.fraction)
    return {
        "result": {
            "outcome": "ready",
            "output_bytes": metrics["output_bytes"],
            "footprint_wkb": shapely.to_wkb(fp, hex=True),
            "metrics": metrics,
        }
    }


async def _download(url: str, dest: Path, on_progress) -> DownloadStats:
    async with make_client() as client:
        return await download(client, url, dest, on_progress=on_progress)


def failure_message(exc: JobFailure) -> dict:
    kind = {RateLimited: "rate_limited", Permanent: "permanent"}.get(
        type(exc), "transient"
    )
    return {
        "failure": {
            "kind": kind,
            "message": str(exc),
            "retry_after": getattr(exc, "retry_after", None),
            "metrics": getattr(exc, "metrics", {}),
        }
    }


def main(argv: list[str] | None = None) -> int:
    # A segfault in GDAL then leaves a Python traceback on stderr, which the
    # parent keeps as the failed attempt's error.
    faulthandler.enable()
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    args = sys.argv[1:] if argv is None else argv
    job = Job.from_json(args[0])
    reporter = Reporter()
    stop = threading.Event()
    sampler = threading.Thread(
        target=_sample, args=(reporter, job.workdir, stop), daemon=True
    )
    sampler.start()
    try:
        message = process(job, reporter)
    except JobFailure as exc:
        if exc.__cause__ is not None:
            traceback.print_exception(exc.__cause__, file=sys.stderr)
        message = failure_message(exc)
    finally:
        stop.set()
        sampler.join()
    reporter.emit(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
