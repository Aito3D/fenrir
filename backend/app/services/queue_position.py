"""The queue's position sequence.

Positions are one sequence across every pending item, not one per printer
(#3200). The queue page lists and reorders pending items as a single list, and
the scheduler dispatches in that order, so a pinned job and an "Any <model>" job
compete for a printer by position. A per-printer sequence gave each lane its
own 1, 2, 3 and made a job added last land in the middle of the list.
"""

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import SLICE_WAIT_STATUSES, PrintQueueItem

# Advisory lock key for the shared sequence, in the 1625 namespace. The key
# used to be the printer id, back when every printer had a sequence of its own.
QUEUE_POSITION_LOCK_KEY = 0


async def lock_queue_positions(db: AsyncSession) -> None:
    """Serialize inserts that read MAX(position) (#1625-followup).

    Two concurrent inserts into an empty queue would otherwise both read
    MAX(position) as 0 and land on position 1. The lock is transaction-scoped
    and released at commit/rollback. On SQLite a no-op UPDATE takes the
    database write lock up front, so the MAX read that follows is already
    inside the write transaction instead of racing another append's read.

    The dialect is read from the session binding, not the ``is_sqlite()``
    helper: the test fixture binds a SQLite engine while
    ``settings.database_url`` may still point at Postgres.
    """
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(1625, :k)"), {"k": QUEUE_POSITION_LOCK_KEY})
    elif dialect == "sqlite":
        await db.execute(text("UPDATE print_queue SET position = position WHERE id = -1"))


async def max_queue_position(db: AsyncSession) -> int:
    """Highest position among pending items (and items waiting for their project slice, which
    become pending in place), or 0 for an empty queue."""
    result = await db.execute(
        select(func.max(PrintQueueItem.position)).where(PrintQueueItem.status.in_(("pending", *SLICE_WAIT_STATUSES)))
    )
    return result.scalar() or 0


async def next_queue_position(db: AsyncSession) -> int:
    """Position for an item appended to the end of the queue, under the lock."""
    await lock_queue_positions(db)
    return await max_queue_position(db) + 1
