"""Advisory lock keys.

Postgres has two advisory keyspaces that never collide: one ``bigint`` key, or
two ``integer`` keys. Sheet claims use the first, ``pg_advisory_lock(sheet.id)``
(D39). Everything else uses the second, as ``(NAMESPACE, LockKey.X)``.

In ``pg_locks`` a ``bigint`` key shows as ``classid`` = high 32 bits, ``objid`` =
low 32 bits, ``objsubid = 1``; a two-key lock shows ``objsubid = 2``. The claim
query's "is this sheet's owner still alive?" check has to match on all three.
"""

import enum

#: First key of every non-sheet lock. Arbitrary, but fixed: changing it would
#: let an old and a new release both believe they hold the same lock.
NAMESPACE = 0x6F72746F  # "orto"


class LockKey(enum.IntEnum):
    MIGRATE = 1
    SYNC = 2
    GC = 3
    REAP = 4
