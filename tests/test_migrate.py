import threading
from pathlib import Path

import pytest

from ortopol.db.migrate import MIGRATIONS_DIR, MigrationError, discover, migrate


def _write(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(exist_ok=True)
    for name, sql in files.items():
        (directory / name).write_text(sql)
    return directory


def _tables(conn) -> set[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_schema = current_schema()"
    ).fetchall()
    return {r[0] for r in rows}


# --- discovery, no database ---


def test_shipped_migrations_are_discovered() -> None:
    migrations = discover()
    assert [m.version for m in migrations] == list(range(1, len(migrations) + 1))
    assert migrations[0].name == "init"
    assert migrations[0].path.parent == MIGRATIONS_DIR


def test_badly_named_file_is_an_error(tmp_path: Path) -> None:
    _write(tmp_path, {"0001_init.sql": "", "2_oops.sql": ""})
    with pytest.raises(MigrationError, match="2_oops.sql"):
        discover(tmp_path)


def test_duplicate_version_is_an_error(tmp_path: Path) -> None:
    _write(tmp_path, {"0001_a.sql": "", "0001_b.sql": ""})
    with pytest.raises(MigrationError, match="version 1"):
        discover(tmp_path)


# --- applying, against PostGIS ---


def test_applies_once_then_is_a_no_op(connect_in_schema) -> None:
    conn = connect_in_schema()
    assert [m.name for m in migrate(conn, dry_run=True)] == ["init"]
    assert _tables(conn) == set()  # a dry run creates nothing, not even schema_migrations

    assert [m.name for m in migrate(conn)] == ["init"]
    assert {"sheet", "worker", "layer_watermark", "schema_migrations"} <= _tables(conn)
    assert migrate(conn) == []


def test_needs_autocommit(connect_in_schema) -> None:
    conn = connect_in_schema()
    conn.autocommit = False
    with pytest.raises(MigrationError, match="autocommit"):
        migrate(conn)


def test_failed_migration_leaves_nothing(connect_in_schema, tmp_path: Path) -> None:
    d = _write(
        tmp_path, {"0001_ok.sql": "CREATE TABLE a (x int);", "0002_bad.sql": "CREATE TABLE b (x int); SELECT 1/0;"}
    )
    conn = connect_in_schema()
    with pytest.raises(Exception, match="division by zero"):
        migrate(conn, directory=d)
    assert _tables(conn) == {"a", "schema_migrations"}
    assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [(1,)]


def test_edited_migration_is_refused(connect_in_schema, tmp_path: Path) -> None:
    d = _write(tmp_path, {"0001_a.sql": "CREATE TABLE a (x int);"})
    conn = connect_in_schema()
    migrate(conn, directory=d)
    (d / "0001_a.sql").write_text("CREATE TABLE a (x bigint);")
    with pytest.raises(MigrationError, match="edited"):
        migrate(conn, directory=d)


def test_unknown_applied_version_is_refused(connect_in_schema, tmp_path: Path) -> None:
    d = _write(tmp_path, {"0001_a.sql": "CREATE TABLE a (x int);", "0002_b.sql": "CREATE TABLE b (x int);"})
    conn = connect_in_schema()
    migrate(conn, directory=d)
    (d / "0002_b.sql").unlink()
    with pytest.raises(MigrationError, match=r"doesn't know: \[2\]"):
        migrate(conn, directory=d)


def test_out_of_order_migration_is_refused(connect_in_schema, tmp_path: Path) -> None:
    d = _write(tmp_path, {"0001_a.sql": "CREATE TABLE a (x int);", "0003_c.sql": "CREATE TABLE c (x int);"})
    conn = connect_in_schema()
    migrate(conn, directory=d)
    _write(d, {"0002_b.sql": "CREATE TABLE b (x int);"})
    with pytest.raises(MigrationError, match="0002_b.sql"):
        migrate(conn, directory=d)
    assert "b" not in _tables(conn)


def test_concurrent_runs_apply_each_migration_once(connect_in_schema, tmp_path: Path) -> None:
    # pg_sleep widens the window in which the second runner would race the first.
    d = _write(tmp_path, {"0001_a.sql": "SELECT pg_sleep(0.5); CREATE TABLE a (x int);"})
    conns = [connect_in_schema(), connect_in_schema()]
    results: list[list] = []
    threads = [
        threading.Thread(target=lambda c=c: results.append(migrate(c, directory=d)))
        for c in conns
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(len(r) for r in results) == [0, 1]
