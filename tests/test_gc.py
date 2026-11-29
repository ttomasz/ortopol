"""``ortopol gc`` against a real schema and a data_dir on disk."""

import fcntl
import os
import time
import urllib.parse
import uuid
from pathlib import Path

import psycopg
import pytest
import shapely

from ortopol import cli, housekeeping
from ortopol.config import Settings, get_settings
from ortopol.db.locks import NAMESPACE, LockKey
from ortopol.db.migrate import migrate
from ortopol.processing import storage

SQUARE = shapely.Polygon([(20.0, 52.0), (20.1, 52.0), (20.1, 52.1), (20.0, 52.1)])
FOOTPRINT = shapely.MultiPolygon([SQUARE])
HOUR = 3600
DAY = 24 * HOUR


@pytest.fixture
def conn(connect_in_schema) -> psycopg.Connection:
    c = connect_in_schema()
    migrate(c)
    return c


@pytest.fixture
def settings(conn, database_url, tmp_path) -> Settings:
    schema = conn.execute("SELECT current_schema()").fetchone()[0]
    options = urllib.parse.quote(f"-c search_path={schema},public")
    return Settings(
        database_url=f"{database_url}?options={options}",
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
    )


def _sheet(conn) -> int:
    (sheet_id,) = conn.execute(
        "INSERT INTO sheet (source, layer, godlo, url_do_pobrania, geom_index)"
        " VALUES ('orto', 'gugik:l', 'N-34-1', %s, ST_GeomFromWKB(%s, 4326))"
        " RETURNING id",
        (f"https://example.invalid/{uuid.uuid4().hex}.tif", shapely.to_wkb(SQUARE)),
    ).fetchone()
    return sheet_id


def _attempt(conn, sheet_id: int, *, closed: bool = True) -> int:
    (attempt_id,) = conn.execute(
        "INSERT INTO attempt (sheet_id, worker_id, hostname, code_version,"
        "                     profile_version, finished_at, outcome)"
        " VALUES (%s, %s, 'h', 'dev', 'p-x',"
        "         CASE WHEN %s THEN now() END, CASE WHEN %s THEN 'ready' END)"
        " RETURNING id",
        (sheet_id, uuid.uuid4(), closed, closed),
    ).fetchone()
    return attempt_id


def _rel(sheet_id: int, attempt_id: int) -> str:
    return storage.output_path("orto", "gugik:l", "N-34-1", sheet_id, attempt_id).as_posix()


def _file(settings: Settings, rel: str, *, age: float) -> Path:
    path = settings.data_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 10)
    t = time.time() - age
    os.utime(path, (t, t))
    return path


def _publish(conn, sheet_id: int, rel: str, *, ago: float) -> None:
    conn.execute(
        "UPDATE sheet SET status = 'ready', local_path = %s, output_bytes = 10,"
        " geom_footprint = ST_GeomFromWKB(%s, 4326), profile_version = 'p-x',"
        " processed_at = now() - make_interval(secs => %s) WHERE id = %s",
        (rel, shapely.to_wkb(FOOTPRINT), ago, sheet_id),
    )


def _cog(conn, settings, sheet_id: int, *, age: float, closed: bool = True) -> Path:
    """A COG on disk for a new attempt of ``sheet_id``, published or not."""
    return _file(settings, _rel(sheet_id, _attempt(conn, sheet_id, closed=closed)), age=age)


def _replaced(conn, settings, *, replaced_ago: float) -> tuple[Path, Path]:
    """A sheet whose old COG was replaced ``replaced_ago`` seconds ago."""
    sheet_id = _sheet(conn)
    old = _cog(conn, settings, sheet_id, age=30 * DAY)
    new = _cog(conn, settings, sheet_id, age=replaced_ago)
    _publish(conn, sheet_id, new.relative_to(settings.data_dir).as_posix(), ago=replaced_ago)
    return old, new


def test_replaced_cog_goes_after_the_grace_period(conn, settings) -> None:
    old, new = _replaced(conn, settings, replaced_ago=2 * DAY)

    report = housekeeping.run(conn, settings)

    assert not old.exists() and new.exists()
    assert report.deleted == 1 and report.deleted_bytes == 10


def test_replaced_cog_stays_while_its_replacement_is_new(conn, settings) -> None:
    # The old file is a month old, but it stopped serving an hour ago.
    old, new = _replaced(conn, settings, replaced_ago=HOUR)

    housekeeping.run(conn, settings)

    assert old.exists() and new.exists()


def test_referenced_cog_is_never_deleted(conn, settings) -> None:
    sheet_id = _sheet(conn)
    path = _cog(conn, settings, sheet_id, age=300 * DAY)
    _publish(conn, sheet_id, path.relative_to(settings.data_dir).as_posix(), ago=300 * DAY)

    housekeeping.run(conn, settings)

    assert path.exists()


def test_orphan_of_a_closed_attempt_goes(conn, settings) -> None:
    # Published, then the worker died or lost its claim before the UPDATE.
    path = _cog(conn, settings, _sheet(conn), age=2 * DAY)

    housekeeping.run(conn, settings)

    assert not path.exists()


def test_orphan_of_an_open_attempt_stays(conn, settings) -> None:
    # Between publish and the finishing UPDATE, however long that takes.
    path = _cog(conn, settings, _sheet(conn), age=2 * DAY, closed=False)

    housekeeping.run(conn, settings)

    assert path.exists()


def test_young_orphan_stays(conn, settings) -> None:
    path = _cog(conn, settings, _sheet(conn), age=HOUR)

    housekeeping.run(conn, settings)

    assert path.exists()


def test_files_the_database_does_not_match_stay(conn, settings, caplog) -> None:
    a, b = _sheet(conn), _sheet(conn)
    no_sheet = _file(settings, _rel(999_999, _attempt(conn, a)), age=2 * DAY)
    no_attempt = _file(settings, _rel(a, 999_999), age=2 * DAY)
    wrong_sheet = _file(settings, _rel(b, _attempt(conn, a)), age=2 * DAY)

    report = housekeeping.run(conn, settings)

    assert no_sheet.exists() and no_attempt.exists() and wrong_sheet.exists()
    assert len(report.plan.unmatched) == 3
    assert "no matching sheet and attempt" in caplog.text


def test_unknown_files_stay(conn, settings) -> None:
    stray = _file(settings, "cog/orto/l/notes.txt", age=30 * DAY)
    outside = _file(settings, "backup.tif", age=30 * DAY)

    report = housekeeping.run(conn, settings)

    assert stray.exists() and outside.exists()
    assert report.plan.unknown == ["cog/orto/l/notes.txt"]


def test_stale_partial_goes_and_a_live_one_stays(conn, settings) -> None:
    stale = _file(settings, "cog/orto/l/N-34-1_1_1.tif.partial", age=2 * DAY)
    live = _file(settings, "cog/orto/l/N-34-1_1_2.tif.partial", age=60)

    housekeeping.run(conn, settings)

    assert not stale.exists() and live.exists()


def test_brake_stops_a_mass_delete_unless_forced(conn, settings, caplog) -> None:
    n = housekeeping.BRAKE_MIN + 1
    paths = [_cog(conn, settings, _sheet(conn), age=2 * DAY) for _ in range(n)]

    report = housekeeping.run(conn, settings)

    assert report.braked and report.deleted == 0
    assert all(p.exists() for p in paths)
    assert "refusing to delete" in caplog.text

    report = housekeeping.run(conn, settings, force=True)

    assert not report.braked and report.deleted == n
    assert not any(p.exists() for p in paths)


def test_dry_run_deletes_nothing(conn, settings) -> None:
    old, _ = _replaced(conn, settings, replaced_ago=2 * DAY)
    scratch = settings.tmp_dir / f"{storage.WORKSPACE_PREFIX}dead"
    scratch.mkdir(parents=True)

    report = housekeeping.run(conn, settings, dry_run=True)

    assert old.exists() and scratch.exists()
    assert [rel for rel, _ in report.plan.delete] == [
        old.relative_to(settings.data_dir).as_posix()
    ]
    assert report.scratch == [scratch] and report.deleted == 0


def test_sweeps_dead_workers_scratch(conn, settings) -> None:
    dead = settings.tmp_dir / f"{storage.WORKSPACE_PREFIX}dead"
    live = settings.tmp_dir / f"{storage.WORKSPACE_PREFIX}live"
    dead.mkdir(parents=True)
    live.mkdir()
    fd = os.open(live, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        report = housekeeping.run(conn, settings)
    finally:
        os.close(fd)

    assert not dead.exists() and live.exists()
    assert report.scratch == [dead]


def test_batches_cover_every_file(conn, settings, monkeypatch) -> None:
    monkeypatch.setattr(housekeeping, "BATCH", 2)
    paths = [_cog(conn, settings, _sheet(conn), age=2 * DAY) for _ in range(5)]

    report = housekeeping.run(conn, settings)

    assert report.deleted == 5 and not any(p.exists() for p in paths)


def test_missing_data_dir_is_nothing_to_do(conn, settings) -> None:
    report = housekeeping.run(conn, settings)

    assert report.plan.cogs_on_disk == 0 and report.deleted == 0


@pytest.fixture
def cli_settings(settings, monkeypatch):
    monkeypatch.setenv("ORTOPOL_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("ORTOPOL_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("ORTOPOL_TMP_DIR", str(settings.tmp_dir))
    get_settings.cache_clear()
    yield settings
    get_settings.cache_clear()


def test_cli_deletes_and_exits_zero(conn, cli_settings) -> None:
    old, new = _replaced(conn, cli_settings, replaced_ago=2 * DAY)

    assert cli.main(["gc"]) == 0
    assert not old.exists() and new.exists()


def test_cli_dry_run_prints_the_plan(conn, cli_settings, capsys) -> None:
    old, _ = _replaced(conn, cli_settings, replaced_ago=2 * DAY)

    assert cli.main(["gc", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert f"would delete {old.relative_to(cli_settings.data_dir).as_posix()}" in out
    assert old.exists()


def test_cli_exits_one_when_braked(conn, cli_settings) -> None:
    for _ in range(housekeeping.BRAKE_MIN + 1):
        _cog(conn, cli_settings, _sheet(conn), age=2 * DAY)

    assert cli.main(["gc"]) == 1
    assert cli.main(["gc", "--force"]) == 0


def test_cli_skips_while_another_gc_holds_the_lock(conn, cli_settings, caplog) -> None:
    old, _ = _replaced(conn, cli_settings, replaced_ago=2 * DAY)
    conn.execute("SELECT pg_advisory_lock(%s, %s)", (NAMESPACE, LockKey.GC))

    assert cli.main(["gc"]) == 0
    assert old.exists()
    assert "another gc is still running" in caplog.text
