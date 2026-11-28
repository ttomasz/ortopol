"""In-repo schema migration runner (D23).

Migrations are plain SQL files, ``db/migrations/NNNN_name.sql``, applied in
version order. Each runs in its own transaction together with its row in
``schema_migrations``, so a failed migration leaves nothing behind. That also
means a migration can't use statements Postgres refuses inside a transaction,
such as ``CREATE INDEX CONCURRENTLY``.

The runner holds an advisory lock for the whole run, so two processes starting at
once apply each migration exactly once. It refuses to run, changing nothing,
when the database and the files disagree:

* a file was edited after being applied (checksum mismatch);
* the database has a version no file provides (code older than the schema);
* a pending file is numbered below the newest applied one (added out of order).
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import LiteralString, cast

from psycopg import Connection

from ortopol.db.locks import NAMESPACE, LockKey

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

_FILENAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    integer PRIMARY KEY,
    name       text NOT NULL,
    checksum   text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    path: Path
    checksum: str

    def sql(self) -> LiteralString:
        # Our own files, read from the package; cast for psycopg's LiteralString.
        return cast(LiteralString, self.path.read_text(encoding="utf-8"))


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Every migration file in ``directory``, in version order.

    A ``.sql`` file whose name doesn't match ``NNNN_name.sql`` is an error rather
    than silently skipped, as is a version number used twice.
    """
    found: dict[int, Migration] = {}
    for path in sorted(directory.glob("*.sql")):
        match = _FILENAME.match(path.name)
        if not match:
            raise MigrationError(f"{path.name}: expected NNNN_name.sql")
        version = int(match[1])
        if version in found:
            raise MigrationError(
                f"version {version} used by both {found[version].path.name}"
                f" and {path.name}"
            )
        found[version] = Migration(
            version=version,
            name=match[2],
            path=path,
            checksum=hashlib.sha256(path.read_bytes()).hexdigest(),
        )
    return [found[v] for v in sorted(found)]


def migrate(
    conn: Connection, *, dry_run: bool = False, directory: Path = MIGRATIONS_DIR
) -> list[Migration]:
    """Apply pending migrations, returning them; ``dry_run`` only lists them.

    ``conn`` must be in autocommit mode, so that the advisory lock is held at
    session level and each migration gets its own transaction.
    """
    if not conn.autocommit:
        raise MigrationError("migrate() needs an autocommit connection")
    files = discover(directory)
    conn.execute("SELECT pg_advisory_lock(%s, %s)", (NAMESPACE, LockKey.MIGRATE))
    try:
        # A dry run only reads: on a fresh database there is no table yet, and
        # creating it would be a change.
        exists = conn.execute(
            "SELECT to_regclass('schema_migrations') IS NOT NULL"
        ).fetchone()[0]
        if not exists and not dry_run:
            conn.execute(_CREATE_TABLE)
            exists = True
        applied = (
            dict(
                conn.execute(
                    "SELECT version, checksum FROM schema_migrations"
                ).fetchall()
            )
            if exists
            else {}
        )
        _check(files, applied)
        pending = [m for m in files if m.version not in applied]
        if dry_run:
            return pending
        for migration in pending:
            with conn.transaction():
                conn.execute(migration.sql())
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum)"
                    " VALUES (%s, %s, %s)",
                    (migration.version, migration.name, migration.checksum),
                )
        return pending
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s, %s)", (NAMESPACE, LockKey.MIGRATE))


def _check(files: list[Migration], applied: dict[int, str]) -> None:
    by_version = {m.version: m for m in files}
    unknown = sorted(set(applied) - set(by_version))
    if unknown:
        raise MigrationError(
            f"database has migrations this code doesn't know: {unknown}"
        )
    edited = [
        by_version[v].path.name
        for v, checksum in applied.items()
        if by_version[v].checksum != checksum
    ]
    if edited:
        raise MigrationError(f"applied migrations were edited afterwards: {edited}")
    newest = max(applied, default=0)
    late = [
        m.path.name for m in files if m.version not in applied and m.version < newest
    ]
    if late:
        raise MigrationError(
            f"pending migrations numbered below the newest applied ({newest}): {late}"
        )
