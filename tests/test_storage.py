"""Scratch workspaces, the start-up sweep, publication across volumes, paths."""

import errno
import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ortopol.config import Settings
from ortopol.processing import storage


def test_output_path_is_unique_per_attempt() -> None:
    a = storage.output_path("orto", "gugik:SkorowidzOrtofomapy2020", "N-34-1", 7, 1)
    b = storage.output_path("orto", "gugik:SkorowidzOrtofomapy2020", "N-34-1", 7, 2)
    assert a == Path("cog/orto/SkorowidzOrtofomapy2020/N-34-1_7_1.tif") and a != b


def test_workspace_is_locked_and_removed(tmp_path: Path) -> None:
    settings = Settings(tmp_dir=tmp_path / "tmp")
    with storage.workspace(settings) as work:
        (work / "big.tif").write_bytes(b"x")
        fd = os.open(work, os.O_RDONLY)
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held by the workspace
        os.close(fd)
        assert storage.sweep_scratch(settings.tmp_dir) == []  # a live job is skipped
    assert not work.exists()


def test_sweep_removes_only_dead_workers_scratch(tmp_path: Path) -> None:
    live = tmp_path / "ortopol-live"
    dead = tmp_path / "ortopol-dead"
    other = tmp_path / "not-ours"
    for d in (live, dead, other):
        d.mkdir()
    # A separate process holds the live one's lock, as another worker would.
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY);"
         " fcntl.flock(fd, fcntl.LOCK_EX); print('ok', flush=True); time.sleep(30)",
         str(live)],
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert holder.stdout.readline().strip() == "ok"
        assert storage.sweep_scratch(tmp_path) == [dead]
        assert live.exists() and other.exists() and not dead.exists()
        holder.kill()
        holder.wait()
        assert storage.sweep_scratch(tmp_path) == [live]  # its owner died
    finally:
        holder.kill()


def test_publish_across_volumes_copies_then_renames(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "work" / "out.tif"
    src.parent.mkdir()
    src.write_bytes(b"cog" * 1000)
    dst = tmp_path / "data" / "cog" / "x.tif"
    real_replace = os.replace
    calls = []

    def replace(a, b):
        calls.append((Path(a), Path(b)))
        if Path(a) == src:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_replace(a, b)

    monkeypatch.setattr(storage.os, "replace", replace)
    monkeypatch.setattr(storage, "COPY_CHUNK", 1024)
    seen = []
    storage.publish(src, dst, progress=lambda done, total: seen.append((done, total)))
    assert seen == [(1024, 3000), (2048, 3000), (3000, 3000)]
    assert dst.read_bytes() == b"cog" * 1000 and not src.exists()
    assert calls[-1] == (dst.with_name("x.tif.partial"), dst)  # renamed into place
    assert not dst.with_name("x.tif.partial").exists()


def test_free_space_guard(tmp_path: Path) -> None:
    storage.ensure_free_space(tmp_path, 1)
    with pytest.raises(OSError) as exc:
        storage.ensure_free_space(tmp_path, 1 << 62)
    assert exc.value.errno == errno.ENOSPC
