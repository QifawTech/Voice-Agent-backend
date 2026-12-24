"""
Tests for the Sales Assistant foundation — the parts that need no database.

The problems these guard against:
  - A customer's "Hi" costs an AI call, or "cancel" silently ends their chat.
  - One business's Meta app signs a message that we handle as another
    business's customer.
  - A reply whose result we never heard is sent a second time.
  - Somebody writes "saree" into the engine, and the next industry needs a
    code change.

No database, no Redis, no network (testenv refuses it).

    python test_sales_foundation.py
"""

import ast
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import testenv  # noqa: F401  Must precede every app import.

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")

import httpx  # noqa: E402

from app.services.sales import config as cfgmod  # noqa: E402
from app.services.sales.decision import (  # noqa: E402
    ChatState,
    Incoming,
    decide,
    is_stop,
    looks_like_greeting,
)
from app.services.sales.routing import (  # noqa: E402
    NumberOwner,
    authorize_account_change,
    authorize_change,
    matched_secrets,
)
from app.services.sales.sender import (  # noqa: E402
    SIMULATOR_WHATSAPP,
    MetaCloudSender,
    read_response,
    text_message,
)

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def refused(build) -> str | None:
    try:
        build()
    except ValueError as exc:
        return str(exc)
    return None


NOW = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------- config


def test_config():
    print("\n1. What a business configures is checked, and has no industry in it")
    default = cfgmod.SalesConfig()
    check("the defaults are valid on their own", default.first_stage() == "new")
    presets = cfgmod.list_presets()
    ids = {p["id"] for p in presets}
    check("five starter packs ship", {"generic", "retail_showroom", "real_estate",
                                     "software_services", "education"} <= ids, sorted(ids))
    for p in presets:
        c = cfgmod.load_preset(p["id"])
        check(f"preset '{p['id']}' is valid and has a won stage",
              any(s.kind == "won" for s in c.pipeline_stages))

    base = {"lead_fields": [{"key": "budget", "label": "Budget", "type": "money"}]}
    msg = refused(lambda: cfgmod.validate_config({
        **base, "pipeline_stages": [{"key": "new", "label": "New"},
                                    {"key": "won", "label": "Won", "kind": "won", "ai_may_set": True}]}))
    check("a won stage the AI could set is refused", msg and "never the assistant" in msg, msg)
    c = cfgmod.validate_config({"pipeline_stages": [{"key": "new", "label": "New"},
                                                   {"key": "paid", "label": "Paid", "kind": "won"}]})
    check("a won stage with nothing more said is safe by default (assistant cannot set it)",
          c.pipeline_stages[1].ai_may_set is False and c.pipeline_stages[0].ai_may_set is True)
    msg = refused(lambda: cfgmod.validate_config({
        "lead_fields": [{"key": "type", "label": "Type", "type": "choice"}]}))
    check("a choice with no options is refused", msg and "at least one option" in msg, msg)
    msg = refused(lambda: cfgmod.validate_config({
        **base, "qualification_rules": [{"stage": "qualified", "all": [{"field": "colour"}]}]}))
    check("a rule on a field that does not exist is refused", msg and "'colour'" in msg, msg)
    msg = refused(lambda: cfgmod.validate_config({
        **base, "qualification_rules": [{"stage": "converted", "all": [{"field": "budget"}]}]}))
    check("a rule cannot mark a sale confirmed", msg and "confirmed sale" in msg, msg)
    msg = refused(lambda: cfgmod.validate_config({
        "lead_fields": [{"key": "a", "label": "A"}, {"key": "a", "label": "B"}]}))
    check("two fields with one key are refused", msg and "share the key" in msg, msg)
    msg = refused(lambda: cfgmod.validate_config({"lead_fields": [{"key": "Bad Key", "label": "x"}]}))
    check("a key with spaces is refused with a sentence", msg and "lowercase" in msg, msg)
    check("a broken saved config falls back to defaults when a message arrives",
          cfgmod.read_config({"pipeline_stages": "nonsense"}).first_stage() == "new")

    r = cfgmod.render("Hello{customer_name_comma}! Thanks for messaging {business_name}.",
                      business_name="Kanchi Silks", customer_name="Priya")
    check("blanks are filled", r == "Hello, Priya! Thanks for messaging Kanchi Silks.", r)
    r = cfgmod.render("Hello{customer_name_comma}! {oops", business_name="", customer_name=None)
    check("no name, no business, a stray brace: still a sentence", r == "Hello! {oops", r)


# ---------------------------------------------------------------- decisions


def state(**kw):
    base = dict(agent_active=True, mode="ai", opted_out=False, customer_name="Priya",
                last_handled_at=None, handled_before=0)
    base.update(kw)
    return ChatState(**base)


def msg(text, kind="text", at=NOW, **kw):
    return Incoming(id=str(uuid.uuid4()), kind=kind, text=text, received_at=at, **kw)


def types(actions):
    return [a.type for a in actions]


def test_decisions():
    print("\n2. Plain rules decide what they can; nothing here needs the AI")
    cfg = cfgmod.SalesConfig(business=cfgmod.Business(name="Kanchi Silks"))

    a = decide(cfg, state(), msg("Hi"))
    check("a first 'Hi' gets the welcome and nothing else", types(a) == ["send_text"], types(a))
    check("the welcome uses the business and customer name",
          "Kanchi Silks" in a[0].text and "Priya" in a[0].text, a[0].text)
    check("the welcome is keyed to the message, so it cannot be queued twice",
          a[0].dedupe_key.startswith("welcome:"))

    a = decide(cfg, state(), msg("Hi, do you deliver to Madurai?"))
    check("a first message with a question: the AI answers and greets in one reply (phase 2)",
          types(a) == ["ask_ai"] and a[0].fold_in_welcome, types(a))

    later = state(handled_before=3, last_handled_at=NOW - timedelta(hours=1))
    a = decide(cfg, later, msg("blue one under 5000?"))
    check("a later question: no second welcome, the AI answers", types(a) == ["ask_ai"]
          and not a[0].fold_in_welcome, types(a))

    long_gap = state(handled_before=3, last_handled_at=NOW - timedelta(days=30))
    check("back after a month: welcomed again",
          types(decide(cfg, long_gap, msg("Hello"))) == ["send_text"])

    a = decide(cfg, later, msg("STOP"))
    check("STOP: opt out, then one confirmation", types(a) == ["opt_out", "send_text"], types(a))
    check("STOP twice: nothing more is sent",
          decide(cfg, state(opted_out=True, handled_before=1, last_handled_at=NOW), msg("stop")) == [])
    stopped = state(opted_out=True, handled_before=2, last_handled_at=NOW - timedelta(days=30))
    a = decide(cfg, stopped, msg("Hi"))
    check("after STOP, 'Hi' gets no welcome: a person is told instead (support, not marketing)",
          types(a) == ["flag"] and "opting out" in a[0].reason, types(a))
    check("after STOP, a question does not go to the AI", types(decide(cfg, stopped, msg("price of blue saree?")))
          == ["flag"])
    check("after STOP, in human mode: nothing (the owner already has the chat)",
          decide(cfg, state(opted_out=True, mode="human", handled_before=2, last_handled_at=NOW), msg("hi")) == [])
    a = decide(cfg, stopped, msg("START"))
    check("START: opt back in, with one confirmation", types(a) == ["opt_in", "send_text"], types(a))
    check("'start' inside a sentence does not opt back in",
          types(decide(cfg, stopped, msg("when does the sale start?"))) == ["flag"])
    check("Tamil STOP works", is_stop("நிறுத்து"))
    check("'cancel' alone is NOT an opt-out in a sales chat", not is_stop("cancel"))
    check("'I will stop by on Saturday' is not an opt-out", not is_stop("I will stop by on Saturday"))
    check("an owner's own stop word works",
          is_stop("Remove me", cfgmod.SalesConfig(extra_stop_words=["remove me"]).extra_stop_words))

    check("owner has taken over: nothing automatic",
          decide(cfg, state(mode="human"), msg("Hi")) == [])
    check("agent switched off: nothing automatic",
          decide(cfg, state(agent_active=False), msg("Hi")) == [])
    check("a reaction is never answered", decide(cfg, state(), msg(None, kind="reaction")) == [])
    a = decide(cfg, state(), msg(None, kind="image"))
    check("a photo as the first message: welcome, and the owner is told",
          types(a) == ["send_text", "flag"] and "photo" in a[1].reason, a[-1].reason)
    a = decide(cfg, later, msg("Price List", kind="interactive", button_id="b1"))
    check("a tap on a button that no longer exists goes to the AI with its title",
          types(a) == ["ask_ai"] and "Price List" in a[0].instructions)

    check("'Vanakkam' is a greeting", looks_like_greeting("Vanakkam!"))
    check("'hi sir' is a greeting", looks_like_greeting("hi sir"))
    check("a link's pre-filled text with its code is a greeting",
          looks_like_greeting("Hi, I saw your Diwali saree offer (DIW25)",
                              ["Hi, I saw your Diwali saree offer (DIW25)"]))
    check("a real question is not", not looks_like_greeting("Hi, is there parking?"))


# ---------------------------------------------------------------- routing


def owner(kind="sales", secret="shop-secret", waba="waba-1", pid="pid-1"):
    return NumberOwner(agent_id=uuid.uuid4(), agent_type=kind, phone_number_id=pid,
                       business_account_id=waba, app_secret=secret)


def test_routing():
    print("\n3. A message is handled only for the business whose app signed it")
    shop = owner()
    m = frozenset({"shop-secret"})
    v = authorize_change(phone_number_id="pid-1", waba_id="waba-1", owners=[shop],
                         matched=m, platform_secret="platform")
    check("signed by the shop's own app: the shop's sales agent", v.route == "sales" and v.owner is shop)

    v = authorize_change(phone_number_id="pid-1", waba_id="waba-1", owners=[shop],
                         matched=frozenset({"tuition-secret"}), platform_secret="platform")
    check("signed by ANOTHER business's app: refused", v.route == "reject"
          and v.reason == "signed_by_another_app", v.reason)

    v = authorize_change(phone_number_id="pid-1", waba_id="waba-1", owners=[shop],
                         matched=frozenset({"platform"}), platform_secret="platform")
    check("the shop has its own app, so the platform's signature is not enough", v.route == "reject")

    via_platform = owner(secret=None)
    v = authorize_change(phone_number_id="pid-1", waba_id="waba-1", owners=[via_platform],
                         matched=frozenset({"platform"}), platform_secret="platform")
    check("a number connected through the platform's app: the platform signs", v.route == "sales")

    v = authorize_change(phone_number_id="pid-1", waba_id="waba-OTHER", owners=[shop],
                         matched=m, platform_secret="platform")
    check("right app, wrong WhatsApp Business Account: refused",
          v.route == "reject" and v.reason == "wrong_business_account")

    v = authorize_change(phone_number_id="pid-x", waba_id="w", owners=[],
                         matched=frozenset({"platform"}), platform_secret="platform")
    check("a number nobody saved, platform-signed: today's reminder path", v.route == "reminder")
    v = authorize_change(phone_number_id="pid-x", waba_id="w", owners=[],
                         matched=m, platform_secret="platform")
    check("a number nobody saved, signed only by a business app: refused", v.route == "reject")

    clinic = owner(kind="nudge", secret="clinic-secret")
    v = authorize_change(phone_number_id="pid-1", waba_id="waba-1", owners=[shop, clinic],
                         matched=m, platform_secret="platform")
    check("a number shared by sales and reminders: never guessed", v.route == "reject"
          and v.reason == "number_shared_with_sales_agent")
    v = authorize_change(phone_number_id="pid-1", waba_id="waba-1", owners=[clinic],
                         matched=frozenset({"clinic-secret"}), platform_secret="platform")
    check("a clinic's own number for reminders: the reminder path", v.route == "reminder")

    check("template changes: platform-signed accepted",
          authorize_account_change(waba_id="w", secret_accounts={}, matched=frozenset({"platform"}),
                                   platform_secret="platform"))
    check("template changes: an app may only report its own account",
          authorize_account_change(waba_id="waba-1", secret_accounts={"shop-secret": {"waba-1"}},
                                   matched=m, platform_secret="platform")
          and not authorize_account_change(waba_id="waba-2", secret_accounts={"shop-secret": {"waba-1"}},
                                           matched=m, platform_secret="platform"))
    check("matched_secrets ignores blanks and only keeps real matches",
          matched_secrets(["", None, "a", "b"], lambda s: s == "b") == frozenset({"b"}))


# ---------------------------------------------------------------- sender


class _Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class _Client:
    def __init__(self, raise_exc=None, response=None):
        self.raise_exc = raise_exc
        self.response = response
        self.posted = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        self.posted = json
        if self.raise_exc:
            raise self.raise_exc
        return self.response


def test_sender():
    print("\n4. 'Did it send?' has three answers, and only a clear 'no' is retried")
    o = read_response(_Resp(200, {"messages": [{"id": "wamid.1"}]}))
    check("Meta answered with an id: sent", o.result == "sent" and o.wa_message_id == "wamid.1")
    o = read_response(_Resp(200, {}))
    check("accepted but no id: uncertain, never resent", o.result == "uncertain")
    o = read_response(_Resp(400, {"error": {"code": 131026, "message": "x"}}))
    check("not on WhatsApp: failed for good, with a sentence",
          o.result == "failed" and not o.retryable and "not on WhatsApp" in o.error, o.error)
    o = read_response(_Resp(429, {"error": {"code": 130429}}))
    check("rate limited: failed, retry later", o.result == "failed" and o.retryable)
    o = read_response(_Resp(502, None))
    check("a bare 502: uncertain (it may have gone out)", o.result == "uncertain")

    async def run(exc=None, response=None):
        client = _Client(exc, response)
        out = await MetaCloudSender(lambda: client).send(
            wa=SIMULATOR_WHATSAPP, to="919840000000", message=text_message("hi"),
            callback_data="row-id")
        return out, client

    o, _ = asyncio.run(run(httpx.ConnectError("refused")))
    check("could not even connect: nothing reached Meta, safe to retry",
          o.result == "failed" and o.retryable)
    o, _ = asyncio.run(run(httpx.ReadTimeout("slow")))
    check("timed out after sending: uncertain, NOT retried", o.result == "uncertain" and not o.retryable)
    o, c = asyncio.run(run(response=_Resp(200, {"messages": [{"id": "wamid.2"}]})))
    check("every send carries our row id for Meta to echo back",
          c.posted["biz_opaque_callback_data"] == "row-id" and c.posted["to"] == "919840000000")


# ---------------------------------------------------------------- no industry in the engine


INDUSTRY_WORDS = (
    "saree", "silk", "sari", "property", "apartment", "villa", "bhk", "sqft", "plot",
    "software", "tuition", "course", "student", "restaurant", "menu", "clinic",
    "real estate", "real_estate", "kanchi", "diwali",
)


import builtins as _builtins_module

_BUILTINS = set(dir(_builtins_module))


def _code_strings(path: Path) -> list[str]:
    """Identifiers and string literals, without docstrings and comments."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
                docstrings.add(id(body[0].value))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            out.append(node.value)
        elif isinstance(node, ast.Name):
            # Python's own built-ins (the @property decorator) are not
            # industry words.
            if node.id not in _BUILTINS:
                out.append(node.id)
        elif isinstance(node, ast.Attribute):
            out.append(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append(node.name)
    return out


def test_industry_free():
    print("\n5. The engine's code names no industry (examples in comments are fine)")
    here = Path(__file__).resolve().parent
    files = sorted((here / "app" / "services" / "sales").glob("*.py")) + [
        here / "app" / "models" / "sales.py",
        here / "app" / "routes" / "sales.py",
        here / "app" / "schemas" / "sales.py",
        here / "app" / "sales_worker.py",
    ]
    hits = []
    for path in files:
        for s in _code_strings(path):
            low = s.casefold()
            for word in INDUSTRY_WORDS:
                if word in low:
                    hits.append(f"{path.name}: {word!r} in {s[:40]!r}")
    check(f"no industry words in {len(files)} engine files", not hits, "; ".join(hits[:5]))


def test_worker_wait():
    print("\n6. The worker's wait for new messages ends before Redis gives up on it")
    import re

    from app.services.sales import queue as q

    src = (Path(__file__).resolve().parent / "app" / "redis_client.py").read_text(encoding="utf-8")
    m = re.search(r"socket_timeout=(\d+)", src)
    limit = int(m.group(1)) if m else 0
    check("one wait is shorter than the Redis client's timeout",
          m and q.POP_WAIT_SECONDS < limit, f"wait {q.POP_WAIT_SECONDS}s, timeout {limit}s")


def main() -> int:
    test_config()
    test_decisions()
    test_routing()
    test_sender()
    test_industry_free()
    test_worker_wait()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
