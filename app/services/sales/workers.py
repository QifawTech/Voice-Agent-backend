"""
Sales Assistant — which workers are alive, by name.

The problem: with two sales workers running, one shared "a worker is alive"
flag stays green while one of them is dead. The dead one's chats are still
picked up by the other (any worker can take any chat), but nobody notices
that capacity halved, or that a container keeps crashing and restarting.

So each worker checks in under its own name, and the platform keeps a list
of every name it has seen and when:

    alive  checked in within the last 2 minutes
    stale  was seen in the last day, but has not checked in for 2 minutes
           (crashed, frozen, or its container was removed without a clean stop)

A worker that stops cleanly removes itself, so a normal deploy or scale-down
does not show up as stale. Its unfinished work needs no handing over: the
messages are in Postgres, and any live worker's sweep picks them up.

The name is SALES_WORKER_ID if set, else the machine's host name. In Docker
the host name is the container id, which is unique per container and stays the
same for the container's own health check.
"""

from __future__ import annotations

import json
import os
import socket
import time

HEARTBEAT_TTL_SECONDS = 120
REGISTRY_KEY = "sales_worker:registry"   # sorted set: name -> last check-in time
_BEAT_PREFIX = "sales_worker:heartbeat:"
FORGET_AFTER_SECONDS = 24 * 3600


def worker_id() -> str:
    return (os.environ.get("SALES_WORKER_ID") or socket.gethostname() or "sales-worker")[:80]


def beat_key(name: str) -> str:
    return f"{_BEAT_PREFIX}{name}"


async def beat(redis, name: str, detail: str, *, now: float | None = None) -> None:
    now = now or time.time()
    await redis.set(beat_key(name), json.dumps({"at": now, "detail": detail}), ex=HEARTBEAT_TTL_SECONDS)
    await redis.zadd(REGISTRY_KEY, {name: now})


async def forget(redis, name: str) -> None:
    """A clean stop: this worker is gone on purpose, not stale."""
    await redis.delete(beat_key(name))
    await redis.zrem(REGISTRY_KEY, name)


async def is_alive(redis, name: str) -> bool:
    return bool(await redis.get(beat_key(name)))


def _text(value) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


async def status(redis, *, now: float | None = None) -> dict:
    """Every worker seen in the last day, split into alive and stale."""
    now = now or time.time()
    await redis.zremrangebyscore(REGISTRY_KEY, "-inf", now - FORGET_AFTER_SECONDS)
    seen = await redis.zrange(REGISTRY_KEY, 0, -1, withscores=True)
    alive, stale = [], []
    for raw_name, last in seen:
        name = _text(raw_name)
        entry = {"id": name, "last_seen_seconds_ago": int(now - last)}
        (alive if now - last < HEARTBEAT_TTL_SECONDS else stale).append(entry)
    if alive:
        overall = "alive"
        detail = f"{len(alive)} worker(s) answering WhatsApp sales customers."
    else:
        overall = "stopped"
        detail = ("No sales worker has checked in for 2 minutes. WhatsApp sales "
                  "customers are not being answered.")
    if stale:
        detail += f" {len(stale)} worker(s) stopped without a clean shutdown."
    return {"status": overall, "detail": detail, "alive": alive, "stale": stale}
