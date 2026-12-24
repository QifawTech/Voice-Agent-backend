"""
Quick connectivity test for the self-hosted infra (Redis + Postgres + LiveKit).

Run from your LAPTOP.

  * LiveKit is public  -> tested over the server's public IP directly.
  * Postgres & Redis are private (127.0.0.1 on the server) -> you must open the
    SSH tunnel FIRST, in a separate PowerShell window, and leave it running:

      ssh -i "C:\\Users\\ADMIN\\Downloads\\voice-agent-key.pem" -N -L 5432:localhost:5432 -L 6379:localhost:6379 ubuntu@3.107.33.209

Then, in another window (inside your project env):

      python test_infra_connection.py

Needs: asyncpg, redis, httpx  (already in requirements.txt).
"""

import os as _live_os
import sys as _live_sys

# Live check: talks to real services with the real .env. Never runs on its own,
# so a CI loop over test_*.py cannot spend money or reach real people.
if _live_os.environ.get("ALLOW_LIVE_CALLS") != "1":
    print("skipped: live check against real services. Set ALLOW_LIVE_CALLS=1 to run it by hand.")
    _live_sys.exit(0)


import asyncio

import asyncpg
import httpx
import redis.asyncio as aioredis

# ---- edit these only if your values differ ----
SERVER_IP = "3.107.33.209"
PG_DSN = "postgresql://voiceagent:98c6a4e5273a015dfc4536c214f3a2c9@localhost:5432/voiceagent"
REDIS_URL = "redis://localhost:6379/0"
LIVEKIT_HTTP = f"http://{SERVER_IP}:7880"


async def test_livekit() -> None:
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(LIVEKIT_HTTP)
        ok = r.status_code == 200
        mark = "OK " if ok else "FAIL"
        print(f"[LiveKit ] {mark} GET {LIVEKIT_HTTP} -> {r.status_code} '{r.text.strip()[:20]}'")
    except Exception as e:
        print(f"[LiveKit ] FAIL {e}")


async def test_postgres() -> None:
    try:
        conn = await asyncpg.connect(PG_DSN, timeout=5)
        ver = await conn.fetchval("SELECT version();")
        await conn.close()
        print(f"[Postgres] OK  connected -> {ver.split(',')[0]}")
    except Exception as e:
        print(f"[Postgres] FAIL {e}  (is the SSH tunnel open?)")


async def test_redis() -> None:
    try:
        r = aioredis.from_url(REDIS_URL, socket_timeout=5)
        pong = await r.ping()
        await r.set("infra_test", "hello")
        val = await r.get("infra_test")
        await r.delete("infra_test")
        await r.aclose()
        shown = val.decode() if isinstance(val, bytes) else val
        print(f"[Redis   ] OK  ping={pong}  set/get -> '{shown}'")
    except Exception as e:
        print(f"[Redis   ] FAIL {e}  (is the SSH tunnel open?)")


async def main() -> None:
    print("Testing self-hosted infra...\n")
    await test_livekit()
    await test_postgres()
    await test_redis()
    print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
