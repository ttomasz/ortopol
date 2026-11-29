"""Daily housekeeping, ``ortopol gc``: delete outputs nothing serves any more.

Retention (D3) is "keep everything", so what goes is only what no sheet points
to. Three kinds, all under ``data_dir``, plus scratch under ``tmp_dir``:

* **Replaced COGs.** Reprocessing publishes a new file and swaps
  ``sheet.local_path`` to it (D42); the old file keeps no reference.
* **Orphans.** A job that published its file and died before the finishing
  ``UPDATE``, or a worker that finished after losing its claim, leaves a file no
  row has ever referenced.
* **``*.partial`` files** of a copy between volumes that was SIGKILLed
  (``storage.publish``), as when a remote worker publishes over sshfs.
* **Scratch** left in this machine's ``tmp_dir`` by workers that died. The next
  worker start sweeps it too; ``gc`` covers a machine where none starts.

A COG's name carries its ids (``storage.output_path``), so a file needs no
state of its own. One is deleted only when all of these hold:

* its sheet and attempt exist, and the attempt is that sheet's. If not, the
  database isn't the one these files belong to, and nothing is touched;
* its sheet's ``local_path`` isn't this file;
* its attempt is closed. An open one may be between publishing the file and
  the ``UPDATE`` that references it;
* the file's mtime **and** its sheet's ``processed_at`` are older than
  ``gc_grace``. mtime alone isn't enough: it's when the file was published, not
  when it was replaced. ``processed_at`` is when the current file replaced the
  previous one, so it bounds every older file of that sheet. The grace lets
  requests that read the old path a moment ago finish on it.

A closed attempt never becomes the published one: the finishing ``UPDATE``
requires the worker's claim, which closing the attempt has ended (D39). So a
file found deletable can't gain a reference before it is unlinked.

As a brake against a misconfigured run, ``gc`` deletes nothing when it would
delete more than ``BRAKE_FRACTION`` of the COGs on disk (and more than
``BRAKE_MIN``), unless forced.
"""

import logging
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from psycopg import Connection

from ortopol.config import Settings
from ortopol.processing import storage

log = logging.getLogger(__name__)

#: Only this subtree of ``data_dir`` is ours to delete from.
COG_DIR = "cog"

#: ``{godlo}_{sheet_id}_{attempt_id}.tif``; godło itself may contain ``_``.
COG_NAME = re.compile(r"(?P<godlo>.+)_(?P<sheet_id>\d+)_(?P<attempt_id>\d+)\.tif")

PARTIAL_SUFFIX = ".partial"

#: Files looked up per query.
BATCH = 5000

#: Refuse a run that would delete more than this share of the COGs on disk...
BRAKE_FRACTION = 0.25
#: ...and more than this many. Small trees (tests, a fresh deployment) can
#: legitimately lose a quarter of their files to one reprocess.
BRAKE_MIN = 50

_LOOKUP = """
SELECT f.path, f.sheet_id, s.id IS NOT NULL, a.sheet_id,
       s.local_path IS NOT DISTINCT FROM f.path,
       a.outcome IS NOT NULL,
       s.processed_at >= now() - %(grace)s
FROM unnest(%(paths)s::text[], %(sheet_ids)s::bigint[], %(attempt_ids)s::bigint[])
     AS f(path, sheet_id, attempt_id)
LEFT JOIN sheet s ON s.id = f.sheet_id
LEFT JOIN attempt a ON a.id = f.attempt_id
"""


@dataclass(frozen=True)
class _File:
    rel: str  # relative to data_dir, as ``sheet.local_path`` stores it
    size: int
    mtime: float


@dataclass
class Plan:
    """What a run found; ``delete`` is decided, nothing is removed yet."""

    cogs_on_disk: int = 0
    #: COGs and ``.partial`` files to delete, relative to ``data_dir``.
    delete: list[tuple[str, int]] = field(default_factory=list)
    #: Kept because the database doesn't match them: logged, never deleted.
    unmatched: list[str] = field(default_factory=list)
    #: Not ours by name: logged, never deleted.
    unknown: list[str] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        return sum(size for _, size in self.delete)

    @property
    def cogs_to_delete(self) -> int:
        return sum(1 for rel, _ in self.delete if rel.endswith(".tif"))

    def braked(self) -> bool:
        n = self.cogs_to_delete
        return n > BRAKE_MIN and n > BRAKE_FRACTION * self.cogs_on_disk


def _walk(root: Path, data_dir: Path) -> Iterator[_File]:
    """Every regular file under ``root``, without following symlinks."""
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            yield from _walk(Path(entry.path), data_dir)
        elif entry.is_file(follow_symlinks=False):
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue  # deleted meanwhile
            rel = Path(entry.path).relative_to(data_dir).as_posix()
            yield _File(rel, st.st_size, st.st_mtime)


def plan(conn: Connection, data_dir: Path, grace: timedelta) -> Plan:
    """Decide what to delete under ``data_dir``; touch nothing."""
    result = Plan()
    cutoff = time.time() - grace.total_seconds()
    batch: list[tuple[_File, int, int]] = []

    def lookup() -> None:
        sizes = {f.rel: f.size for f, _, _ in batch}
        rows = conn.execute(
            _LOOKUP,
            {
                "grace": grace,
                "paths": [f.rel for f, _, _ in batch],
                "sheet_ids": [s for _, s, _ in batch],
                "attempt_ids": [a for _, _, a in batch],
            },
        ).fetchall()
        for rel, sheet_id, sheet_exists, attempt_sheet, referenced, closed, recent in rows:
            if not sheet_exists or attempt_sheet != sheet_id:
                result.unmatched.append(rel)
            elif closed and not referenced and not recent:
                result.delete.append((rel, sizes[rel]))
        batch.clear()

    for f in _walk(data_dir / COG_DIR, data_dir):
        name = f.rel.rsplit("/", 1)[-1]
        if name.endswith(PARTIAL_SUFFIX):
            # A live copy keeps writing to it, so its mtime stays recent.
            if f.mtime < cutoff:
                result.delete.append((f.rel, f.size))
            continue
        m = COG_NAME.fullmatch(name)
        if not m:
            result.unknown.append(f.rel)
            continue
        result.cogs_on_disk += 1
        if f.mtime >= cutoff:
            continue  # too new to be anything but in use
        batch.append((f, int(m["sheet_id"]), int(m["attempt_id"])))
        if len(batch) >= BATCH:
            lookup()
    if batch:
        lookup()
    return result


@dataclass
class Report:
    plan: Plan
    deleted: int = 0
    deleted_bytes: int = 0
    failed: int = 0
    scratch: list[Path] = field(default_factory=list)
    braked: bool = False


def run(
    conn: Connection, settings: Settings, *, dry_run: bool = False, force: bool = False
) -> Report:
    """One housekeeping pass. The caller holds ``LockKey.GC``."""
    data_dir = settings.data_dir
    p = plan(conn, data_dir, settings.gc_grace)
    report = Report(p)
    for rel in p.unmatched:
        log.warning("kept %s: no matching sheet and attempt in the database", rel)
    for rel in p.unknown:
        log.warning("kept %s: not a name gc knows", rel)

    if p.braked() and not force:
        report.braked = True
        log.error(
            "refusing to delete %d of %d COGs (more than %d%%); check data_dir and"
            " the database, then run with --force",
            p.cogs_to_delete, p.cogs_on_disk, round(BRAKE_FRACTION * 100),
        )
    elif not dry_run:
        for rel, size in p.delete:
            try:
                (data_dir / rel).unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                report.failed += 1
                log.error("could not delete %s: %s", rel, exc)
                continue
            report.deleted += 1
            report.deleted_bytes += size
            log.info("deleted %s (%d bytes)", rel, size)

    report.scratch = storage.sweep_scratch(settings.tmp_dir, dry_run=dry_run)
    if dry_run:
        return report
    for path in report.scratch:
        log.info("deleted scratch %s", path)
    # Silent when there was nothing to do, like the reaper.
    if report.deleted or report.scratch or report.failed:
        log.info(
            "gc: deleted %d files (%.1f GB) of %d COGs on disk, %d scratch"
            " directories, %d failures",
            report.deleted, report.deleted_bytes / 1e9, p.cogs_on_disk,
            len(report.scratch), report.failed,
        )
    return report
