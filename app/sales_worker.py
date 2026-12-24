"""
Voice Agent Platform — Sales worker process

Answers WhatsApp customers after the webhook has already thanked Meta. Run it
as its own process, next to the API and the scheduler:

    python -m app.sales_worker

Why its own process
-------------------
The webhook must answer Meta at once; answering a customer can take seconds
(phase 2 asks the AI). The webhook writes the message to Postgres and rings a
Redis doorbell. This process hears the doorbell and does the slow part.

It is not inside the API for the same reason the scheduler is not: the API
runs with --workers=2. Unlike the scheduler, running two of these is safe and
is how it scales: each chat is handled by one worker at a time (a Redis lock
per conversation), and each reply can only be sent by whichever worker wins
its `queued → sending` update.

Every 30 seconds it also sweeps: chats whose doorbell was lost, messages left
half-handled by a crashed worker, retries that have come due, and replies whose
send never got an answer (marked `uncertain`, never resent).

It writes a heartbeat to Redis like the scheduler, so a stopped worker shows
up in /health instead of as silence.
"""

import asyncio
import signal

from app.config import get_settings
from app.database import async_session_factory, close_database, verify_database_connection
from app.logger import get_logger, setup_logging
from app.redis_client import close_redis, get_redis_sync, init_redis
from app.services.sales import queue, workers
from app.services.sales.outbound import mark_stale_sending
from app.services.sales.notify import EmailNotifier
from app.services.sales.processor import has_pending, process_conversation, sweep
from app.services.sales.sender import MetaCloudSender

logger = get_logger(__name__)

SWEEP_EVERY_SECONDS = 30
# If no sweep has succeeded for this long (Postgres unreachable, say), the
# worker exits with an error so Docker's restart policy starts a fresh one.
# Docker Compose only marks an unhealthy container; it never restarts it, so
# the worker does this itself. Messages are safe in Postgres meanwhile.
GIVE_UP_AFTER_SECONDS = 300


class WorkerStuck(RuntimeError):
    """No successful sweep for GIVE_UP_AFTER_SECONDS."""


class SalesWorker:
    def __init__(self, *, redis, session_factory=async_session_factory, sender=None,
                 name: str | None = None, llm=None, notifier=None) -> None:
        self.redis = redis
        self.llm = llm  # None: the configured DeepSeek client
        self.session_factory = session_factory
        self.sender = sender or MetaCloudSender()
        # Owner emails about new open questions (off per business unless set).
        self.notifier = notifier if notifier is not None else EmailNotifier()
        self.name = name or workers.worker_id()
        self._stopping = asyncio.Event()

    async def handle(self, conversation_id: str) -> bool:
        """Process one chat if no other worker is. Returns whether it ran."""
        token = await queue.acquire(self.redis, conversation_id)
        if token is None:
            return False
        try:
            await process_conversation(self.session_factory, conversation_id, sender=self.sender,
                                       redis=self.redis, llm=self.llm, notifier=self.notifier)
        except Exception as exc:  # noqa: BLE001 — one bad chat must not stop the worker
            logger.exception("sales_conversation_failed",
                             conversation_id=conversation_id, error=str(exc))
        finally:
            await queue.release(self.redis, conversation_id, token)
        # A message that arrived while we held the lock found the lock taken.
        # Ring again rather than leave it for the sweeper.
        if await has_pending(self.session_factory, conversation_id):
            await queue.push(self.redis, conversation_id)
        return True

    async def sweep_once(self) -> int:
        stale = await mark_stale_sending(self.session_factory)
        if stale:
            logger.warning("sales_replies_uncertain", count=stale)
        ids = await sweep(self.session_factory)
        for conversation_id in ids:
            await queue.push(self.redis, conversation_id)
        await self._heartbeat(f"swept {len(ids)}")
        return len(ids)

    async def _heartbeat(self, detail: str) -> None:
        # Only after a successful sweep: a worker that cannot reach Postgres
        # stops checking in, is reported, and its container is restarted.
        try:
            await workers.beat(self.redis, self.name, detail)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sales_worker_heartbeat_failed", worker=self.name, error=str(exc))

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_sweep = 0.0
        last_ok = loop.time()
        while not self._stopping.is_set():
            if loop.time() >= next_sweep:
                try:
                    await self.sweep_once()
                    last_ok = loop.time()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("sales_sweep_failed", error=str(exc))
                    if loop.time() - last_ok > GIVE_UP_AFTER_SECONDS:
                        logger.error("sales_worker_giving_up", worker=self.name,
                                     seconds_without_sweep=int(loop.time() - last_ok))
                        raise WorkerStuck(self.name) from exc
                next_sweep = loop.time() + SWEEP_EVERY_SECONDS
            try:
                conversation_id = await queue.pop(self.redis)
            except Exception as exc:  # noqa: BLE001 — Redis blip: wait, then try again
                logger.warning("sales_queue_pop_failed", error=str(exc))
                await asyncio.sleep(2)
                continue
            if conversation_id:
                await self.handle(conversation_id)
        # Finished the chat in hand; leave cleanly so this is not reported stale.
        try:
            await workers.forget(self.redis, self.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sales_worker_forget_failed", worker=self.name, error=str(exc))
        logger.info("sales_worker_left_cleanly", worker=self.name)

    def stop(self) -> None:
        # SIGTERM / SIGINT: stop taking new chats. The loop notices within one
        # doorbell wait (2 s) plus the chat in hand.
        logger.info("sales_worker_stopping", worker=self.name)
        self._stopping.set()


async def main() -> None:
    settings = get_settings()
    setup_logging(debug=settings.DEBUG)
    if not await verify_database_connection():
        logger.error("sales_worker_no_database")
    await init_redis()
    worker = SalesWorker(redis=get_redis_sync())

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:  # Windows: Ctrl+C still raises KeyboardInterrupt
            pass

    logger.info("sales_worker_started", worker=worker.name)
    try:
        await worker.run()
    except WorkerStuck:
        # Exit non-zero: the restart policy brings up a fresh worker.
        raise SystemExit(1)
    finally:
        await close_redis()
        await close_database()
        logger.info("sales_worker_stopped")


async def check() -> int:
    """
    Container health check: exit 0 if this worker checked in recently.

    Used as the ECS / Docker healthcheck command:
        python -m app.sales_worker --check

    It asks Redis rather than the process, because a worker that is running
    but stuck would pass any check that only looks at the process. The
    heartbeat is rewritten every 30 seconds and expires after 120.
    """
    name = workers.worker_id()
    try:
        await init_redis()
        alive = await workers.is_alive(get_redis_sync(), name)
    except Exception as exc:  # noqa: BLE001
        print(f"unhealthy: cannot read Redis ({type(exc).__name__})")
        return 1
    finally:
        try:
            await close_redis()
        except Exception:  # noqa: BLE001
            pass
    if not alive:
        print(f"unhealthy: worker {name} has not checked in for 2 minutes")
        return 1
    print(f"healthy: {name}")
    return 0


if __name__ == "__main__":
    import sys

    if "--check" in sys.argv[1:]:
        sys.exit(asyncio.run(check()))
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
