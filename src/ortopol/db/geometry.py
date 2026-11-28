"""PostGIS geometry <-> shapely, for psycopg connections.

Reading: :func:`register` installs loaders so ``geometry`` columns come back as
shapely objects, SRID included. PostGIS sends hex EWKB in text mode and raw
EWKB in binary mode; shapely reads both.

Writing is explicit in SQL rather than through a dumper:
``ST_GeomFromWKB(%s, 4326)`` with ``shapely.to_wkb(geom)``. Every geometry this
app stores is EPSG:4326, and naming the SRID at the call site is clearer than a
dumper that would have to guess it for SRID-less shapely objects.
"""

import shapely
from psycopg import AsyncConnection, Connection
from psycopg.adapt import Loader
from psycopg.pq import Format
from psycopg.types import TypeInfo


class _TextLoader(Loader):
    def load(self, data: bytes | bytearray | memoryview) -> shapely.Geometry:
        return shapely.from_wkb(bytes(data).decode("ascii"))


class _BinaryLoader(Loader):
    format = Format.BINARY

    def load(self, data: bytes | bytearray | memoryview) -> shapely.Geometry:
        return shapely.from_wkb(bytes(data))


def _install(conn: Connection | AsyncConnection, info: TypeInfo | None) -> None:
    if info is None:
        raise RuntimeError("type 'geometry' not found: is PostGIS installed?")
    conn.adapters.register_loader(info.oid, _TextLoader)
    conn.adapters.register_loader(info.oid, _BinaryLoader)


def register(conn: Connection) -> None:
    """Make ``geometry`` columns load as shapely objects on ``conn``."""
    _install(conn, TypeInfo.fetch(conn, "geometry"))


async def register_async(conn: AsyncConnection) -> None:
    """:func:`register` for async connections, e.g. as a pool ``configure``."""
    _install(conn, await TypeInfo.fetch(conn, "geometry"))
