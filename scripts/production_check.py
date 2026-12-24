"""
Is this server ready to run the Sales Assistant? Reads, never changes.

The problem: most production mistakes are quiet. The app starts happily with
the encryption key printed in this repository, or with uploads going to a disk
that is wiped at the next deploy, and nobody notices until it hurts. This says
so before the deploy, one line each. It never prints a secret.

    python -m scripts.production_check                 # settings only, no network
    python -m scripts.production_check --connect       # also Postgres, Redis, migrations, heartbeats
    python -m scripts.production_check --env-file .env.prod

On the server:

    docker compose run --rm backend python -m scripts.production_check --connect

It never contacts Meta, AWS, the AI or the mail server: those are the live
validation plan (Product_SD/28), which needs approval.

Exits 1 if anything is marked FAIL, so it can stop a deploy.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

# `python scripts/production_check.py` puts scripts/ on the import path, not the
# repo, and `import app` would fail. Both ways of running it should work.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FAIL, WARN, OK = "FAIL", "WARN", "ok"
_PLACEHOLDERS = ("placeholder", "your-", "change-in-production", "changeme", "change-me", "dev-encryption-key")


def _weak(value: str) -> bool:
    return not value or any(p in value.lower() for p in _PLACEHOLDERS)


def settings_problems(s) -> list[tuple[str, str]]:
    """Every setting that matters, with what goes wrong if it is not right."""
    out: list[tuple[str, str]] = []

    def say(good: bool, bad_level: str, name: str, why: str):
        out.append((OK, name) if good else (bad_level, f"{name}: {why}"))

    say(s.is_production, FAIL, "ENVIRONMENT=production",
        "the simulator is reachable and uploads go to the container's own disk")
    say(not s.DEBUG, FAIL, "DEBUG=false", "every SQL statement is logged with the customers' data in it")
    say(not _weak(s.SECRET_KEY) and len(s.SECRET_KEY) >= 32, FAIL, "SECRET_KEY",
        "it must be private and at least 32 characters, or anybody can make a login token")
    say(not _weak(s.ENCRYPTION_KEY) and len(s.ENCRYPTION_KEY.encode()) >= 32, FAIL, "ENCRYPTION_KEY",
        "it must be private and 32 bytes; saved WhatsApp tokens are readable with the example key. Changing it on a "
        "server that already has saved tokens means entering those again")
    local = [o for o in s.cors_origins_list if "localhost" in o or "127.0.0.1" in o]
    say("*" not in s.cors_origins_list, FAIL, "CORS_ORIGINS", "* lets every website call this API")
    say(len(local) < len(s.cors_origins_list), WARN, "CORS_ORIGINS has a real address",
        "only localhost is allowed, so a dashboard on another domain cannot connect")
    say("voice_test" not in s.DATABASE_URL and "localhost" not in s.DATABASE_URL, WARN, "DATABASE_URL",
        "it points at this machine; inside Docker that is the container itself")
    say(s.SALES_STORAGE_BACKEND == "s3", WARN, "SALES_STORAGE_BACKEND=s3",
        "photo and PDF uploads are refused in production without it. Everything else works")
    if s.SALES_STORAGE_BACKEND == "s3":
        say(bool(s.SALES_S3_BUCKET and s.SALES_S3_REGION), FAIL, "SALES_S3_BUCKET and SALES_S3_REGION",
            "both are needed for S3")
    say(not _weak(s.DEEPSEEK_API_KEY), FAIL, "DEEPSEEK_API_KEY",
        "no AI answers; every question gets the fallback message and goes to the owner")
    say(bool(s.WHATSAPP_VERIFY_TOKEN), WARN, "WHATSAPP_VERIFY_TOKEN",
        "Meta cannot verify the webhook, unless every business brings its own")
    say(bool(s.WHATSAPP_APP_SECRET), WARN, "WHATSAPP_APP_SECRET",
        "only businesses that saved their own app secret can receive messages")
    say(bool(s.SMTP_HOST and s.SMTP_FROM), WARN, "SMTP_HOST and SMTP_FROM",
        "owners get no email about a waiting customer; they still see it in the dashboard")
    say(s.LIVEKIT_API_KEY != "devkey", WARN, "LIVEKIT_API_KEY", "still the example key (voice calls, not sales)")
    return out


async def connection_problems() -> list[tuple[str, str]]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    out: list[tuple[str, str]] = []
    from app.database import async_session_factory, close_database

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config = Config(os.path.join(here, "alembic.ini"))
    config.set_main_option("script_location", os.path.join(here, "alembic"))
    heads = set(ScriptDirectory.from_config(config).get_heads())
    try:
        async with async_session_factory() as db:
            current = set((await db.execute(text("SELECT version_num FROM alembic_version"))).scalars().all())
            top = int((await db.execute(text("SHOW max_connections"))).scalar_one())
        out.append((OK, "Postgres answers"))
        out.append((OK, "database is on the newest migration") if current == heads else
                   (FAIL, f"database is on {sorted(current)}, the code expects {sorted(heads)}: run alembic upgrade head"))
        # Each process may open 30 connections: API x2, scheduler, two voice workers, sales worker.
        out.append((OK, f"Postgres allows {top} connections") if top >= 200 else
                   (WARN, f"Postgres allows {top} connections; six processes may ask for up to 180. Raise "
                          "max_connections, or watch for 'too many clients'"))
    except Exception as exc:  # noqa: BLE001
        out.append((FAIL, f"Postgres: {type(exc).__name__}"))
    finally:
        await close_database()

    from app.redis_client import close_redis, get_redis_sync, init_redis
    from app.scheduler import HEARTBEAT_KEY
    from app.services.sales import workers

    try:
        await init_redis()
        redis = get_redis_sync()
        await redis.ping()
        out.append((OK, "Redis answers"))
        out.append((OK, "the scheduler is alive") if await redis.get(HEARTBEAT_KEY) else
                   (WARN, "the scheduler has not checked in: no reminders, follow-ups or broadcasts go out"))
        state = await workers.status(redis)
        out.append((OK, "a sales worker is alive") if state.get("status") == "alive" else
                   (WARN, "no sales worker has checked in: customers' messages are kept but not answered"))
    except Exception as exc:  # noqa: BLE001
        out.append((FAIL, f"Redis: {type(exc).__name__}"))
    finally:
        await close_redis()
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check production settings. Changes nothing.")
    parser.add_argument("--connect", action="store_true", help="also check Postgres, Redis and the heartbeats")
    parser.add_argument("--env-file", help="settings file to read instead of .env")
    args = parser.parse_args(argv)
    if args.env_file:
        if not os.path.exists(args.env_file):
            print(f"FAIL  {args.env_file} does not exist")
            return 1
        os.environ["APP_ENV_FILE"] = args.env_file
    from app.config import get_settings

    try:
        found = settings_problems(get_settings())
    except Exception as exc:  # noqa: BLE001 — pydantic's message can quote values
        print(f"FAIL  the settings cannot be read ({type(exc).__name__}). Is DATABASE_URL and SECRET_KEY set?")
        return 1
    if args.connect:
        found += asyncio.run(connection_problems())
    for level, line in found:
        print(f"{level:4}  {line}")
    bad = sum(1 for level, _ in found if level == FAIL)
    warn = sum(1 for level, _ in found if level == WARN)
    print(f"\n{bad} must be fixed, {warn} to decide on, {len(found) - bad - warn} fine.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
