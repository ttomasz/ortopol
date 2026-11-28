"""Fixtures for tests that need a real PostGIS.

The server is ``ORTOPOL_TEST_DATABASE_URL``, falling back to
``ORTOPOL_DATABASE_URL``. The devcontainer points the first at ``db-test``, a
PostGIS kept in RAM with fsync off, so tests leave the dev database alone and
write nothing to disk.

Each test gets its own database, cloned from a template that has PostGIS and
nothing else, so tests can run in parallel (``pytest -n auto``) and alongside
other runs on the same server. A schema alone isn't enough: advisory locks,
which own sheets (D39) and serialise migrations, are per database.

Inside its database a test works in a fresh schema, first on ``search_path``
with ``public`` after it for PostGIS's types and functions. The schema keeps
``public``'s ``spatial_ref_sys`` out of what the test sees, so a migration test
starts from a truly empty schema.

Names, on the server:

- ``ortopol_testtpl_postgis_<version>``: the template. Built once, by whichever
  run needs it first, and kept. ``IS_TEMPLATE`` and ``ALLOW_CONNECTIONS false``,
  since a clone fails while anything is connected to its source. To drop it,
  ``ALTER DATABASE … IS_TEMPLATE false`` first.
- ``ortopol_test_<pid>_<hex>``: one per test. ``<pid>`` is the backend pid of
  the creating run's admin session, which lives as long as the run. A run killed
  before its teardown leaves its databases behind, and the next run drops those
  whose pid has no live backend.

When a test database is dropped depends on the server. With fsync off, right
after its test. With fsync on, as on the dev server, when the run (each xdist
process) ends: dropping waits for a checkpoint, which there flushes every clone
made since the last one, and checkpoints run one at a time. Dropped per test
under ``-n 12``, the drops queued behind each other and stalled the server long
enough for 2 s connects to time out; at the end one checkpoint serves every
drop (measured: 1.5 s for the first drop after 12 clones, 34 ms for the next 11
together), at a cost of 15 MB of disk per test until the run ends.

Tests using these fixtures are skipped when the fallback server isn't
reachable, and fail when ``ORTOPOL_TEST_DATABASE_URL``'s isn't.
"""

import os
import re
import urllib.parse
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import psycopg
import pytest
from psycopg import sql

from ortopol.config import get_settings

_OWNED = re.compile(r"ortopol_test_(\d+)_[0-9a-f]+")


def _with_dbname(url: str, dbname: str) -> str:
    """``url`` pointing at ``dbname``, still a URL so tests can append a query."""
    return urllib.parse.urlsplit(url)._replace(path=f"/{dbname}").geturl()


def _drop(admin: psycopg.Connection, dbname: str) -> None:
    admin.execute(
        sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
            sql.Identifier(dbname)
        )
    )


def _ensure_template(admin: psycopg.Connection, url: str) -> str:
    """Name of the PostGIS template, building it if this server has none yet."""
    (version,) = admin.execute(
        "SELECT default_version FROM pg_available_extensions WHERE name = 'postgis'"
    ).fetchone()
    template = "ortopol_testtpl_postgis_" + re.sub(r"\W", "_", version)
    if admin.execute(
        "SELECT 1 FROM pg_database WHERE datname = %s", (template,)
    ).fetchone():
        return template
    # Build under a name of our own, then rename: a run that sees the template
    # can clone it straight away, which it couldn't while we were connected.
    build = f"ortopol_test_{admin.info.backend_pid}_{uuid.uuid4().hex[:12]}"
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(build)))
    try:
        with psycopg.connect(_with_dbname(url, build), autocommit=True) as conn:
            conn.execute("CREATE EXTENSION postgis")
        admin.execute(
            sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                sql.Identifier(build), sql.Identifier(template)
            )
        )
    except psycopg.errors.DuplicateDatabase:
        pass  # another run got there first; use theirs
    finally:
        _drop(admin, build)  # a no-op once renamed
    admin.execute(
        sql.SQL(
            "ALTER DATABASE {} WITH IS_TEMPLATE true ALLOW_CONNECTIONS false"
        ).format(sql.Identifier(template))
    )
    return template


def _drop_orphans(admin: psycopg.Connection) -> None:
    """Drop test databases whose creating run is gone (killed before teardown)."""
    names = admin.execute(
        "SELECT datname FROM pg_database WHERE datname LIKE 'ortopol\\_test\\_%'"
    ).fetchall()
    # Sessions second: a listed database's creator connected before creating it,
    # so it shows here if it's still alive. The other order could drop the
    # database of a run that started in between.
    live = {pid for (pid,) in admin.execute("SELECT pid FROM pg_stat_activity")}
    for (dbname,) in names:
        m = _OWNED.fullmatch(dbname)
        if m and int(m[1]) not in live:
            _drop(admin, dbname)


@dataclass
class _Server:
    url: str
    admin: psycopg.Connection
    template: str
    #: fsync on: drop test databases at the end of the run, not after each test.
    durable: bool
    #: Databases left for the end of the run.
    deferred: list[str] = field(default_factory=list)


@pytest.fixture(scope="session")
def _server() -> Iterator[_Server]:
    test_url = os.environ.get("ORTOPOL_TEST_DATABASE_URL")
    url = test_url or get_settings().database_url
    try:
        admin = psycopg.connect(url, autocommit=True, connect_timeout=10)
    except psycopg.OperationalError as exc:
        if test_url:
            # Named for tests, so expected: failing beats skipping silently.
            raise
        pytest.skip(f"no database at {url}: {exc}")
    with admin:
        _drop_orphans(admin)
        (fsync,) = admin.execute("SHOW fsync").fetchone()
        server = _Server(url, admin, _ensure_template(admin, url), fsync == "on")
        try:
            yield server
        finally:
            for dbname in server.deferred:
                _drop(admin, dbname)


@pytest.fixture
def database_url(_server: _Server) -> Iterator[str]:
    """URL of a fresh database for this test, with PostGIS installed in ``public``."""
    dbname = f"ortopol_test_{_server.admin.info.backend_pid}_{uuid.uuid4().hex[:12]}"
    _server.admin.execute(
        sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
            sql.Identifier(dbname), sql.Identifier(_server.template)
        )
    )
    try:
        yield _with_dbname(_server.url, dbname)
    finally:
        # FORCE in _drop: worker subprocesses may still be connected.
        if _server.durable:
            _server.deferred.append(dbname)
        else:
            _drop(_server.admin, dbname)


@pytest.fixture
def connect_in_schema(database_url: str) -> Iterator[Callable[[], psycopg.Connection]]:
    """Factory for autocommit connections whose ``search_path`` is a fresh schema.

    The schema lives in this test's own database (``database_url``).
    """
    schema = "test"
    opened: list[psycopg.Connection] = []
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    def factory() -> psycopg.Connection:
        conn = psycopg.connect(
            database_url,
            autocommit=True,
            options=f"-c search_path={schema},public",
        )
        opened.append(conn)
        return conn

    try:
        yield factory
    finally:
        for conn in opened:
            conn.close()
