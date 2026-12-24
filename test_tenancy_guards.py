"""
Unit tests for the tenancy guards added to AccountService.

No database, no Redis, no Postgres. The AsyncSession is faked, so these exercise
the guard logic itself and nothing else.

Run:

    python test_tenancy_guards.py

Needs no database and no containers — the session is faked. Exits non-zero if
any check fails, so it is safe to wire into CI.
"""

import asyncio
import os
import sys
import uuid

# Dummy settings so `app.config` validates and `app.database` can build an engine.
# The engine is never connected to — create_async_engine is lazy.
import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5432/none")
os.environ.setdefault("SECRET_KEY", "test-secret-not-used")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.models.admin_user import AdminUser  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.schemas.account import AccountCreate, AccountUpdate  # noqa: E402
from app.services.account_service import AccountService  # noqa: E402


# ---------------------------------------------------------------- fakes


class FakeScalars:
    """Stands in for Result.scalars()."""

    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class FakeResult:
    """Stands in for a SQLAlchemy Result."""

    def __init__(self, value, rows=()):
        self._value = value
        self._rows = list(rows)

    def scalar_one_or_none(self):
        return self._value

    def scalar_one(self):
        return self._value

    def scalar(self):
        return self._value

    def scalars(self):
        return FakeScalars(self._rows)


class FakeSession:
    """Hands back queued results in order and records what was done to it."""

    def __init__(self, results=()):
        self.results = list(results)
        self.executed = 0
        self.added = []
        self.flushes = 0

    async def execute(self, _stmt):
        self.executed += 1
        if not self.results:
            raise AssertionError("FakeSession.execute called more times than queued")
        return self.results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushes += 1

    async def refresh(self, _obj):
        pass


class FakeToolRegistry:
    """create_account seeds preset tools; that is not what we're testing."""

    def __init__(self, db=None, redis=None):
        pass

    async def seed_presets(self, _account_id, commit=False):
        return []


def admin(role="tenant_admin", account_id=None):
    return AdminUser(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        full_name="Test Admin",
        role=role,
        account_id=account_id,
    )


def payload(slug="sopzy", **kw):
    return AccountCreate(name="SOPZY", slug=slug, **kw)


# ---------------------------------------------------------------- harness

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


async def expect_value_error(coro, fragment):
    try:
        await coro
    except ValueError as e:
        return fragment.lower() in str(e).lower(), str(e)
    except Exception as e:  # noqa: BLE001
        return False, f"raised {type(e).__name__}: {e}"
    return False, "no exception raised"


# ---------------------------------------------------------------- tests


async def test_second_tenant_rejected():
    print("\n1. A tenant_admin who already has an account cannot create another")
    db = FakeSession()  # nothing queued: the guard must fire before any query
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=uuid.uuid4())

    ok, msg = await expect_value_error(
        svc.create_account(payload(), user), "already has a product"
    )
    check("rejects with the 'already has a product' message", ok, msg)
    check("fires before touching the database", db.executed == 0, f"executed={db.executed}")
    check("creates nothing", db.added == [], f"added={len(db.added)}")


async def test_first_tenant_allowed():
    print("\n2. A tenant_admin with no account can create their first one")
    db = FakeSession([FakeResult(None)])  # slug uniqueness check -> free
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=None)

    account = await svc.create_account(payload(), user)
    check("account created", isinstance(account, Account), type(account).__name__)
    check("admin bound to it", user.account_id == account.id)


async def test_super_admin_exempt():
    print("\n3. A super_admin can create many accounts and stays unbound")
    svc_db = FakeSession([FakeResult(None), FakeResult(None)])
    svc = AccountService(db=svc_db, redis=None)
    user = admin(role="super_admin", account_id=None)

    first = await svc.create_account(payload(slug="sopzy"), user)
    check("first account created", isinstance(first, Account))
    check(
        "account_id still NULL after the first (not demoted)",
        user.account_id is None,
        f"account_id={user.account_id}",
    )

    second = await svc.create_account(payload(slug="other-co"), user)
    check("second account created (not capped at one)", isinstance(second, Account))
    check("account_id still NULL after the second", user.account_id is None)

    # And a super_admin who HAS been given a account_id is still not blocked.
    db2 = FakeSession([FakeResult(None)])
    svc2 = AccountService(db=db2, redis=None)
    bound_super = admin(role="super_admin", account_id=uuid.uuid4())
    third = await svc2.create_account(payload(slug="third-co"), bound_super)
    check("super_admin with a account_id is still exempt", isinstance(third, Account))


async def test_multi_to_single_blocked_with_active_subs():
    print("\n4. multi -> single is blocked while active sub-tenants exist")
    account_id = uuid.uuid4()
    account = Account(id=account_id, name="SOPZY", slug="sopzy", tenancy_type="multi")
    db = FakeSession([FakeResult(account), FakeResult(2)])  # get_account, then count
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=account_id)

    ok, msg = await expect_value_error(
        svc.update_account(account_id, AccountUpdate(tenancy_type="single"), user),
        "2 active",
    )
    check("rejected, and the message names the count", ok, msg)
    check("tenancy_type left untouched", account.tenancy_type == "multi", account.tenancy_type)


async def test_multi_to_single_allowed_when_clean():
    print("\n5. multi -> single is allowed when no sub-tenant is active")
    account_id = uuid.uuid4()
    account = Account(id=account_id, name="SOPZY", slug="sopzy", tenancy_type="multi")
    db = FakeSession([FakeResult(account), FakeResult(0)])
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=account_id)

    updated = await svc.update_account(account_id, AccountUpdate(tenancy_type="single"), user)
    check("update succeeded", updated is account)
    check("switched to single", account.tenancy_type == "single", account.tenancy_type)


async def test_single_to_multi_allowed():
    print("\n6. single -> multi is always allowed, and skips the count query")
    account_id = uuid.uuid4()
    account = Account(id=account_id, name="Cafe", slug="cafe", tenancy_type="single")
    db = FakeSession([FakeResult(account)])  # only get_account; no count expected
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=account_id)

    updated = await svc.update_account(account_id, AccountUpdate(tenancy_type="multi"), user)
    check("update succeeded", updated is account)
    check("switched to multi", account.tenancy_type == "multi", account.tenancy_type)
    check("no sub-tenant count was run", db.executed == 1, f"executed={db.executed}")


async def test_unrelated_update_untouched():
    print("\n7. An update that doesn't mention tenancy_type is unaffected")
    account_id = uuid.uuid4()
    account = Account(id=account_id, name="SOPZY", slug="sopzy", tenancy_type="multi")
    db = FakeSession([FakeResult(account)])
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=account_id)

    updated = await svc.update_account(account_id, AccountUpdate(upi_id="new@upi"), user)
    check("update succeeded", updated is account)
    check("upi_id applied", account.upi_id == "new@upi", account.upi_id)
    check("still multi", account.tenancy_type == "multi")
    check("no count query", db.executed == 1, f"executed={db.executed}")


async def test_new_account_sees_no_accounts():
    print("\n8. A tenant_admin with no account yet sees nothing")
    # Nothing queued on purpose: the guard must return before any query runs,
    # and FakeSession raises if execute() is called. A fresh signup has
    # account_id NULL, and NULL used to skip the scoping clause entirely —
    # which returned every account on the platform.
    db = FakeSession()
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=None)

    accounts, total = await svc.list_accounts(user)
    check("list is empty", accounts == [], f"got {len(accounts)} account(s)")
    check("total is 0", total == 0, f"total={total}")
    check("no query was run", db.executed == 0, f"executed={db.executed}")

    # The same NULL leak in get_account was the authorization gate for update,
    # regenerate-key, test-connection, embed-code, tools and sub-tenants.
    got = await svc.get_account(uuid.uuid4(), user)
    check("get_account refuses an arbitrary id", got is None, repr(got))
    check("still no query", db.executed == 0, f"executed={db.executed}")


async def test_tenant_admin_cannot_reach_another_account():
    print("\n9. A bound tenant_admin cannot reach someone else's account")
    own_id = uuid.uuid4()
    other_id = uuid.uuid4()
    db = FakeSession()  # the guard must refuse before querying
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=own_id)

    got = await svc.get_account(other_id, user)
    check("foreign account refused", got is None, repr(got))
    check("no query was run", db.executed == 0, f"executed={db.executed}")


async def test_scoped_access_still_works():
    print("\n10. Legitimate access is unchanged")
    own_id = uuid.uuid4()
    own = Account(id=own_id, name="SOPZY", slug="sopzy", tenancy_type="single")

    # A bound tenant_admin still gets their own account.
    db = FakeSession([FakeResult(own)])
    svc = AccountService(db=db, redis=None)
    user = admin(account_id=own_id)
    check("tenant_admin gets their own account", await svc.get_account(own_id, user) is own)

    # ...and sees exactly it in the list (count query, then the page).
    db = FakeSession([FakeResult(1), FakeResult(None, rows=[own])])
    svc = AccountService(db=db, redis=None)
    accounts, total = await svc.list_accounts(user)
    check("list has their one account", accounts == [own], f"got {len(accounts)}")
    check("total is 1", total == 1, f"total={total}")

    # A super_admin still reaches any account and sees the unscoped list.
    other = Account(id=uuid.uuid4(), name="Cafe", slug="cafe", tenancy_type="single")
    db = FakeSession([FakeResult(other)])
    svc = AccountService(db=db, redis=None)
    root = admin(role="super_admin", account_id=None)
    check("super_admin reaches an account it doesn't own", await svc.get_account(other.id, root) is other)

    db = FakeSession([FakeResult(2), FakeResult(None, rows=[own, other])])
    svc = AccountService(db=db, redis=None)
    accounts, total = await svc.list_accounts(root)
    check("super_admin sees all accounts", accounts == [own, other], f"got {len(accounts)}")
    check("total is 2", total == 2, f"total={total}")


# ---------------------------------------------------------------- main


async def main():
    # Stub the preset-tool seeding that create_account does at the end.
    import app.services.tool_registry as tr_mod

    tr_mod.ToolRegistry = FakeToolRegistry

    print("=" * 70)
    print("Tenancy guard tests — AccountService (no DB, faked session)")
    print("=" * 70)

    for test in (
        test_second_tenant_rejected,
        test_first_tenant_allowed,
        test_super_admin_exempt,
        test_multi_to_single_blocked_with_active_subs,
        test_multi_to_single_allowed_when_clean,
        test_single_to_multi_allowed,
        test_unrelated_update_untouched,
        test_new_account_sees_no_accounts,
        test_tenant_admin_cannot_reach_another_account,
        test_scoped_access_still_works,
    ):
        try:
            await test()
        except Exception as e:  # noqa: BLE001
            import traceback

            RESULTS.append((test.__name__, False, f"{type(e).__name__}: {e}"))
            print(f"  ERROR  {test.__name__}")
            traceback.print_exc()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 70)
    print(f"{passed}/{total} checks passed")
    print("=" * 70)
    if passed != total:
        print("\nFailures:")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}: {detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

