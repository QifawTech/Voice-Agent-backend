"""
Sales Assistant — the Redis list and the one-worker-per-chat lock.

The problem
-----------
Priya sends "blue saree" and, two seconds later, "under 5000". If two workers
each took one message, the second could be answered before the first, or both
could be answered as if the other did not exist.

So the work unit is a conversation, not a message. The webhook pushes the
conversation id onto a Redis list. A worker pops it and takes a lock for that
one conversation; while it holds the lock, it handles every pending message in
that chat, oldest first. Another worker that pops the same id finds the lock
taken and moves on. Other customers' chats are unaffected.

Redis is only the doorbell. Postgres is the record: a message is `pending` in
Postgres until it has been handled, so a lost push, a Redis restart or a
crashed worker loses nothing. The worker's sweeper re-rings the doorbell for
anything still pending after a short wait.
"""

from __future__ import annotations

import uuid

from app.logger import get_logger

logger = get_logger(__name__)

QUEUE_KEY = "sales:inbound"
LOCK_PREFIX = "sales:lock:"
# Long enough for one AI reply (phase 2) with room to spare. A worker that dies
# holding a lock only delays that one chat until this runs out.
LOCK_TTL_SECONDS = 120

# Releases the lock only if it is still ours: a worker whose lock expired must
# not release the lock a second worker has since taken.
_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


async def push(redis, conversation_id) -> bool:
    """Ring the doorbell. Never raises: the sweeper covers a failed push."""
    if redis is None:
        return False
    try:
        await redis.rpush(QUEUE_KEY, str(conversation_id))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("sales_queue_push_failed", error=str(exc))
        return False


# How long one wait for the doorbell lasts. Must stay below the shared Redis
# client's socket_timeout (5 s in redis_client.py): a wait as long as the
# timeout makes the client give up at the same moment, and every quiet wait
# turns into an error.
POP_WAIT_SECONDS = 2


async def pop(redis, timeout: int = POP_WAIT_SECONDS) -> str | None:
    item = await redis.blpop(QUEUE_KEY, timeout=timeout)
    if not item:
        return None
    _, value = item
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


async def acquire(redis, conversation_id) -> str | None:
    """Take the chat's lock. Returns a token to release it with, or None."""
    token = uuid.uuid4().hex
    ok = await redis.set(f"{LOCK_PREFIX}{conversation_id}", token, nx=True, ex=LOCK_TTL_SECONDS)
    return token if ok else None


async def release(redis, conversation_id, token: str) -> None:
    try:
        await redis.eval(_RELEASE, 1, f"{LOCK_PREFIX}{conversation_id}", token)
    except Exception as exc:  # noqa: BLE001 — the TTL frees it anyway
        logger.warning("sales_lock_release_failed", error=str(exc))
