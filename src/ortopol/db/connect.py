"""Database connections: a pool for the API, single connections for everything else.

The worker, the reaper and the CLI commands each use one connection they opened
themselves, never a pool. A pool hands a connection back between transactions,
and a session advisory lock goes with it. Measured through SQLAlchemy's pool:
after ``commit()`` the lock stayed on an idle pooled connection, and unlocking
from the next checkout returned ``false`` (D39).
"""

from psycopg import Connection
from psycopg_pool import AsyncConnectionPool

from ortopol.config import Settings
from ortopol.db import geometry

#: libpq TCP keepalives. Cloud NATs drop idle TCP connections well inside a job
#: (AWS's NAT gateway after 350 s), and the server's own keepalives need the
#: matching server settings; see docs/architecture.md, "Claiming".
KEEPALIVES = {
    "keepalives": 1,
    "keepalives_idle": 60,
    "keepalives_interval": 10,
    "keepalives_count": 6,
}


def connect(
    settings: Settings, *, application_name: str, register_geometry: bool = True
) -> Connection:
    """One autocommit connection; use ``with conn.transaction():`` for writes.

    ``register_geometry=False`` is for ``ortopol migrate``, which may run before
    the PostGIS extension exists.
    """
    conn = Connection.connect(
        settings.database_url,
        autocommit=True,
        application_name=application_name,
        **KEEPALIVES,
    )
    if register_geometry:
        geometry.register(conn)
    return conn


def create_pool(settings: Settings) -> AsyncConnectionPool:
    """The API's pool, created closed; the app's lifespan opens and closes it.

    ``check`` tests each connection with an empty query before handing it out,
    so one the server or a NAT dropped while it sat idle is discarded and
    replaced instead of failing the request. It costs one round trip per
    checkout.
    """
    return AsyncConnectionPool(
        settings.database_url,
        kwargs={"autocommit": True, "application_name": "ortopol-api", **KEEPALIVES},
        configure=geometry.register_async,
        check=AsyncConnectionPool.check_connection,
        open=False,
    )
