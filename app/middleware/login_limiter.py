"""
Voice Agent Platform: slow down password guessing.

The problem: the login page answered every guess, as fast as they came. A
program can try thousands of common passwords an hour against one owner's
email, and behind that login are their customers' names, numbers and chats.

So after 10 wrong passwords for the same email from the same address, the
next tries are refused for up to 15 minutes. A right password clears the
count. Only wrong ones are counted, so a normal user never meets this.

If Redis is down the check is skipped: the owner must still be able to log in.
The email is stored hashed, so Redis never holds a list of who logs in.

Behind a reverse proxy every visitor can look like the same address, unless
uvicorn is told to trust the proxy's headers. Then the limit is in effect per
email: safe, but somebody guessing can also make the real owner wait.
"""

from __future__ import annotations

import hashlib

from fastapi import HTTPException, Request

from app.logger import get_logger
from app.redis_client import get_redis_sync

logger = get_logger(__name__)

MAX_FAILURES = 10
WINDOW_SECONDS = 15 * 60


def _key(request: Request, email: str) -> str:
    host = request.client.host if request.client else "?"
    who = hashlib.sha256(f"{email.strip().casefold()}|{host}".encode()).hexdigest()
    return f"login:failed:{who}"


async def check_login_allowed(request: Request, email: str) -> None:
    try:
        redis = get_redis_sync()
        key = _key(request, email)
        failures = int(await redis.get(key) or 0)
        wait = await redis.ttl(key) if failures >= MAX_FAILURES else 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("login_limiter_unavailable", error=type(exc).__name__)
        return
    if failures >= MAX_FAILURES:
        wait = max(int(wait), 1)
        logger.warning("login_blocked_too_many_failures", retry_after=wait)
        raise HTTPException(status_code=429, headers={"Retry-After": str(wait)},
                            detail="Too many wrong passwords. Wait 15 minutes, then try again.")


async def login_failed(request: Request, email: str) -> None:
    try:
        redis = get_redis_sync()
        key = _key(request, email)
        pipe = redis.pipeline()
        pipe.set(key, 0, ex=WINDOW_SECONDS, nx=True)
        pipe.incr(key)
        await pipe.execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("login_limiter_unavailable", error=type(exc).__name__)


async def login_succeeded(request: Request, email: str) -> None:
    try:
        await get_redis_sync().delete(_key(request, email))
    except Exception as exc:  # noqa: BLE001
        logger.warning("login_limiter_unavailable", error=type(exc).__name__)
