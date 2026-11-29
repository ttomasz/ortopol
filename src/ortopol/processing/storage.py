"""Output layout, scratch workspaces, disk guards and publication.

See docs/architecture.md, "Worker lifecycle": each job works in its own
``TemporaryDirectory`` under ``tmp_dir``, owned by the parent and locked with
``flock``. A worker's start-up sweep deletes the directories of workers that
died without cleaning up, which are exactly the unlocked ones (measured: the
lock is busy while its holder runs and free once it is SIGKILLed).
"""

import errno
import fcntl
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ortopol.config import Settings

#: Prefix of every job workspace under ``tmp_dir``; the sweep only touches these.
WORKSPACE_PREFIX = "ortopol-"

#: Read size for a cross-volume publish.
COPY_CHUNK = 16 << 20


def output_path(
    source: str, layer: str, godlo: str, sheet_id: int, attempt_id: int
) -> Path:
    """Where a finished COG lives, relative to ``data_dir``.

    Unique per attempt (D39, D42): a reprocessed sheet's new COG never overwrites
    the one still serving, and a hung worker that wakes up can't clobber its
    successor's file. ``godlo`` is in the name for people, the ids make it unique.
    """
    layer_dir = layer.removeprefix("gugik:")
    return Path("cog") / source / layer_dir / f"{godlo}_{sheet_id}_{attempt_id}.tif"


def free_bytes(path: Path) -> int:
    """Free space on the filesystem holding ``path``."""
    return shutil.disk_usage(path).free


def ensure_free_space(path: Path, required: int) -> None:
    """Raise ``OSError(ENOSPC)`` if ``path`` has less than ``required`` bytes free.

    The worker checks before claiming (Ingest step 1), so a full disk leaves the
    sheet unclaimed rather than held by a worker that can't start it.
    """
    free = free_bytes(path)
    if free < required:
        raise OSError(errno.ENOSPC, f"{free} bytes free under {path}, need {required}")


@contextmanager
def workspace(settings: Settings) -> Iterator[Path]:
    """One job's scratch directory under ``tmp_dir``, removed on the way out.

    ``dir=tmp_dir`` is explicit: ``tempfile`` otherwise uses ``/tmp``, a RAM-backed
    tmpfs on current Debian and Fedora, and a job needs up to 12.5 GB. The ``flock``'s
    descriptor isn't inherited by the child (Python opens descriptors
    non-inheritable), so the lock is the parent's alone.
    """
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=settings.tmp_dir, prefix=WORKSPACE_PREFIX
    ) as name:
        fd = os.open(name, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield Path(name)
        finally:
            os.close(fd)


def sweep_scratch(tmp_dir: Path, *, dry_run: bool = False) -> list[Path]:
    """Delete workspaces left by dead workers on this machine; return them.

    A directory whose ``flock`` can be taken has no living owner. Live workers'
    directories are locked and skipped, so workers sharing ``tmp_dir`` are safe.
    ``dry_run`` returns what would go and deletes nothing.
    """
    removed: list[Path] = []
    if not tmp_dir.is_dir():
        return removed
    for entry in tmp_dir.iterdir():
        if not (entry.name.startswith(WORKSPACE_PREFIX) and entry.is_dir()):
            continue
        try:
            fd = os.open(entry, os.O_RDONLY)
        except FileNotFoundError:
            continue  # its owner finished meanwhile
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        else:
            if not dry_run:
                shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry)
        finally:
            os.close(fd)
    return removed


def publish(
    tmp: Path, dst: Path, *, progress: Callable[[int, int], None] | None = None
) -> None:
    """Move a finished COG into place so no reader ever sees a partial file.

    ``os.replace`` when ``tmp`` and ``dst`` share a filesystem. Across volumes
    (``tmp_dir`` and ``data_dir`` are meant to be separate, D2) that fails with
    ``EXDEV``, so copy to ``dst.partial``, fsync, then rename. Called from the
    child: a multi-GB copy is too slow for the parent's loop (D39).
    ``progress(done, total)`` is called after each chunk of a copy.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(tmp, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    partial = dst.with_name(dst.name + ".partial")
    try:
        total = tmp.stat().st_size
        done = 0
        with tmp.open("rb") as src, partial.open("wb") as out:
            while chunk := src.read(COPY_CHUNK):
                out.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
            out.flush()
            os.fsync(out.fileno())
        os.replace(partial, dst)
    finally:
        partial.unlink(missing_ok=True)
    tmp.unlink()
