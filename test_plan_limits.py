"""
Tests for the plan's agent limit: "1 agent in total, switch any time".

The problems these guard against:

  - A Starter customer (₹1,499, one agent) switching on a restaurant agent,
    a sales assistant and a Vasool agent at once, so nobody needs Growth.
  - A restaurant chain running two branches on one Starter plan, because the
    limit counted agent TYPES instead of agents.
  - A customer who switched its agent off being unable to switch to another
    one ("switch any time" must work, free and instantly).
  - A switched-off agent losing its setup.
  - A family plan quietly running a Vasool agent.
  - An owner giving itself Pro.
  - Moving an account to a smaller plan while too many agents are on.

Runs against the isolated test database:

    docker compose -f docker-compose.test.yml up -d
    python test_plan_limits.py
"""

import asyncio
import os
import sys
import uuid
from types import SimpleNamespace

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.middleware.auth import get_current_user  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.routes.account import router as account_router  # noqa: E402
from app.routes.reminders import router as agents_router  # noqa: E402
from app.services.plans import PLANS, get_plan  # noqa: E402

RESULTS: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail=None) -> None:
    RESULTS.append((name, ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok or detail is None else f"  -> {detail}"))


def make_app(user) -> FastAPI:
    app = FastAPI()
    app.include_router(agents_router)
    app.include_router(account_router)
    app.dependency_overrides[get_current_user] = lambda: user
    return app


async def new_account(plan: str) -> uuid.UUID:
    s = uuid.uuid4().hex[:8]
    async with async_session_factory() as db:
        account = Account(name=f"Plan test {s}", slug=f"plan-test-{s}", plan=plan)
        db.add(account)
        await db.commit()
        return account.id


async def cleanup(ids: list[uuid.UUID]) -> None:
    async with async_session_factory() as db:
        await db.execute(delete(Account).where(Account.id.in_(ids)))
        await db.commit()


def test_plan_table():
    print("\n1. The plan table matches the pricing plan")
    check("Starter runs 1 agent", PLANS["starter"].agent_limit == 1)
    check("Growth runs 3 agents", PLANS["growth"].agent_limit == 3)
    check("Pro has no limit", PLANS["pro"].agent_limit is None)
    check("Family plans are Nudge only", PLANS["family"].agent_types == ("nudge",)
          and PLANS["family_plus"].agent_types == ("nudge",))
    check("an unknown or empty plan is treated as Starter", get_plan(None).key == "starter"
          and get_plan("gold").key == "starter")


async def test_starter(ids):
    print("\n2. Starter: one agent in total, switch any time")
    account_id = await new_account("starter")
    ids.append(account_id)
    owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=account_id)
    async with AsyncClient(transport=ASGITransport(app=make_app(owner)), base_url="http://t") as c:
        r = await c.post("/api/v1/agents", json={"type": "restaurant", "name": "Anna Nagar branch"})
        check("the first agent is created", r.status_code == 201, r.text[:200])
        first = r.json().get("id")

        r = await c.post("/api/v1/agents", json={"type": "restaurant", "name": "T Nagar branch"})
        check("a second restaurant branch is refused (counted in total, not by type)",
              r.status_code == 409, r.status_code)
        check("the refusal says what to do in plain words",
              "Switch one off" in r.json().get("detail", "") and "Growth" in r.json().get("detail", ""),
              r.json().get("detail"))

        r = await c.post("/api/v1/agents", json={"type": "vasool", "name": "Chase invoices"})
        check("an agent of another type is refused too", r.status_code == 409, r.status_code)

        r = await c.patch(f"/api/v1/agents/{first}", json={"is_active": False})
        check("switching the agent off always works", r.status_code == 200 and r.json()["is_active"] is False,
              r.text[:200])

        r = await c.post("/api/v1/agents", json={"type": "vasool", "name": "Chase invoices",
                                                 "voice_config": {}})
        check("with it off, a different agent can be switched on", r.status_code == 201, r.text[:200])
        second = r.json().get("id")

        r = await c.patch(f"/api/v1/agents/{first}", json={"is_active": True})
        check("the first one cannot come back on while the second is on", r.status_code == 409, r.status_code)

        r = await c.patch(f"/api/v1/agents/{second}", json={"is_active": False})
        r = await c.patch(f"/api/v1/agents/{first}", json={"is_active": True})
        check("switch back: off the second, on the first", r.status_code == 200 and r.json()["is_active"],
              r.text[:200])

        r = await c.get("/api/v1/agents")
        names = {a["name"]: a["is_active"] for a in r.json()}
        check("the switched-off agent is kept, with its setup",
              names == {"Anna Nagar branch": True, "Chase invoices": False}, names)

        r = await c.patch(f"/api/v1/agents/{first}", json={"name": "Anna Nagar"})
        check("renaming a running agent is not blocked by the limit", r.status_code == 200, r.status_code)
        r = await c.patch(f"/api/v1/agents/{first}", json={"is_active": True})
        check("switching on an agent that is already on is not refused", r.status_code == 200, r.status_code)


async def test_growth(ids):
    print("\n3. Growth: three agents at once")
    account_id = await new_account("growth")
    ids.append(account_id)
    owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=account_id)
    async with AsyncClient(transport=ASGITransport(app=make_app(owner)), base_url="http://t") as c:
        codes = []
        for name, kind in [("Orders", "restaurant"), ("Sales", "sales"), ("Chase", "vasool"), ("Extra", "sales")]:
            r = await c.post("/api/v1/agents", json={"type": kind, "name": name})
            codes.append(r.status_code)
        check("three agents run, the fourth is refused", codes == [201, 201, 201, 409], codes)


async def test_deleted_agents_do_not_count(ids):
    print("\n4. A deleted agent frees its slot")
    account_id = await new_account("starter")
    ids.append(account_id)
    owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=account_id)
    async with AsyncClient(transport=ASGITransport(app=make_app(owner)), base_url="http://t") as c:
        r = await c.post("/api/v1/agents", json={"type": "sales", "name": "Shop"})
        agent_id = r.json().get("id")
        r = await c.delete(f"/api/v1/agents/{agent_id}")
        check("the agent is deleted", r.status_code in (200, 204), r.text[:200])
        r = await c.post("/api/v1/agents", json={"type": "restaurant", "name": "Kitchen"})
        check("a new agent can then be created", r.status_code == 201, r.text[:200])


async def test_family(ids):
    print("\n5. Family plans: Nudge only")
    account_id = await new_account("family")
    ids.append(account_id)
    owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=account_id)
    async with AsyncClient(transport=ASGITransport(app=make_app(owner)), base_url="http://t") as c:
        r = await c.post("/api/v1/agents", json={"type": "vasool", "name": "Chase"})
        check("a Vasool agent is refused on a family plan", r.status_code == 409, r.status_code)
        check("and the reason names Nudge", "Nudge only" in r.json().get("detail", ""), r.json().get("detail"))
        r = await c.post("/api/v1/agents", json={"type": "nudge", "name": "Amma's tablets"})
        check("a Nudge agent is allowed", r.status_code == 201, r.text[:200])


async def test_changing_plan(ids):
    print("\n6. Changing plan")
    account_id = await new_account("growth")
    ids.append(account_id)
    owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=account_id)
    admin = SimpleNamespace(id=uuid.uuid4(), role="super_admin", account_id=None)
    async with AsyncClient(transport=ASGITransport(app=make_app(owner)), base_url="http://t") as c:
        for name in ("One", "Two"):
            await c.post("/api/v1/agents", json={"type": "sales", "name": name})
        r = await c.put(f"/api/v1/accounts/{account_id}/plan", json={"plan": "pro"})
        check("an owner cannot change its own plan", r.status_code == 403, r.status_code)
    async with AsyncClient(transport=ASGITransport(app=make_app(admin)), base_url="http://t") as c:
        r = await c.put(f"/api/v1/accounts/{account_id}/plan", json={"plan": "starter"})
        check("moving to Starter with 2 agents on is refused", r.status_code == 409, r.status_code)
        check("and says how many to switch off", "Switch 1 off" in r.json().get("detail", ""), r.json().get("detail"))
        r = await c.put(f"/api/v1/accounts/{account_id}/plan", json={"plan": "pro"})
        check("a super admin can move it to Pro", r.status_code == 200 and r.json().get("plan") == "pro", r.text[:200])
        r = await c.put(f"/api/v1/accounts/{account_id}/plan", json={"plan": "gold"})
        check("an unknown plan name is rejected", r.status_code == 422, r.status_code)
    async with async_session_factory() as db:
        plan = (await db.execute(select(Account.plan).where(Account.id == account_id))).scalar_one()
    check("the plan is saved", plan == "pro", plan)


async def test_new_account_default():
    print("\n7. New accounts start on Starter")
    s = uuid.uuid4().hex[:8]
    async with async_session_factory() as db:
        account = Account(name=f"Default {s}", slug=f"default-{s}")
        db.add(account)
        await db.commit()
        await db.refresh(account)
        check("an account created without a plan is on Starter", account.plan == "starter", account.plan)
        await db.execute(delete(Account).where(Account.id == account.id))
        await db.commit()


async def main() -> int:
    test_plan_table()
    ids: list[uuid.UUID] = []
    try:
        await test_starter(ids)
        await test_growth(ids)
        await test_deleted_agents_do_not_count(ids)
        await test_family(ids)
        await test_changing_plan(ids)
        await test_new_account_default()
    finally:
        await cleanup(ids)
    passed = sum(1 for _, ok in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
