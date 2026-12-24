"""
Sales Assistant phase 6: the security and reliability audit, as checks.

Run against the throwaway test database and test Redis (see CLAUDE.md):

    python test_sales_security.py

The other suites test features and look at safety on the way. This one starts
from the question "how would this go wrong, or be made to go wrong?":

   1. Every sales route, found by asking the app itself: refused without a
      login, refused to another business, and refused when the id in the
      address belongs to a sister business. A route added later is checked
      without anybody remembering to add it here.
   2. The webhook: huge bodies, odd signatures, characters Postgres cannot hold.
   3. Guessing passwords.
   4. A message whose handling keeps crashing: retried, then given to the
      owner. Never forever, and never paying for the AI forever.
   5. A STOP is not held up by a broken message before it.
   6. Files: names in Tamil, sizes, and what they really are.
   7. Logs hold no customer numbers, words or passwords.
   8. The check to run before a deploy says no when it should.

No real AI, WhatsApp or email.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testenv  # noqa: F401  Must precede every app import.

import structlog  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

import app.redis_client as redis_client  # noqa: E402
import test_sales_automation as base  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.database import async_session_factory  # noqa: E402
from app.middleware import body_limit, login_limiter  # noqa: E402
from app.middleware.auth import get_current_user  # noqa: E402
from app.models.admin_user import AdminUser  # noqa: E402
from app.models.sales import (  # noqa: E402
    SalesCampaign,
    SalesEscalation,
    SalesKnowledge,
    SalesMedia,
    SalesMessage,
    SalesOffer,
    SalesOffering,
    SalesSavedMessage,
    SalesSettings,
)
from app.models.sales_automation import SalesBroadcast, SalesFollowup, SalesFollowupRule  # noqa: E402
from app.services.sales import ai as ai_mod  # noqa: E402
from app.services.sales import processor, storage  # noqa: E402
from app.services.sales.inbound import ingest_change, storable  # noqa: E402

Chat, ScriptLLM, plain, check, now = base.Chat, base.ScriptLLM, base.plain, base.check, base.now
RESULTS = base.RESULTS
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


async def rows(model, *where):
    async with async_session_factory() as db:
        return (await db.execute(select(model).where(*where))).scalars().all()


def anonymous(w):
    """A caller with no login: the real check, not the tests' stand-in."""
    w.app.dependency_overrides.pop(get_current_user, None)
    return AsyncClient(transport=ASGITransport(app=w.app, raise_app_exceptions=False), base_url="http://t")


# ================================================================ 1: every route


async def things(w, key: str) -> dict:
    """One of everything in a business. Returns the ids by address name."""
    agent = w.agents[key]
    chat = Chat(w, key, f"sec{key[:3]}", name="Priya")
    await chat.send("Do you have a green saree?")
    conv = await chat.conv()
    ids = {"conversation_id": conv.id, "contact_id": conv.contact_id, "lead_id": conv.lead_id}
    made = {
        "offering_id": SalesOffering(agent_id=agent.id, kind="product", name="Secret saree"),
        "knowledge_id": SalesKnowledge(agent_id=agent.id, title="Secret", body="Secret answer"),
        "offer_id": SalesOffer(agent_id=agent.id, name="Secret offer", discount_type="percent", value=10),
        "saved_id": SalesSavedMessage(agent_id=agent.id, name="Secret", body="Secret body"),
    }
    async with async_session_factory() as db:
        db.add_all(made.values())
        campaign = SalesCampaign(agent_id=agent.id, name="Secret", code=f"SEC{key[:3].upper()}", objective="enquiry",
                                 starts_at=now() - timedelta(days=1), ends_at=now() + timedelta(days=5),
                                 prefilled_message="Hi")
        esc = SalesEscalation(agent_id=agent.id, conversation_id=conv.id, question="Secret?", reason_code="other",
                              reason="", dedupe_key=f"sec-{uuid.uuid4().hex}", status="open", notify_status="off",
                              first_raised_at=now(), last_raised_at=now())
        bc = SalesBroadcast(agent_id=agent.id, name="Secret broadcast")
        rule = SalesFollowupRule(agent_id=agent.id, name="Secret rule", trigger="no_reply")
        db.add_all([campaign, esc, bc, rule])
        await db.flush()
        fu = SalesFollowup(agent_id=agent.id, rule_id=rule.id, conversation_id=conv.id, contact_id=conv.contact_id,
                           anchor="x", idempotency_key=uuid.uuid4().hex, due_at=now() + timedelta(days=3))
        db.add(fu)
        await db.commit()
        ids |= {k: v.id for k, v in made.items()}
        ids |= {"campaign_id": campaign.id, "escalation_id": esc.id, "broadcast_id": bc.id, "rule_id": rule.id,
                "followup_id": fu.id}
    async with w.http() as http:
        r = await http.post(f"/api/v1/agents/{agent.id}/sales/media", files={"file": ("a.png", PNG, "image/png")})
        ids["media_id"] = r.json()["id"]
    t = await base.mapping_for(w, key, "checking_in", {
        "variables": {"body.1": {"source": "customer.name", "fallback": "there"},
                      "body.2": {"source": "fixed", "value": "your enquiry"}, "body.3": {"source": "business.name"}},
        "button_actions": {}})
    ids["template_id"] = t.json()["mapping"]["id"]
    return ids


def bodies(ids: dict) -> dict:
    """A body each route would accept from its own owner, so a refusal is about WHO, not WHAT."""
    offering = {"json": {"name": "Hacked"}}
    knowledge = {"json": {"title": "Hacked", "body": "Hacked"}}
    offer = {"json": {"name": "Hacked", "discount_type": "percent", "value": 99}}
    saved = {"json": {"name": "Hacked", "body": "Hacked"}}
    campaign = {"json": {"name": "Hacked", "code": "HACK", "objective": "enquiry", "prefilled_message": "Hi",
                         "starts_at": now().isoformat(), "ends_at": (now() + timedelta(days=1)).isoformat()}}
    rule = {"json": {"name": "Hacked", "trigger": "no_reply"}}
    return {
        "PUT settings": {"json": {"config": {}}},
        "POST settings/apply-preset": {"json": {"preset": "retail_showroom"}},
        "POST simulate": {"json": {"text": "hello"}},
        "POST offerings": offering, "PATCH offerings/{offering_id}": offering,
        "POST offerings/import": {"files": {"file": ("a.csv", b"name\nHacked\n", "text/csv")}},
        "POST knowledge": knowledge, "PATCH knowledge/{knowledge_id}": knowledge,
        "POST offers": offer, "PATCH offers/{offer_id}": offer,
        "POST media": {"files": {"file": ("a.png", PNG, "image/png")}},
        "POST saved-messages": saved, "PATCH saved-messages/{saved_id}": saved,
        "POST campaigns": campaign, "PATCH campaigns/{campaign_id}": campaign,
        "POST inbox/{conversation_id}/messages": {"json": {"kind": "text", "text": "Hacked",
                                                           "client_id": uuid.uuid4().hex}},
        "POST inbox/{conversation_id}/notes": {"json": {"body": "Hacked"}},
        "POST escalations/{escalation_id}/resolve": {"json": {}},
        "POST leads": {"json": {"conversation_id": str(ids["conversation_id"])}},
        "PATCH leads/{lead_id}": {"json": {"title": "Hacked"}},
        "POST leads/{lead_id}/stage": {"json": {"stage": "won"}},
        "PUT templates/mapping": {"json": {"name": "checking_in", "language": "en"}},
        "POST templates/{template_id}/preview": {"json": {}},
        "POST conversations/{conversation_id}/send-template": {
            "json": {"template_id": str(ids["template_id"]), "client_id": uuid.uuid4().hex}},
        "POST contacts/{contact_id}/consent": {"json": {"action": "grant", "evidence": "Hacked", "scope": "Offers"}},
        "POST followup-rules": rule, "PUT followup-rules/{rule_id}": rule,
        "POST broadcasts": {"json": {"name": "Hacked"}}, "PUT broadcasts/{broadcast_id}": {"json": {"name": "Hacked"}},
        "POST broadcasts/{broadcast_id}/schedule": {
            "json": {"confirm": True, "preview_token": "a" * 64, "expected_recipients": 1}},
    }


def sales_routes(app):
    out = []
    for r in app.routes:
        path = getattr(r, "path", "")
        if path.startswith("/api/v1/") and "/sales/" in path:
            out += [(m, path) for m in sorted(r.methods - {"HEAD", "OPTIONS"})]
    return sorted(out, key=lambda x: (x[0] == "DELETE", x[1], x[0]))


async def snapshot(w) -> dict:
    """Everything the attacks could have changed, counted and read."""
    out = {}
    for model in (SalesOffering, SalesKnowledge, SalesOffer, SalesMedia, SalesSavedMessage, SalesCampaign,
                  SalesEscalation, SalesBroadcast, SalesFollowupRule, SalesFollowup, SalesMessage, SalesSettings):
        cols = [c for c in model.__table__.columns if c.name != "updated_at"]
        async with async_session_factory() as db:
            got = (await db.execute(select(*cols).where(
                model.agent_id.in_([a.id for a in w.agents.values()])))).all()
        out[model.__name__] = sorted(str(tuple(r)) for r in got)
    return out


async def test_every_route(w):
    print("\n1. Every sales route: no login, another business, a sister business")
    retail = await things(w, "retail")
    routes = sales_routes(w.app)
    known = bodies(retail)
    check(f"the app was asked for its sales routes ({len(routes)} found)", len(routes) >= 60, len(routes))

    def request_of(method, path, agent_id):
        short = path.split("/sales/")[1]
        ids = {**retail, "agent_id": agent_id}
        missing = [p for p in re.findall(r"{(\w+)}", path) if p not in ids]
        return short, missing, re.sub(r"{(\w+)}", lambda m: str(ids.get(m[1], uuid.uuid4())), path), \
            known.get(f"{method} {short}", {})

    unknown = [short for m, p in routes for short, missing, *_ in [request_of(m, p, w.agents["retail"].id)] if missing]
    check("every address in those routes could be filled with a real id", not unknown, unknown)
    before = await snapshot(w)

    open_ones = []
    async with anonymous(w) as http:
        for m, p in routes:
            short, _, url, kw = request_of(m, p, w.agents["retail"].id)
            r = await http.request(m, url, **kw)
            if r.status_code != 401:
                open_ones.append((m, short, r.status_code))
    check("without a login: 401 on every one", not open_ones, open_ones)

    leaks = []
    async with w.http(w.stranger) as http:
        for m, p in routes:
            if "{agent_id}" not in p:
                continue
            short, _, url, kw = request_of(m, p, w.agents["retail"].id)
            r = await http.request(m, url, **kw)
            if r.status_code not in (403, 404) or "Secret" in r.text:
                leaks.append((m, short, r.status_code, r.text[:80]))
    check("signed in as another business: refused on every one, and nothing of the owner's is in the answer",
          not leaks, leaks)

    # Same owner, another of their businesses. "simulate"-style routes with no
    # second id are allowed here: it IS their business.
    crossed = []
    async with w.http() as http:
        for m, p in routes:
            nested = [x for x in re.findall(r"{(\w+)}", p) if x != "agent_id"]
            if not nested:
                continue
            short, _, url, kw = request_of(m, p, w.agents["realty"].id)
            r = await http.request(m, url, **kw)
            if r.status_code != 404 or "Secret" in r.text:
                crossed.append((m, short, r.status_code, r.text[:80]))
    check("an id from the owner's saree shop used under the owner's property business: 404 on every one",
          not crossed, crossed)
    after = await snapshot(w)
    check("after all of those attempts, nothing in any business was changed",
          before == after, [k for k in before if before[k] != after[k]])

    # Ids inside the body, not the address.
    async with w.http() as http:
        url = f"/api/v1/agents/{w.agents['realty'].id}/sales"
        tries = {
            "a lead for another business's chat": await http.post(
                f"{url}/leads", json={"conversation_id": str(retail["conversation_id"])}),
            "a photo attached to another business's item": await http.post(
                f"{url}/media", files={"file": ("a.png", PNG, "image/png")},
                data={"offering_id": str(retail["offering_id"])}),
            "a saved message with another business's photo": await http.post(
                f"{url}/saved-messages", json={"name": "x", "body": "x", "media_id": str(retail["media_id"])}),
            "a broadcast with another business's template": await http.post(
                f"{url}/broadcasts", json={"name": "x", "template_id": str(retail["template_id"])}),
            "a follow-up rule with another business's template": await http.post(
                f"{url}/followup-rules", json={"name": "x", "trigger": "no_reply",
                                               "template_id": str(retail["template_id"])}),
        }
    for name, r in tries.items():
        check(f"refused: {name}", r.status_code in (404, 409, 422) and "Secret" not in r.text,
              f"{r.status_code} {r.text[:120]}")


async def test_login_and_tokens(w):
    print("\n2. Logging in, and guessing")
    s = uuid.uuid4().hex[:8]
    email, pw = f"guess-{s}@example.com", "Right-password-2026!"
    async with anonymous(w) as http:
        r = await http.post("/api/v1/auth/register", json={
            "email": email, "password": pw, "full_name": "Lakshmi", "role": "super_admin",
            "account_id": str(w.acc.id)})
        me = (await rows(AdminUser, AdminUser.email == email))[0]
        check("registering cannot choose a role or join somebody's account",
              r.status_code == 201 and me.role == "tenant_admin" and me.account_id is None, r.text[:200])
        for _ in range(3):
            await http.post("/api/v1/auth/login", json={"email": email, "password": "wrong"})
        ok = await http.post("/api/v1/auth/login", json={"email": email, "password": pw})
        check("a few typing mistakes, then the right password: logged in", ok.status_code == 200, ok.status_code)
        codes = [(await http.post("/api/v1/auth/login", json={"email": email, "password": f"guess{i}"})).status_code
                 for i in range(login_limiter.MAX_FAILURES + 2)]
        check("ten wrong passwords are answered, the next ones are refused (429)",
              codes == [401] * login_limiter.MAX_FAILURES + [429, 429], codes)
        r = await http.post("/api/v1/auth/login", json={"email": email.upper(), "password": pw})
        check("writing the email in capitals does not give more guesses", r.status_code == 429, r.status_code)
        check("the answer says how long to wait", 0 < int(r.headers.get("retry-after", 0)) <= 900)
        r = await http.post("/api/v1/auth/login", json={"email": f"other-{s}@example.com", "password": "x"})
        check("other people's logins are not affected", r.status_code == 401, r.status_code)
        with mock.patch.object(login_limiter, "get_redis_sync", side_effect=RuntimeError("Redis is down")):
            r = await http.post("/api/v1/auth/login", json={"email": email, "password": pw})
        check("Redis down: the owner can still log in", r.status_code == 200, r.status_code)
        token = ok.json()["access_token"]
        head, body, sig = token.split(".")
        for name, bad in (("changed", f"{head}.{body[:-2]}xx.{sig}"), ("unsigned", f"{head}.{body}."),
                          ("nonsense", "abc")):
            r = await http.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {bad}"})
            check(f"a {name} login token is refused", r.status_code == 401, r.status_code)
        async with async_session_factory() as db:
            await db.execute(update(AdminUser).where(AdminUser.id == me.id).values(is_active=False))
            await db.commit()
        r = await http.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        check("a switched-off user is refused at once, with a token that is still in date", r.status_code == 403)
        async with async_session_factory() as db:
            await db.delete(await db.get(AdminUser, me.id))
            await db.commit()


# ================================================================ 3: the webhook


def signed(payload, secret):
    raw = json.dumps(payload).encode()
    return raw, {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(),
                 "Content-Type": "application/json"}


def delivery(w, key, *messages):
    return {"object": "whatsapp_business_account", "entry": [{"id": w.waba[key], "changes": [
        {"field": "messages", "value": {"messaging_product": "whatsapp",
                                        "metadata": {"phone_number_id": f"pid-{key}-{w.s}"},
                                        "contacts": [{"wa_id": messages[0]["from"], "profile": {"name": "Pri\x00ya"}}],
                                        "messages": list(messages)}}]}]}


def text(frm, body):
    return {"from": frm, "id": f"wamid.{uuid.uuid4().hex}", "type": "text",
            "timestamp": str(int(now().timestamp())), "text": {"body": body}}


async def test_webhook(w):
    print("\n3. The webhook, which anybody on the internet can call")
    url, secret = "/api/v1/webhooks/whatsapp", get_settings().WHATSAPP_APP_SECRET or "platform-secret"
    with mock.patch.object(get_settings(), "WHATSAPP_APP_SECRET", secret):
        async with anonymous(w) as http:
            big = b"x" * (body_limit.WEBHOOK_MAX_BYTES + 1)
            r = await http.post(url, content=big)
            check("a body over 4 MB is refused before it is read", r.status_code == 413, r.status_code)

            async def pieces():
                for _ in range(6):
                    yield b"x" * body_limit.MB

            r = await http.post(url, content=pieces())
            check("the same when its size was not announced", r.status_code == 413, r.status_code)
            raw, headers = signed(delivery(w, "retail", text("919800000001", "Hi")), secret)
            for name, value in (("none", None), ("a wrong one", "sha256=" + "0" * 64), ("empty", ""),
                                ("not even letters", b"sha256=\xe0\xae\xaa\xff"), ("another kind", "sha1=abc")):
                h = {k: v for k, v in headers.items() if k != "X-Hub-Signature-256"}
                if value is not None:
                    h["X-Hub-Signature-256"] = value
                r = await http.post(url, content=raw, headers=h)
                check(f"signature: {name}: refused", r.status_code == 403, r.status_code)
            r = await http.get(url, params={"hub.mode": "subscribe", "hub.verify_token": "தமிழ்", "hub.challenge": "1"})
            check("a verify token in another alphabet is refused, not a server error", r.status_code in (403, 503),
                  r.status_code)

            odd, good = text("919800000002", "Hel\x00lo \ud83d saree"), text("919800000002", "Second message")
            raw, headers = signed(delivery(w, "retail", odd, good), secret)
            r = await http.post(url, content=raw, headers=headers)
            kept = await rows(SalesMessage, SalesMessage.wa_message_id.in_([odd["id"], good["id"]]))
            check("a character the database cannot store does not hold up the delivery: 200, both kept",
                  r.status_code == 200 and len(kept) == 2, (r.status_code, len(kept)))
            check("the rest of that message is unchanged", {m.body for m in kept} == {"Hello  saree", "Second message"},
                  [m.body for m in kept])
            r = await http.post(url, content=raw, headers=headers)
            again = await rows(SalesMessage, SalesMessage.wa_message_id.in_([odd["id"], good["id"]]))
            check("Meta sends it all again: 200, still two messages", r.status_code == 200 and len(again) == 2)

            for name, payload in (("a list", []), ("a word", "hi"), ("no entries", {"entry": None}),
                                  ("entries that are words", {"entry": ["x"]}),
                                  ("messages that are words", delivery(w, "retail", good) | {})):
                if name.startswith("messages"):
                    payload["entry"][0]["changes"][0]["value"]["messages"] = ["x", 5, None]
                    payload["entry"][0]["changes"][0]["value"]["contacts"] = ["x"]
                raw, headers = signed(payload, secret)
                r = await http.post(url, content=raw, headers=headers)
                check(f"signed but strange ({name}): accepted and ignored, no endless resending", r.status_code == 200,
                      r.status_code)
            long_id = {**text("9" * 60, "x")}
            raw, headers = signed(delivery(w, "retail", long_id), secret)
            r = await http.post(url, content=raw, headers=headers)
            check("a number too long to be real is left out, not retried", r.status_code == 200, r.status_code)
    check("storable() leaves Tamil, emoji and numbers alone",
          storable({"a": ["வணக்கம் 👋", 5, None, True]}) == {"a": ["வணக்கம் 👋", 5, None, True]})


# ================================================================ 4 and 5: crashes


async def pending_again(chat):
    """What the sweeper does, without waiting five minutes."""
    async with async_session_factory() as db:
        await db.execute(update(SalesMessage).where(
            SalesMessage.conversation_id == chat.conversation_id, SalesMessage.status == "processing")
            .values(status="pending"))
        await db.commit()


async def run(chat, llm=None):
    try:
        return await processor.process_conversation(async_session_factory, chat.conversation_id, sender=chat.sender,
                                                    redis=chat.w.redis, llm=llm or ScriptLLM(plain("Hello!")))
    except Exception as exc:  # noqa: BLE001 — the worker catches it the same way
        return exc


async def store(chat, *texts):
    async with async_session_factory() as db:
        for i, t in enumerate(texts):
            res = await ingest_change(db, agent_id=chat.agent.id, phone_number_id="simulator",
                                      value=base.value_for(chat.wa_id, text=t, name=chat.name),
                                      simulated=True, now=now() + timedelta(milliseconds=i))
            chat.conversation_id = next(iter(res.conversation_ids))
        await db.commit()


async def test_crashes(w):
    print("\n4. A message whose handling keeps crashing")
    chat = Chat(w, "salon", "crash1", name="Priya")
    await store(chat, "What does a haircut cost?")
    llm = ScriptLLM(plain("Let me look."))
    real = processor.queue_message

    async def broken(db, **kw):
        if kw.get("sender") == "ai":
            raise RuntimeError("a bug after the AI answered")
        return await real(db, **kw)

    with mock.patch.object(processor, "queue_message", broken):
        for _ in range(20):
            await run(chat, llm)
    asked = len(llm.calls)
    check("the crash is after the AI answered: 20 rounds, and the AI is asked at most 8 times, not 20",
          0 < asked <= processor.MAX_TRIES, asked)
    m = (await rows(SalesMessage, SalesMessage.conversation_id == chat.conversation_id, SalesMessage.direction == "in"))[0]
    check("then it stops, and the message says why", m.status == "processed" and "stopped trying" in (m.error or ""),
          (m.status, m.error))
    esc = await rows(SalesEscalation, SalesEscalation.conversation_id == chat.conversation_id)
    check("the owner has it as one open question, with the customer's words",
          len(esc) == 1 and esc[0].status == "open" and "haircut" in esc[0].question, [e.question for e in esc])
    await chat.send("Hello again")
    check("the customer's next message is answered as usual", len([o for o in await chat.out() if o.sender == "ai"]) == 1)

    print("\n5. A STOP written after a message that crashes")
    chat = Chat(w, "salon", "crash2", name="Ravi")
    await store(chat, "poison", "STOP")
    real_decide = processor.decide

    def decide(cfg, state, incoming, tapped):
        if incoming.text == "poison":
            raise RuntimeError("a bug for this one message")
        return real_decide(cfg, state, incoming, tapped)

    with mock.patch.object(processor, "decide", decide):
        done_after = None
        for i in range(1, 12):
            await run(chat)
            await pending_again(chat)
            if done_after is None and (await chat.contact()).opted_out_at is not None:
                done_after = i
    check("the STOP counts after a few tries, not never", done_after is not None and done_after <= 4, done_after)
    msgs = {m.body: m for m in await rows(SalesMessage, SalesMessage.conversation_id == chat.conversation_id,
                                          SalesMessage.direction == "in")}
    check("the broken one is given up on and recorded", msgs["poison"].status == "processed"
          and msgs["poison"].attempts == processor.MAX_TRIES, (msgs["poison"].status, msgs["poison"].attempts))
    n = len(await chat.out())
    await run(chat)
    check("and nothing more is sent to somebody who said STOP", len(await chat.out()) == n)

    print("   the daily AI limit counts what was paid for")
    chat = Chat(w, "salon", "cap1", name="Meena")
    async with async_session_factory() as db:
        row = await db.get(SalesSettings, w.agents["salon"].id)
        row.config = {**row.config, "max_ai_replies_per_day": 2}
        await db.commit()
    try:
        llm = ScriptLLM(plain("It costs ₹99,999 and we guarantee it."))
        for i in range(5):
            await chat.send(f"Question {i}", llm=llm)
        out = await chat.out()
        turns = len([o for o in out if (o.dedupe_key or "").startswith("ai:")])
        capped = len([o for o in out if (o.dedupe_key or "").startswith("cap:")])
        check("answers that failed the check count too: 2 AI turns, then the limit", (turns, capped) == (2, 3),
              (turns, capped))
        check("none of the made-up prices was sent", not any("99,999" in (o.body or "") for o in out))
    finally:
        async with async_session_factory() as db:
            row = await db.get(SalesSettings, w.agents["salon"].id)
            row.config = {**row.config, "max_ai_replies_per_day": 40}
            await db.commit()


# ================================================================ 6: files and forms


async def test_files(w):
    print("\n6. Files, and values that cannot be saved")
    url = f"/api/v1/agents/{w.agents['gym'].id}/sales"
    async with w.http() as http:
        r = await http.post(f"{url}/media", files={"file": ("பட்டு புடவை.png", PNG, "image/png")})
        mid = r.json()["id"]
        check("a photo with a Tamil name is kept under that name", r.json()["filename"] == "பட்டு புடவை.png", r.text[:200])
        r = await http.get(f"{url}/media/{mid}/file")
        check("and can be opened again", r.status_code == 200 and r.content == PNG, r.status_code)
        root = storage.get_storage().root
        repo = os.path.dirname(os.path.abspath(__file__))
        check("a test's upload goes to a throwaway folder, never the repo's storage/",
              not str(root).lower().startswith(repo.lower()) and any(root.rglob("*.png")), root)
        check("the browser gets the real name", "filename*=UTF-8''%E0%AE%AA" in r.headers.get("content-disposition", ""))
        check("it is private and never guessed to be something else",
              "private" in r.headers["cache-control"] and r.headers["x-content-type-options"] == "nosniff")
        r = await http.post(f"{url}/media", files={"file": ('a"\r\nSet-Cookie: x=1;/../b.png', PNG, "image/png")})
        r2 = await http.get(f"{url}/media/{r.json()['id']}/file")
        check("a file name cannot add a header or a folder", r2.status_code == 200 and "set-cookie" not in r2.headers
              and "/" not in r.json()["filename"], (r.json()["filename"], dict(r2.headers)))
        for name, data in (("a web page called .png", b"<html><script>alert(1)</script>"),
                           ("a program called .pdf", b"MZ\x90\x00"), ("an SVG picture", b"<svg xmlns='x'/>"),
                           ("nothing at all", b"")):
            r = await http.post(f"{url}/media", files={"file": ("x.png", data, "image/png")})
            check(f"refused: {name}", r.status_code == 422, r.status_code)
        r = await http.post(f"{url}/media", files={"file": ("x.pdf", b"%PDF-" + b"0" * (26 * body_limit.MB),
                                                            "application/pdf")})
        check("a 26 MB upload is cut off (413)", r.status_code == 413, r.status_code)
        for bad in ("../../etc/passwd", "agents/x/y.png", "/abs.png", "", None):
            try:
                storage.check_key(bad)
                check(f"storage path {bad!r} is refused", False)
            except ValueError:
                pass
        check("made-up storage paths are refused before any storage is touched", True)
    w.http()  # signed in again, on a client that shows a 500 instead of raising it
    async with AsyncClient(transport=ASGITransport(app=w.app, raise_app_exceptions=False), base_url="http://t") as http:
        for name, path, body in (
                ("a NUL character in a saved message", "saved-messages", {"name": "a\x00b", "body": "x"}),
                ("a NUL character in a catalogue item", "offerings", {"name": "a\x00b"}),
                ("a price with thirty digits", "offerings", {"name": "x", "price": "9" * 30}),
                ("a discount of 10,000,000%", "offers", {"name": "x", "discount_type": "percent", "value": 10_000_000}),
                ("a 50,000-letter answer", "knowledge", {"title": "x", "body": "x" * 50_000}),
                ("a link that is a script", "saved-messages", {"name": "l", "body": "x", "link_url": "javascript:alert(1)"})):
            r = await http.post(f"{url}/{path}", json=body)
            check(f"{name}: 422 with a sentence, not a server error", r.status_code == 422, (r.status_code, r.text[:160]))


# ================================================================ 7: logs


async def test_logs(w):
    print("\n7. What the logs hold")
    chat = Chat(w, "edu", "12345678", name="Kavitha Raman", simulated=False)
    with structlog.testing.capture_logs() as logs:
        await chat.send("My child is Arjun, please call me on 9840012345")
        await chat.send("STOP")
        async with anonymous(w) as http:
            await http.post("/api/v1/auth/login", json={"email": "secret.person@example.com", "password": "Hunter2-pw"})
    blob = json.dumps(logs, default=str, ensure_ascii=False)
    check("the events are there to follow a problem", any(x["event"] == "sales_conversation_processed" for x in logs),
          [x["event"] for x in logs][:10])
    for name, word in (("the customer's number", chat.wa_id), ("the customer's name", "Kavitha"),
                       ("what the customer wrote", "Arjun"), ("a phone number in the text", "9840012345"),
                       ("an email address", "secret.person"), ("a password", "Hunter2"), ("an access token", "EAA-test")):
        check(f"not in the logs: {name}", word not in blob, [x for x in logs if word in str(x)][:1])

    # As production is set up: JSON lines, in a process of its own.
    code = (
        "import testenv, asyncio\n"
        "from sqlalchemy import text\n"
        "from app.database import async_session_factory\n"
        "from app.logger import get_logger, setup_logging\n"
        "setup_logging(debug=False)\n"
        "async def go():\n"
        "    customer_words = 'Arjun 9840012345'\n"
        "    try:\n"
        "        async with async_session_factory() as db:\n"
        "            await db.execute(text('SELECT CAST(:x AS INTEGER) FROM nowhere'), {'x': customer_words})\n"
        "    except Exception as exc:\n"
        "        get_logger('t').exception('it_broke', error=str(exc))\n"
        "asyncio.run(go())\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(os.path.abspath(__file__)),
                          env={**os.environ, "DEBUG": "false"}, capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    line = next((x for x in done.stdout.splitlines() if "it_broke" in x), "{}")
    entry = json.loads(line)
    check("in production a crash is logged with its traceback", "Traceback" in str(entry.get("exception")),
          (line[:300], done.stderr[-300:]))
    check("and without the values the customer sent", "Arjun" not in done.stdout and "9840012345" not in done.stdout,
          line[:600])
    src = io.StringIO()
    async with w.http() as http:
        r = await http.get(f"/api/v1/agents/{w.agents['edu'].id}/channel-settings")
        src.write(r.text)
    check("the channel settings page never gives a saved token back", r.status_code == 200
          and "EAA-test-only" not in src.getvalue(), (r.status_code, r.text[:120]))


# ================================================================ 8: the production check


async def test_production_check(w):
    print("\n8. The check to run before a deploy")
    here = os.path.dirname(os.path.abspath(__file__))
    secret = "Z9" * 20

    def run_check(*args, **env):
        clean = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "HOME", "USERPROFILE")}
        return subprocess.run([sys.executable, "-m", "scripts.production_check", *args], cwd=here,
                              env={**clean, "PYTHONIOENCODING": "utf-8", "APP_ENV_FILE": "no-such-file", **env},
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    good = {"DATABASE_URL": "postgresql+asyncpg://u:p@postgres:5432/v", "SECRET_KEY": secret, "ENCRYPTION_KEY": secret[:32],
            "ENVIRONMENT": "production", "DEBUG": "false", "CORS_ORIGINS": "https://console.example.com",
            "SALES_STORAGE_BACKEND": "s3", "SALES_S3_BUCKET": "b", "SALES_S3_REGION": "ap-south-1",
            "DEEPSEEK_API_KEY": "sk-real", "WHATSAPP_VERIFY_TOKEN": "t", "WHATSAPP_APP_SECRET": "s",
            "SMTP_HOST": "smtp.example.com", "SMTP_FROM": "a@example.com", "LIVEKIT_API_KEY": "real"}
    r = run_check(**good)
    check("a complete set of settings passes", r.returncode == 0 and "0 must be fixed, 0 to decide" in r.stdout,
          r.stdout[-600:] + r.stderr[-600:])
    check("no secret is printed", secret[:32] not in r.stdout and "sk-real" not in r.stdout)
    for name, change in (("the encryption key printed in this repository", {"ENCRYPTION_KEY": "dev-encryption-key-32bytes-long!!"}),
                         ("a short login secret", {"SECRET_KEY": "short"}), ("DEBUG left on", {"DEBUG": "true"}),
                         ("ENVIRONMENT forgotten", {"ENVIRONMENT": "development"}),
                         ("CORS open to everybody", {"CORS_ORIGINS": "*"}),
                         ("S3 chosen without a bucket", {"SALES_S3_BUCKET": ""})):
        r = run_check(**{**good, **change})
        check(f"stops the deploy: {name}", r.returncode == 1 and "FAIL" in r.stdout, r.stdout[-300:])
    r = run_check("--connect", **{**good, "DATABASE_URL": os.environ["DATABASE_URL"],
                                  "REDIS_URL": get_settings().REDIS_URL})
    check("--connect finds Postgres, Redis and the migration", "ok    database is on the newest migration" in r.stdout
          and "ok    Redis answers" in r.stdout, r.stdout[-900:] + r.stderr[-400:])


async def main() -> int:
    await redis_client.init_redis()
    w = base.World()
    await w.setup()
    try:
        for t in (test_every_route, test_login_and_tokens, test_webhook, test_crashes, test_files, test_logs,
                  test_production_check):
            try:
                await t(w)
            except Exception as exc:  # noqa: BLE001
                import traceback

                traceback.print_exc()
                check(f"{t.__name__} ran to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        ai_mod.set_llm(None)
        await w.teardown()
        await redis_client.close_redis()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
