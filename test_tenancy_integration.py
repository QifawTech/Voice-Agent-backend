"""
Integration test against a REAL Postgres (voice_agent_test), driving the real
FastAPI routers over ASGI. Verifies the things unit tests could not:

  - /register ignores a client-supplied role and account_id (escalation closed)
  - create_super_admin.py produces a correct super_admin
  - the second-account guard surfaces as HTTP 409, not 500
  - the multi -> single guard surfaces as HTTP 409, not 500
  - a super_admin really can create several accounts over HTTP

Run (from this directory). One-time setup of an isolated test database:

    docker compose up -d postgres redis
    docker exec voice_agent_postgres psql -U voice_agent_user -d voice_agent         -c "CREATE DATABASE voice_agent_test OWNER voice_agent_user;"

Then, every run:

    export DATABASE_URL=postgresql+asyncpg://voice_agent_user:<pass>@localhost:5432/voice_agent_test
    python -m alembic upgrade head
    python test_tenancy_integration.py

It DELETES rows, so it refuses to start unless DATABASE_URL names
voice_agent_test. Never point it at the dev database.
"""

import asyncio
import os
import sys
import uuid

sys.stdout.reconfigure(encoding="utf-8")
import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.models.admin_user import AdminUser  # noqa: E402
from app.models.sub_tenant import SubTenant  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.redis_client import get_redis  # noqa: E402
from app.routes.auth import router as auth_router  # noqa: E402
from app.routes.account import router as tenant_router  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"  {mark}  {name}" + (f"  -> {detail}" if detail else ""))


def build_app() -> FastAPI:
    """Minimal app: only the routers under test, and no Redis."""
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(tenant_router)
    # The service treats redis=None as "no cache", which is what we want here.
    app.dependency_overrides[get_redis] = lambda: None
    return app


async def reset_db():
    """Start from empty tables so the run is repeatable."""
    async with async_session_factory() as db:
        await db.execute(delete(SubTenant))
        await db.execute(delete(AdminUser))
        await db.execute(delete(Account))
        await db.commit()


async def main() -> int:
    url = os.environ.get("DATABASE_URL", "")
    if "voice_agent_test" not in url:
        sys.exit(
            "Refusing to run: DATABASE_URL does not point at voice_agent_test.\n"
            "This test deletes rows, so it must never touch the dev database."
        )

    await reset_db()
    app = build_app()
    transport = ASGITransport(app=app)

    print("=" * 72)
    print("Integration test — real Postgres, real routers")
    print("=" * 72)

    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        # ---------------------------------------------------------------
        print("\n1. /register ignores a client-supplied role and account_id")
        # An account that exists, so the old code would have happily bound us to it.
        async with async_session_factory() as db:
            victim = Account(name="Victim Co", slug="victim-co", tenancy_type="single")
            db.add(victim)
            await db.commit()
            await db.refresh(victim)
            victim_id = str(victim.id)

        r = await c.post(
            "/api/v1/auth/register",
            json={
                "email": "attacker@example.com",
                "password": "password123",
                "full_name": "Attacker",
                "role": "super_admin",      # escalation attempt
                "account_id": victim_id,     # takeover attempt
            },
        )
        check("signup still succeeds", r.status_code == 201, f"HTTP {r.status_code}")
        body = r.json() if r.status_code == 201 else {}
        check(
            "role forced to tenant_admin, NOT super_admin",
            body.get("role") == "tenant_admin",
            f"role={body.get('role')}",
        )
        check(
            "account_id forced to null, NOT the victim account",
            body.get("account_id") is None,
            f"account_id={body.get('account_id')}",
        )

        # Confirm it in the database, not just the response body.
        async with async_session_factory() as db:
            row = (
                await db.execute(
                    select(AdminUser).where(AdminUser.email == "attacker@example.com")
                )
            ).scalar_one()
            check("database row agrees: tenant_admin", row.role == "tenant_admin", row.role)
            check("database row agrees: account_id NULL", row.account_id is None)

        # ---------------------------------------------------------------
        print("\n2. A normal customer gets exactly one account")
        r = await c.post(
            "/api/v1/auth/login",
            json={"email": "attacker@example.com", "password": "password123"},
        )
        check("login works", r.status_code == 200, f"HTTP {r.status_code}")
        token = r.json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}

        r = await c.post(
            "/api/v1/accounts",
            json={"name": "Pizza Shop", "slug": "pizza-shop", "tenancy_type": "single"},
            headers=auth,
        )
        check("first account created", r.status_code == 201, f"HTTP {r.status_code}")
        account_id = r.json()["id"] if r.status_code == 201 else None

        r = await c.post(
            "/api/v1/accounts",
            json={"name": "Second Shop", "slug": "second-shop"},
            headers=auth,
        )
        check(
            "second account refused with 409 (not 500)",
            r.status_code == 409,
            f"HTTP {r.status_code}: {r.json().get('detail') if r.content else ''}",
        )
        check(
            "409 message is the one we wrote",
            "already has a product" in str(r.json().get("detail", "")),
            str(r.json().get("detail", "")),
        )

        # ---------------------------------------------------------------
        print("\n3. multi -> single is refused with 409 while sub-tenants are active")
        r = await c.put(
            f"/api/v1/accounts/{account_id}",
            json={"tenancy_type": "multi"},
            headers=auth,
        )
        check("single -> multi allowed", r.status_code == 200, f"HTTP {r.status_code}")

        async with async_session_factory() as db:
            for slug in ("spice-garden", "ocean-grill"):
                db.add(
                    SubTenant(
                        account_id=uuid.UUID(account_id),
                        name=slug.replace("-", " ").title(),
                        slug=slug,
                        is_active=True,
                    )
                )
            await db.commit()

        r = await c.put(
            f"/api/v1/accounts/{account_id}",
            json={"tenancy_type": "single"},
            headers=auth,
        )
        check(
            "multi -> single refused with 409 (not 500)",
            r.status_code == 409,
            f"HTTP {r.status_code}: {r.json().get('detail') if r.content else ''}",
        )
        check(
            "409 message names the count",
            "2 active" in str(r.json().get("detail", "")),
            str(r.json().get("detail", "")),
        )

        async with async_session_factory() as db:
            t = (
                await db.execute(select(Account).where(Account.id == uuid.UUID(account_id)))
            ).scalar_one()
            check("tenancy_type still multi in the DB", t.tenancy_type == "multi", t.tenancy_type)

        print("\n4. ...and allowed once they are deactivated")
        async with async_session_factory() as db:
            subs = (
                await db.execute(
                    select(SubTenant).where(SubTenant.account_id == uuid.UUID(account_id))
                )
            ).scalars().all()
            for sub in subs:
                sub.is_active = False
            await db.commit()

        r = await c.put(
            f"/api/v1/accounts/{account_id}",
            json={"tenancy_type": "single"},
            headers=auth,
        )
        check("multi -> single now allowed", r.status_code == 200, f"HTTP {r.status_code}")
        check(
            "switched to single",
            r.json().get("tenancy_type") == "single",
            str(r.json().get("tenancy_type")),
        )

        # ---------------------------------------------------------------
        print("\n5. create_super_admin.py, then super_admin creates many accounts")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "create_super_admin.py",
            "--email",
            "staff@qifaw.com",
            "--name",
            "Qifaw Staff",
            "--password",
            "staffpassword123",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ},
        )
        out, _ = await proc.communicate()
        script_output = out.decode(errors="replace").strip().splitlines()
        check(
            "script exited 0",
            proc.returncode == 0,
            script_output[-1] if script_output else "",
        )

        async with async_session_factory() as db:
            staff = (
                await db.execute(
                    select(AdminUser).where(AdminUser.email == "staff@qifaw.com")
                )
            ).scalar_one_or_none()
            check("super_admin row exists", staff is not None)
            if staff is not None:
                check("role is super_admin", staff.role == "super_admin", staff.role)
                check("account_id is NULL (sees all accounts)", staff.account_id is None)

        r = await c.post(
            "/api/v1/auth/login",
            json={"email": "staff@qifaw.com", "password": "staffpassword123"},
        )
        check("super_admin can log in", r.status_code == 200, f"HTTP {r.status_code}")
        sa_auth = {"Authorization": f"Bearer {r.json()['access_token']}"}

        r = await c.get("/api/v1/accounts", headers=sa_auth)
        sa_visible = r.json().get("total", 0) if r.status_code == 200 else -1
        check(
            "super_admin sees every account (victim + pizza shop)",
            sa_visible >= 2,
            f"total={sa_visible}",
        )

        created = []
        for slug in ("customer-a", "customer-b"):
            r = await c.post(
                "/api/v1/accounts",
                json={"name": slug.title(), "slug": slug},
                headers=sa_auth,
            )
            created.append(r.status_code)
        check(
            "super_admin creates multiple accounts (exemption holds over HTTP)",
            created == [201, 201],
            f"statuses={created}",
        )

        async with async_session_factory() as db:
            staff = (
                await db.execute(
                    select(AdminUser).where(AdminUser.email == "staff@qifaw.com")
                )
            ).scalar_one()
            check(
                "super_admin NOT demoted by creating accounts",
                staff.account_id is None,
                f"account_id={staff.account_id}",
            )

        print("\n6. The script refuses to create a duplicate")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "create_super_admin.py",
            "--email",
            "staff@qifaw.com",
            "--name",
            "Qifaw Staff",
            "--password",
            "staffpassword123",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ},
        )
        out, _ = await proc.communicate()
        msg = out.decode(errors="replace")
        check("non-zero exit on duplicate", proc.returncode != 0, f"rc={proc.returncode}")
        check("tells you to use --promote", "--promote" in msg, msg.strip().splitlines()[-1] if msg.strip() else "")

        print("\n7. --promote upgrades an existing customer account")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "create_super_admin.py",
            "--email",
            "attacker@example.com",
            "--promote",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ},
        )
        out, _ = await proc.communicate()
        check("promote exited 0", proc.returncode == 0, out.decode(errors="replace").strip())
        async with async_session_factory() as db:
            promoted = (
                await db.execute(
                    select(AdminUser).where(AdminUser.email == "attacker@example.com")
                )
            ).scalar_one()
            check("now super_admin", promoted.role == "super_admin", promoted.role)
            check(
                "unbound from their account (required for super_admin)",
                promoted.account_id is None,
                f"account_id={promoted.account_id}",
            )

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 72)
    print(f"{passed}/{total} checks passed")
    print("=" * 72)
    if passed != total:
        print("\nFailures:")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}: {detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
