"""
Tests for the Sales Assistant pipeline, against the isolated test database.

The problems these guard against, end to end:

  - Meta sends the same message twice and the customer gets two welcomes.
  - One business's Meta app signs a message and it lands in another
    business's inbox.
  - The worker crashes after Meta accepted a reply, and the reply is sent
    again.
  - A customer says STOP to one shop and is silenced everywhere.
  - The simulator reaches Meta.
  - A new industry needs new code instead of new settings.
  - The reminder webhook stops working because sales arrived.

Every send goes to RecordingSender. MetaCloudSender is replaced with a trap
that fails the run if anything reaches it.

    docker compose -f docker-compose.test.yml up -d
    python test_sales_pipeline.py
"""

import asyncio
import hashlib
import hmac
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import testenv  # noqa: F401  Must precede every app import.

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, func, select, update  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.database import async_session_factory  # noqa: E402
from app.middleware.auth import get_current_user  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.channel_setting import ChannelSetting  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.sales import SalesContact, SalesConversation, SalesMessage, SalesSettings  # noqa: E402
from app.services.channel_settings import apply_update  # noqa: E402
from app.services.sales import outbound, queue  # noqa: E402
from app.services.sales import sender as sender_mod  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402
from app.services.sales.inbound import ingest_change  # noqa: E402
from app.services.sales.sender import RecordingSender, SendOutcome  # noqa: E402
from app.services.sales.ai import set_llm  # noqa: E402


class HandOffLLM:
    """
    A stand-in for DeepSeek in this suite (the AI itself is tested in
    test_sales_phase2.py). It always hands the question to the owner, so the
    phase 1 pipeline can be checked without any real AI call.
    """

    def __init__(self):
        self.calls = 0

    async def chat_completion(self, messages, tools=None, tool_choice="auto", temperature=0.7, max_tokens=1024):
        self.calls += 1
        if tools and not any(m.get("role") == "tool" for m in messages[-2:]):
            return {"content": None, "usage": {}, "tool_calls": [{
                "id": f"call{self.calls}", "function_name": "request_human_support",
                "arguments": json.dumps({"question": "customer question",
                                         "reason": "Customer is waiting for an answer the tools do not have."})}]}
        return {"content": "Let me check that with the team and get back to you.", "usage": {}, "tool_calls": []}

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


# ---------------------------------------------------------------- stand-ins


class FakeRedis:
    """The four Redis calls the sales queue uses, in memory."""

    def __init__(self):
        self.lists: dict[str, list] = {}
        self.kv: dict[str, str] = {}

    async def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)

    async def blpop(self, key, timeout=0):
        items = self.lists.get(key) or []
        return (key, items.pop(0)) if items else None

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    async def get(self, key):
        return self.kv.get(key)

    async def eval(self, script, numkeys, key, token):
        if self.kv.get(key) == token:
            del self.kv[key]
            return 1
        return 0


META_CALLS = []


async def _trap(self, **kwargs):  # noqa: ANN001
    META_CALLS.append(kwargs)
    raise AssertionError("MetaCloudSender was called in a test")


sender_mod.MetaCloudSender.send = _trap  # nothing in this run can reach Meta


# ---------------------------------------------------------------- fixtures


class World:
    """Three businesses on one platform, and a clinic sending reminders."""

    async def setup(self):
        s = uuid.uuid4().hex[:8]
        self.s = s
        self.redis = FakeRedis()
        async with async_session_factory() as db:
            self.acc_a = Account(name=f"Shop A {s}", slug=f"shop-a-{s}", platform="standalone")
            self.acc_b = Account(name=f"Shop B {s}", slug=f"shop-b-{s}", platform="standalone")
            db.add_all([self.acc_a, self.acc_b])
            await db.flush()
            self.shop_a = Agent(account_id=self.acc_a.id, type="sales", name="Shop A sales",
                                slug=f"sa-{s}", is_active=True)
            self.shop_b = Agent(account_id=self.acc_b.id, type="sales", name="Shop B sales",
                                slug=f"sb-{s}", is_active=True)
            self.clinic = Agent(account_id=self.acc_a.id, type="nudge", name="Clinic reminders",
                                slug=f"cl-{s}", is_active=True)
            db.add_all([self.shop_a, self.shop_b, self.clinic])
            await db.flush()
            self.pid_a, self.waba_a = f"pid-a-{s}", f"waba-a-{s}"
            self.pid_b, self.waba_b = f"pid-b-{s}", f"waba-b-{s}"
            for agent, pid, waba, secret in (
                (self.shop_a, self.pid_a, self.waba_a, f"secret-a-{s}"),
                (self.shop_b, self.pid_b, self.waba_b, f"secret-b-{s}"),
            ):
                row = ChannelSetting(agent_id=agent.id, channel="whatsapp", config={}, is_enabled=True)
                apply_update(row, is_enabled=True, values={
                    "phone_number_id": pid, "business_account_id": waba,
                    "access_token": "EAA-test-only", "app_secret": secret,
                })
                db.add(row)
            db.add(SalesSettings(agent_id=self.shop_a.id, config={
                "business": {"name": "Shop A"}, **load_preset("retail_showroom").model_dump(
                    mode="json", include={"lead_fields", "pipeline_stages", "qualification_rules",
                                          "offering_kinds", "offering_attributes"})}))
            db.add(SalesSettings(agent_id=self.shop_b.id, config={"business": {"name": "Shop B"}}))
            self.amma = Person(agent_id=self.clinic.id, name="Amma", whatsapp="+919840011111",
                               language="tamil", timezone="Asia/Kolkata",
                               consent_confirmed_at=datetime.now(timezone.utc),
                               consent_confirmed_by="test-suite")
            db.add(self.amma)
            await db.commit()
        self.secret_a, self.secret_b = f"secret-a-{s}", f"secret-b-{s}"

    async def teardown(self):
        async with async_session_factory() as db:
            for acc in (self.acc_a, self.acc_b):
                await db.execute(delete(Account).where(Account.id == acc.id))
            await db.commit()

    def owner(self, account):
        return SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=account.id,
                               email="owner@example.test")


def meta_body(pid, waba, *, messages=(), statuses=(), extra_changes=()):
    value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": pid}}
    if messages:
        value["messages"] = list(messages)
        value["contacts"] = [{"wa_id": m["from"], "profile": {"name": "Priya"}} for m in messages]
    if statuses:
        value["statuses"] = list(statuses)
    return {"object": "whatsapp_business_account",
            "entry": [{"id": waba, "changes": [{"field": "messages", "value": value}, *extra_changes]}]}


def text(frm, body, mid=None, at=None):
    return {"from": frm, "id": mid or f"wamid.in.{uuid.uuid4().hex}", "type": "text",
            "timestamp": str(int((at or datetime.now(timezone.utc)).timestamp())), "text": {"body": body}}


def signed(payload, secret):
    raw = json.dumps(payload).encode()
    return raw, {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(),
                 "Content-Type": "application/json"}


async def count(model, *where):
    async with async_session_factory() as db:
        return (await db.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def messages_of(agent_id, direction=None):
    async with async_session_factory() as db:
        q = select(SalesMessage).where(SalesMessage.agent_id == agent_id)
        if direction:
            q = q.where(SalesMessage.direction == direction)
        return (await db.execute(q.order_by(SalesMessage.created_at))).scalars().all()


def webhook_app(redis):
    from app.redis_client import get_redis_sync  # noqa: F401
    import app.routes.whatsapp as wh

    wh.get_redis_sync = lambda: redis
    app = FastAPI()
    app.include_router(wh.router)
    return app


# ---------------------------------------------------------------- tests


async def test_webhook(w: World):
    print("\n1. The webhook stores a sales message once, for the right business only")
    app = webhook_app(w.redis)
    customer = "919840022222"
    first = text(customer, "Hi", mid=f"wamid.dup.{w.s}")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        raw, headers = signed(meta_body(w.pid_a, w.waba_a, messages=[first]), w.secret_a)
        r1 = await http.post("/api/v1/webhooks/whatsapp", content=raw, headers=headers)
        r2 = await http.post("/api/v1/webhooks/whatsapp", content=raw, headers=headers)
        check("Meta gets 200 at once", r1.status_code == 200 and r2.status_code == 200)
        inbound = await messages_of(w.shop_a.id, "in")
        check("sent twice by Meta, stored once", len(inbound) == 1, len(inbound))
        check("stored as pending for the worker", inbound and inbound[0].status == "pending")
        check("the doorbell rang", len(w.redis.lists.get(queue.QUEUE_KEY, [])) >= 1)
        async with async_session_factory() as db:
            conv = (await db.execute(select(SalesConversation).where(
                SalesConversation.agent_id == w.shop_a.id))).scalar_one()
        check("unread counted once, not twice", conv.unread_count == 1, conv.unread_count)
        check("the 24-hour window starts from the customer's message", conv.last_inbound_at is not None)

        # Shop B's app signs a message for Shop A's number.
        raw, headers = signed(meta_body(w.pid_a, w.waba_a, messages=[text("919840033333", "hello")]),
                              w.secret_b)
        r = await http.post("/api/v1/webhooks/whatsapp", content=raw, headers=headers)
        check("another business's app cannot put a message in Shop A's inbox",
              r.status_code == 200 and await count(SalesContact, SalesContact.wa_id == "919840033333") == 0)

        # One delivery, two changes: Shop A's own and Shop B's, signed by A only.
        payload = meta_body(w.pid_a, w.waba_a, messages=[text("919840044444", "hi from batch")])
        payload["entry"].append({"id": w.waba_b, "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"phone_number_id": w.pid_b},
            "messages": [text("919840055555", "smuggled")]}}]})
        raw, headers = signed(payload, w.secret_a)
        await http.post("/api/v1/webhooks/whatsapp", content=raw, headers=headers)
        check("in a mixed batch, Shop A's change is stored",
              await count(SalesContact, SalesContact.wa_id == "919840044444",
                          SalesContact.agent_id == w.shop_a.id) == 1)
        check("and the change for Shop B's number, signed by A, is refused",
              await count(SalesContact, SalesContact.wa_id == "919840055555") == 0)

        raw, _ = signed(meta_body(w.pid_a, w.waba_a, messages=[text(customer, "x")]), w.secret_a)
        r = await http.post("/api/v1/webhooks/whatsapp", content=raw,
                            headers={"X-Hub-Signature-256": "sha256=" + "0" * 64})
        check("a bad signature is refused outright", r.status_code == 403)

        raw, headers = signed(meta_body(w.pid_a, "waba-somebody-else", messages=[text("919840066666", "x")]),
                              w.secret_a)
        await http.post("/api/v1/webhooks/whatsapp", content=raw, headers=headers)
        check("right app, wrong WhatsApp Business Account: refused",
              await count(SalesContact, SalesContact.wa_id == "919840066666") == 0)


async def test_worker(w: World):
    print("\n2. The worker welcomes once, even when a message is handled twice")
    from app.sales_worker import SalesWorker

    rec = RecordingSender()
    worker = SalesWorker(redis=w.redis, session_factory=async_session_factory, sender=rec)
    while (cid := await queue.pop(w.redis, timeout=0)):
        await worker.handle(cid)

    out = [m for m in await messages_of(w.shop_a.id, "out")]
    # A bare greeting gets the saved welcome; "hi from batch" is more than a
    # greeting, so (since phase 2) the AI answers it and greets in one reply.
    welcomes = [m for m in out if (m.dedupe_key or "").startswith(("welcome:", "ai:"))]
    check("each new customer got exactly one first reply (welcome, or an AI answer that greets)",
          len(welcomes) == 2 and len({m.conversation_id for m in welcomes}) == 2,
          [m.dedupe_key for m in out])
    check("the welcome was sent, with Meta's id recorded",
          all(m.status == "sent" and m.wa_message_id for m in welcomes))
    check("the welcome names the business and the customer",
          welcomes and "Shop A" in welcomes[0].body and "Priya" in welcomes[0].body, welcomes[0].body if welcomes else "")
    check("the send carried our row id for Meta to echo",
          rec.sent and rec.sent[0]["payload"]["biz_opaque_callback_data"] in {str(m.id) for m in welcomes})
    check("every customer message is marked processed",
          all(m.status == "processed" for m in await messages_of(w.shop_a.id, "in")))

    # Pretend a crash left the message to be handled again.
    async with async_session_factory() as db:
        await db.execute(update(SalesMessage).where(
            SalesMessage.agent_id == w.shop_a.id, SalesMessage.direction == "in").values(
            status="pending", processing_started_at=None))
        await db.commit()
        conv_ids = (await db.execute(select(SalesConversation.id).where(
            SalesConversation.agent_id == w.shop_a.id))).scalars().all()
    for cid in conv_ids:
        await worker.handle(str(cid))
    out_after = await messages_of(w.shop_a.id, "out")
    check("handled again after a crash: still one welcome each", len(out_after) == len(out),
          f"{len(out)} → {len(out_after)}")

    held = await queue.acquire(w.redis, conv_ids[0])
    ran = await worker.handle(str(conv_ids[0]))
    check("a chat another worker holds is left alone", ran is False)
    await queue.release(w.redis, conv_ids[0], held)

    # A question in a known chat: the AI (a stand-in here) hands it to the owner.
    async with async_session_factory() as db:
        await ingest_change(db, agent_id=w.shop_a.id, phone_number_id=w.pid_a,
                            value=meta_body(w.pid_a, w.waba_a, messages=[
                                text("919840022222", "Do you have it in blue?")])["entry"][0]["changes"][0]["value"])
        await db.commit()
    await worker.handle(str(conv_ids[0]) if False else str((await _conv(w.shop_a.id, "919840022222")).id))
    conv = await _conv(w.shop_a.id, "919840022222")
    check("a question the tools cannot answer waits for the owner (flagged), with a reason",
          conv.needs_attention and "waiting" in (conv.attention_reason or ""), conv.attention_reason)
    after_q = await messages_of(w.shop_a.id, "out")
    check("no second welcome for a question in the same chat: one AI reply instead",
          len(after_q) == len(out) + 1 and after_q[-1].sender == "ai", [m.sender for m in after_q])


async def _conv(agent_id, wa_id):
    async with async_session_factory() as db:
        return (await db.execute(
            select(SalesConversation).join(SalesContact, SalesContact.id == SalesConversation.contact_id)
            .where(SalesConversation.agent_id == agent_id, SalesContact.wa_id == wa_id))).scalar_one()


async def _queued(w: World, wa_id: str, body: str, *, inbound_ago=timedelta(minutes=1)):
    """A real (not simulated) chat with one queued reply."""
    now = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await ingest_change(db, agent_id=w.shop_a.id, phone_number_id=w.pid_a,
                            value=meta_body(w.pid_a, w.waba_a, messages=[
                                text(wa_id, "hi", at=now - inbound_ago)])["entry"][0]["changes"][0]["value"])
        await db.flush()
        conv = (await db.execute(
            select(SalesConversation).join(SalesContact, SalesContact.id == SalesConversation.contact_id)
            .where(SalesConversation.agent_id == w.shop_a.id, SalesContact.wa_id == wa_id))).scalar_one()
        await db.execute(update(SalesMessage).where(SalesMessage.conversation_id == conv.id,
                                                    SalesMessage.direction == "in").values(status="processed"))
        mid = await outbound.queue_text(db, agent_id=w.shop_a.id, conversation_id=conv.id, body=body,
                                        sender="rule", dedupe_key=f"t:{uuid.uuid4().hex}", now=now)
        await db.commit()
    return mid, conv.id


async def _row(mid):
    async with async_session_factory() as db:
        return await db.get(SalesMessage, mid)


async def test_outbound(w: World):
    print("\n3. A reply whose result we never heard is never sent again")
    mid, _ = await _queued(w, "919840077777", "one")
    rec = RecordingSender(script=[SendOutcome("uncertain", error_code="timeout", error="ReadTimeout")])
    status = await outbound.deliver_one(async_session_factory, mid, sender=rec)
    check("a timeout after sending: uncertain", status == "uncertain")
    again = await outbound.deliver_one(async_session_factory, mid, sender=RecordingSender())
    check("an uncertain reply is not picked up again", again == "not_queued" and len(rec.sent) == 1)

    async with async_session_factory() as db:
        from app.services.sales.inbound import apply_status
        await apply_status(db, agent_id=w.shop_a.id, now=datetime.now(timezone.utc), status={
            "id": "wamid.late", "status": "delivered", "timestamp": str(int(datetime.now().timestamp())),
            "biz_opaque_callback_data": str(mid)})
        await db.commit()
    row = await _row(mid)
    check("Meta's delivery report settles it, matched by our own id",
          row.status == "delivered" and row.wa_message_id == "wamid.late", row.status)
    async with async_session_factory() as db:
        await apply_status(db, agent_id=w.shop_a.id, now=datetime.now(timezone.utc),
                           status={"id": "wamid.late", "status": "sent"})
        await db.commit()
    check("a late 'sent' report never moves it backwards", (await _row(mid)).status == "delivered")
    async with async_session_factory() as db:
        hit = await apply_status(db, agent_id=w.shop_b.id, now=datetime.now(timezone.utc),
                                 status={"id": "wamid.late", "status": "read"})
        await db.commit()
    check("another business's report cannot touch Shop A's message",
          not hit and (await _row(mid)).status == "delivered")

    print("\n4. Only a clear 'try later' is retried, and not forever")
    mid, _ = await _queued(w, "919840088888", "two")
    busy = SendOutcome("failed", error_code="130429", error="rate", retryable=True)
    rec = RecordingSender(script=[busy, busy, busy])
    s1 = await outbound.deliver_one(async_session_factory, mid, sender=rec)
    row = await _row(mid)
    check("rate limited: back in the queue with a later retry time",
          s1 == "queued" and row.next_attempt_at is not None)
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    await outbound.deliver_one(async_session_factory, mid, sender=rec, now=later)
    s3 = await outbound.deliver_one(async_session_factory, mid, sender=rec, now=later + timedelta(hours=1))
    check("after three tries it stops, marked failed", s3 == "failed" and (await _row(mid)).attempts == 3)

    mid, _ = await _queued(w, "919840099999", "three")
    rec = RecordingSender(script=[SendOutcome("failed", error_code="131026",
                                              error="This number is not on WhatsApp.")])
    check("not on WhatsApp: failed for good at once",
          await outbound.deliver_one(async_session_factory, mid, sender=rec) == "failed")

    print("\n5. A crash between 'sending' and 'sent' becomes uncertain, not a resend")
    mid, _ = await _queued(w, "919840010101", "four")
    async with async_session_factory() as db:
        await db.execute(update(SalesMessage).where(SalesMessage.id == mid).values(
            status="sending", sending_started_at=datetime.now(timezone.utc) - timedelta(minutes=10)))
        await db.commit()
    n = await outbound.mark_stale_sending(async_session_factory)
    row = await _row(mid)
    check("the stuck send is marked uncertain, with a reason", n >= 1 and row.status == "uncertain"
          and "Not resent" in (row.error or ""), row.error)
    from app.services.sales.processor import sweep
    check("the sweeper does not pick it up to send", mid not in await _swept_messages(sweep))

    print("\n6. The 24-hour window and the business's own number are enforced at send time")
    mid, _ = await _queued(w, "919840012121", "five", inbound_ago=timedelta(hours=25))
    rec = RecordingSender()
    status = await outbound.deliver_one(async_session_factory, mid, sender=rec)
    row = await _row(mid)
    check("25 hours after the customer wrote: not sent, with a reason",
          status == "failed" and row.error_code == "window_closed" and not rec.sent, row.error)

    async with async_session_factory() as db:
        await db.execute(update(ChannelSetting).where(ChannelSetting.agent_id == w.shop_a.id)
                         .values(is_enabled=False))
        await db.commit()
    try:
        mid, _ = await _queued(w, "919840013131", "six")
        status = await outbound.deliver_one(async_session_factory, mid, sender=RecordingSender())
        row = await _row(mid)
        check("no WhatsApp of its own: never falls back to the platform's number",
              status == "failed" and row.error_code == "not_connected", row.error)
    finally:
        async with async_session_factory() as db:
            await db.execute(update(ChannelSetting).where(ChannelSetting.agent_id == w.shop_a.id)
                             .values(is_enabled=True))
            await db.commit()


async def _swept_messages(sweep):
    conv_ids = await sweep(async_session_factory)
    async with async_session_factory() as db:
        return set((await db.execute(select(SalesMessage.id).where(
            SalesMessage.conversation_id.in_(conv_ids or [uuid.uuid4()]),
            SalesMessage.status == "queued"))).scalars().all())


async def test_opt_out(w: World):
    print("\n7. STOP to one business silences only that business")
    from app.sales_worker import SalesWorker

    same_person = "919840011111"  # also Amma's number in the clinic's reminders
    worker = SalesWorker(redis=w.redis, session_factory=async_session_factory, sender=RecordingSender())
    for agent, pid, waba in ((w.shop_a, w.pid_a, w.waba_a), (w.shop_b, w.pid_b, w.waba_b)):
        async with async_session_factory() as db:
            await ingest_change(db, agent_id=agent.id, phone_number_id=pid, value=meta_body(
                pid, waba, messages=[text(same_person, "Hi")])["entry"][0]["changes"][0]["value"])
            await db.commit()
    conv_a = await _conv(w.shop_a.id, same_person)
    await worker.handle(str(conv_a.id))
    await worker.handle(str((await _conv(w.shop_b.id, same_person)).id))

    async with async_session_factory() as db:
        await ingest_change(db, agent_id=w.shop_a.id, phone_number_id=w.pid_a, value=meta_body(
            w.pid_a, w.waba_a, messages=[text(same_person, "STOP")])["entry"][0]["changes"][0]["value"])
        await db.commit()
    await worker.handle(str(conv_a.id))

    async with async_session_factory() as db:
        a = (await db.execute(select(SalesContact).where(SalesContact.agent_id == w.shop_a.id,
                                                         SalesContact.wa_id == same_person))).scalar_one()
        b = (await db.execute(select(SalesContact).where(SalesContact.agent_id == w.shop_b.id,
                                                         SalesContact.wa_id == same_person))).scalar_one()
        amma = await db.get(Person, w.amma.id)
    check("Shop A records the opt-out", a.opted_out_at is not None)
    check("Shop B is not affected", b.opted_out_at is None)
    check("the clinic's reminders for Amma are not affected", amma.opted_out_at is None)
    stops = [m for m in await messages_of(w.shop_a.id, "out") if (m.dedupe_key or "").startswith("stop:")]
    check("one confirmation was sent", len(stops) == 1 and stops[0].status == "sent")

    async with async_session_factory() as db:
        await ingest_change(db, agent_id=w.shop_a.id, phone_number_id=w.pid_a, value=meta_body(
            w.pid_a, w.waba_a, messages=[text(same_person, "stop")])["entry"][0]["changes"][0]["value"])
        await db.commit()
    await worker.handle(str(conv_a.id))
    stops = [m for m in await messages_of(w.shop_a.id, "out") if (m.dedupe_key or "").startswith("stop:")]
    check("STOP again: no second confirmation", len(stops) == 1)


async def test_api_and_simulator(w: World):
    print("\n8. Settings, presets and the simulator over HTTP")
    from app.routes.agent_config import router as config_router
    from app.routes.sales import router as sales_router

    app = FastAPI()
    app.include_router(sales_router)
    app.include_router(config_router)
    owner_a = w.owner(w.acc_a)
    app.dependency_overrides[get_current_user] = lambda: owner_a
    base = f"/api/v1/agents/{w.shop_a.id}/sales"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        r = await http.get("/api/v1/sales/presets")
        check("presets are listed", r.status_code == 200 and len(r.json()) >= 5)
        r = await http.put(f"{base}/settings", json={"config": {"pipeline_stages": [
            {"key": "new", "label": "New"}, {"key": "won", "label": "Won", "kind": "won", "ai_may_set": True}]}})
        check("a config that lets the AI mark a sale is refused with a sentence",
              r.status_code == 422 and "assistant" in r.json()["detail"], r.text[:150])
        r = await http.post(f"{base}/settings/apply-preset", json={"preset": "real_estate"})
        body = r.json()
        check("a preset replaces the fields and stages, keeps the business name",
              r.status_code == 200 and body["config"]["business"]["name"] == "Shop A"
              and any(f["key"] == "budget" for f in body["config"]["lead_fields"]), r.text[:150])
        r = await http.get(f"/api/v1/agents/{w.shop_b.id}/sales/settings")
        check("another account's agent: 404", r.status_code == 404)
        r = await http.get(f"/api/v1/agents/{w.clinic.id}/sales/settings")
        check("a reminder agent is not a sales assistant: 409", r.status_code == 409)

        real_chats = (SalesMessage.agent_id == w.shop_a.id,
                      SalesMessage.conversation_id.in_(
                          select(SalesConversation.id).where(SalesConversation.is_simulated.is_(False))))
        before_real = await count(SalesMessage, *real_chats)
        r = await http.post(f"{base}/simulate", json={"text": "Hi", "customer": "42"})
        sim = r.json()
        check("the simulator answers with the welcome", r.status_code == 200 and len(sim["replies"]) == 1
              and "Shop A" in sim["replies"][0]["body"], r.text[:200])
        check("it says nothing was sent", "Nothing was sent" in sim["note"])
        async with async_session_factory() as db:
            c = (await db.execute(select(SalesContact).where(SalesContact.agent_id == w.shop_a.id,
                                                             SalesContact.wa_id == "sim-42"))).scalar_one()
        check("the pretend customer is marked simulated", c.is_simulated)
        check("the reply went through the real outbound records", sim["replies"][0]["status"] == "sent")
        r = await http.post(f"{base}/simulate", json={"text": "Is there parking?", "customer": "42"})
        check("a follow-up question: answered by the AI and handed to the owner, no second welcome",
              r.json()["needs_attention"] and [x["sender"] for x in r.json()["replies"]] == ["ai"])
        check("Meta was never called", META_CALLS == [])

        r = await http.get(f"{base}/conversations")
        convs = r.json()
        check("conversations are listed, simulated ones marked",
              r.status_code == 200 and any(c["is_simulated"] for c in convs)
              and any(not c["is_simulated"] for c in convs))
        sim_conv = next(c for c in convs if c["customer_number"] == "sim-42")
        r = await http.get(f"{base}/conversations/{sim_conv['id']}/messages")
        check("one chat's messages in order", [m["direction"] for m in r.json()][:2] == ["in", "out"])
        r = await http.get(f"/api/v1/agents/{w.shop_a.id}/sales/conversations/{uuid.uuid4()}/messages")
        check("an unknown chat: 404", r.status_code == 404)
        check("simulating did not touch real chats",
              await count(SalesMessage, *real_chats) == before_real)

        os.environ["ENVIRONMENT"] = "production"
        get_settings.cache_clear()
        try:
            r = await http.post(f"{base}/simulate", json={"text": "Hi"})
            check("the simulator is off in production", r.status_code == 403)
        finally:
            os.environ["ENVIRONMENT"] = "test"
            get_settings.cache_clear()

        print("\n9. One WhatsApp number, one sales assistant")
        r = await http.put(f"/api/v1/agents/{w.clinic.id}/channel-settings/whatsapp", json={
            "is_enabled": True, "values": {"phone_number_id": w.pid_a, "access_token": "EAA-test-only"}})
        check("reminders cannot share the sales assistant's number, with a sentence naming it",
              r.status_code == 409 and "Shop A sales" in r.json()["detail"], r.text[:150])
        app.dependency_overrides[get_current_user] = lambda: w.owner(w.acc_b)
        r = await http.put(f"/api/v1/agents/{w.shop_b.id}/channel-settings/whatsapp", json={
            "is_enabled": True, "values": {"phone_number_id": w.pid_a, "access_token": "EAA-test-only"}})
        check("another account cannot take the number, and is not told whose it is",
              r.status_code == 409 and "Shop A" not in r.json()["detail"], r.text[:150])
        async with async_session_factory() as db:
            row = (await db.execute(select(ChannelSetting).where(
                ChannelSetting.agent_id == w.shop_b.id, ChannelSetting.channel == "whatsapp"))).scalar_one()
        check("the refused save changed nothing", row.phone_number_id == w.pid_b)


async def test_three_industries(w: World):
    print("\n10. Three industries, one engine: only the settings differ")
    from app.routes.sales import router as sales_router

    app = FastAPI()
    app.include_router(sales_router)
    made = []
    async with async_session_factory() as db:
        for preset, name in (("retail_showroom", "Silk House"), ("real_estate", "Bay Homes"),
                             ("software_services", "Code Studio")):
            agent = Agent(account_id=w.acc_a.id, type="sales", name=name, slug=f"{preset[:6]}-{w.s}",
                          is_active=True)
            db.add(agent)
            await db.flush()
            made.append((preset, name, agent.id))
        await db.commit()
    app.dependency_overrides[get_current_user] = lambda: w.owner(w.acc_a)

    results = {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        for preset, name, agent_id in made:
            base = f"/api/v1/agents/{agent_id}/sales"
            await http.put(f"{base}/settings", json={"config": {"business": {"name": name}}})
            r = await http.post(f"{base}/settings/apply-preset", json={"preset": preset})
            stages = [s["key"] for s in r.json()["config"]["pipeline_stages"]]
            fields = [f["key"] for f in r.json()["config"]["lead_fields"]]
            hi = (await http.post(f"{base}/simulate", json={"text": "Hi"})).json()
            q = (await http.post(f"{base}/simulate", json={"text": "What does it cost?"})).json()
            results[preset] = (stages, fields, hi, q)

    for preset, name, _ in made:
        stages, fields, hi, q = results[preset]
        check(f"{preset}: welcomed by its own name", hi["replies"] and name in hi["replies"][0]["body"])
        check(f"{preset}: a question the tools cannot answer goes to the owner",
              q["needs_attention"] and [x["sender"] for x in q["replies"]] == ["ai"])
    field_sets = [set(results[p][1]) for p, _, _ in made]
    check("each industry has its own lead fields", len({frozenset(s) for s in field_sets}) == 3,
          [sorted(s) for s in field_sets])
    check("and every one has a confirmed-sale stage the AI cannot set",
          all(any(s["kind"] == "won" and not s["ai_may_set"] for s in load_preset(p).model_dump()["pipeline_stages"])
              for p, _, _ in made))


async def test_reminder_path(w: World):
    print("\n11. Reminders still use their own path")
    app = webhook_app(w.redis)
    os.environ["WHATSAPP_APP_SECRET"] = "platform-secret"
    get_settings.cache_clear()
    try:
        before = await count(SalesMessage)
        payload = meta_body("platform-pid-123", "platform-waba",
                            messages=[text("919840011111", "Done")])
        raw, headers = signed(payload, "platform-secret")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
            r = await http.post("/api/v1/webhooks/whatsapp", content=raw, headers=headers)
        check("a platform-signed message for an unsaved number is accepted", r.status_code == 200)
        check("and is not taken by the Sales Assistant", await count(SalesMessage) == before)
    finally:
        os.environ.pop("WHATSAPP_APP_SECRET", None)
        get_settings.cache_clear()


# ---------------------------------------------------------------- reliability


async def real_redis():
    import redis.asyncio as aioredis

    client = aioredis.from_url(get_settings().REDIS_URL)
    await client.ping()
    return client


async def test_real_redis():
    print("\n12. The queue and the per-chat lock on a real (isolated) Redis")
    try:
        r = await real_redis()
    except Exception as exc:  # noqa: BLE001
        check("the isolated test Redis is running (docker-compose.test.yml)", False, str(exc))
        return None
    check("the test Redis is not the dev Redis", ":6380" in get_settings().REDIS_URL, get_settings().REDIS_URL)
    cid = f"test-{uuid.uuid4().hex}"
    t1 = await queue.acquire(r, cid)
    t2 = await queue.acquire(r, cid)
    check("only one worker can hold a chat's lock", t1 and t2 is None)
    await queue.release(r, cid, "not-the-owner")
    check("a worker cannot release a lock it does not own", await queue.acquire(r, cid) is None)
    await queue.release(r, cid, t1)
    t3 = await queue.acquire(r, cid)
    check("the owner's release frees it", t3 is not None)
    await queue.release(r, cid, t3)
    ttl_key = f"{queue.LOCK_PREFIX}{cid}"
    t4 = await queue.acquire(r, cid)
    check("a lock expires on its own if its worker dies", 0 < await r.ttl(ttl_key) <= queue.LOCK_TTL_SECONDS)
    await queue.release(r, cid, t4)
    await r.delete(queue.QUEUE_KEY)
    await queue.push(r, cid)
    check("the doorbell round-trips", await queue.pop(r, timeout=1) == cid)
    return r


async def test_concurrency(w: World, r):
    print("\n13. Two workers, one chat: still one welcome; two sends of one reply: one send")
    from app.sales_worker import SalesWorker

    if r is None:
        check("concurrency needs the real Redis", False)
        return
    wa = "919840020202"
    now = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await ingest_change(db, agent_id=w.shop_a.id, phone_number_id=w.pid_a, value=meta_body(
            w.pid_a, w.waba_a, messages=[text(wa, "Hi", at=now - timedelta(seconds=3)),
                                         text(wa, "hello?", at=now - timedelta(seconds=2)),
                                         text(wa, "anyone", at=now - timedelta(seconds=1))])["entry"][0]["changes"][0]["value"])
        await db.commit()
    conv = await _conv(w.shop_a.id, wa)
    recs = [RecordingSender() for _ in range(4)]
    workers = [SalesWorker(redis=r, session_factory=async_session_factory, sender=rec) for rec in recs]
    await asyncio.gather(*[wk.handle(str(conv.id)) for wk in workers])
    # Whoever lost the race re-rang the doorbell for anything left; drain it.
    while (cid := await queue.pop(r, timeout=1)):
        await workers[0].handle(cid)
    async with async_session_factory() as db:
        out = (await db.execute(select(SalesMessage).where(
            SalesMessage.conversation_id == conv.id, SalesMessage.direction == "out"))).scalars().all()
        inb = (await db.execute(select(SalesMessage).where(
            SalesMessage.conversation_id == conv.id, SalesMessage.direction == "in"))).scalars().all()
    welcomes = [m for m in out if (m.dedupe_key or "").startswith("welcome:")]
    answers = [m for m in out if m.sender == "ai"]
    check("four workers at once: exactly one welcome, and one answer to both follow-ups",
          len(welcomes) == 1 and len(answers) == 1 and len(out) == 2, [m.dedupe_key for m in out])
    check("and each was sent exactly once", sum(len(x.sent) for x in recs) == 2, [len(x.sent) for x in recs])
    check("all three messages handled, none twice", all(m.status == "processed" for m in inb) and len(inb) == 3)
    check("the later two (a question in a known chat) were flagged for the owner",
          (await _conv(w.shop_a.id, wa)).needs_attention)

    mid, _ = await _queued(w, "919840030303", "race")
    rec_a, rec_b = RecordingSender(), RecordingSender()
    results = await asyncio.gather(outbound.deliver_one(async_session_factory, mid, sender=rec_a),
                                   outbound.deliver_one(async_session_factory, mid, sender=rec_b))
    check("two senders race for one reply: only one sends it",
          sorted(results) == ["not_queued", "sent"] and len(rec_a.sent) + len(rec_b.sent) == 1, results)

    async with async_session_factory() as db:
        conv2 = await _conv(w.shop_a.id, "919840030303")
        again = await outbound.queue_text(db, agent_id=w.shop_a.id, conversation_id=conv2.id, body="x",
                                          sender="rule", dedupe_key="same-reason", now=now)
        twice = await outbound.queue_text(db, agent_id=w.shop_a.id, conversation_id=conv2.id, body="x",
                                          sender="rule", dedupe_key="same-reason", now=now)
        await db.commit()
    check("the same reply reason cannot be queued twice", again is not None and twice is None)


async def test_concurrent_number_claims(w: World):
    print("\n14. Two owners save the same number at the same moment: one wins")
    from app.routes.agent_config import router as config_router

    app = FastAPI()
    app.include_router(config_router)
    app.dependency_overrides[get_current_user] = lambda: w.owner(w.acc_a)
    async with async_session_factory() as db:
        x = Agent(account_id=w.acc_a.id, type="sales", name="Race X", slug=f"rx-{w.s}", is_active=True)
        y = Agent(account_id=w.acc_a.id, type="sales", name="Race Y", slug=f"ry-{w.s}", is_active=True)
        db.add_all([x, y])
        await db.commit()
    pid = f"pid-race-{w.s}"
    body = {"is_enabled": True, "values": {"phone_number_id": pid, "access_token": "EAA-test-only"}}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        ra, rb = await asyncio.gather(
            http.put(f"/api/v1/agents/{x.id}/channel-settings/whatsapp", json=body),
            http.put(f"/api/v1/agents/{y.id}/channel-settings/whatsapp", json=body))
    codes = sorted([ra.status_code, rb.status_code])
    check("exactly one save succeeds, the other is refused", codes == [200, 409], codes)
    check("and only one agent holds the number",
          await count(ChannelSetting, ChannelSetting.phone_number_id == pid) == 1)


async def test_restart_recovery(w: World):
    print("\n15. A worker that died mid-way: its work is picked up, nothing doubled")
    from app.sales_worker import SalesWorker
    from app.services.sales.processor import sweep

    wa = "919840040404"
    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    async with async_session_factory() as db:
        await ingest_change(db, agent_id=w.shop_a.id, phone_number_id=w.pid_a, value=meta_body(
            w.pid_a, w.waba_a, messages=[text(wa, "Hi")])["entry"][0]["changes"][0]["value"])
        await db.flush()
        conv = await db.scalar(select(SalesConversation).join(SalesContact).where(
            SalesConversation.agent_id == w.shop_a.id, SalesContact.wa_id == wa))
        # The worker claimed it ten minutes ago and then died.
        await db.execute(update(SalesMessage).where(SalesMessage.conversation_id == conv.id)
                         .values(status="processing", processing_started_at=old, created_at=old))
        await db.commit()
    found = await sweep(async_session_factory)
    async with async_session_factory() as db:
        status = await db.scalar(select(SalesMessage.status).where(
            SalesMessage.conversation_id == conv.id, SalesMessage.direction == "in"))
    check("the sweeper returns a stuck message to the to-do list", conv.id in found and status == "pending")
    redis = FakeRedis()
    worker = SalesWorker(redis=redis, session_factory=async_session_factory, sender=RecordingSender())
    await worker.handle(str(conv.id))
    out = await messages_of(w.shop_a.id, "out")
    mine = [m for m in out if m.conversation_id == conv.id]
    check("after the restart it is answered once", len(mine) == 1 and mine[0].status == "sent")

    # Died after writing the reply down, before sending it.
    mid, conv_id = await _queued(w, "919840050505", "left behind")
    found = await sweep(async_session_factory)
    check("a reply left queued by a dead worker is found", conv_id in found)
    rec = RecordingSender()
    await SalesWorker(redis=FakeRedis(), session_factory=async_session_factory, sender=rec).handle(str(conv_id))
    check("and sent once", (await _row(mid)).status == "sent" and len(rec.sent) == 1)

    # Died between "sending" and "sent": becomes uncertain, and a restarted worker leaves it alone.
    mid, conv_id = await _queued(w, "919840060606", "maybe sent")
    async with async_session_factory() as db:
        await db.execute(update(SalesMessage).where(SalesMessage.id == mid).values(
            status="sending", sending_started_at=old))
        await db.commit()
    stale_worker = SalesWorker(redis=FakeRedis(), session_factory=async_session_factory, sender=RecordingSender())
    await stale_worker.sweep_once()
    rec = RecordingSender()
    await SalesWorker(redis=FakeRedis(), session_factory=async_session_factory, sender=rec).handle(str(conv_id))
    check("a send that may have gone out is marked uncertain and never resent",
          (await _row(mid)).status == "uncertain" and rec.sent == [])


async def test_worker_registry(r):
    print("\n17. Each worker is reported by name; a crashed one shows as stale; a clean stop does not")
    import time as _time

    from app.sales_worker import SalesWorker
    from app.services.sales import workers

    if r is None:
        check("worker registry needs the real Redis", False)
        return
    await r.delete(workers.REGISTRY_KEY)
    now = _time.time()
    await workers.beat(r, "worker-a", "swept 0", now=now)
    await workers.beat(r, "worker-b", "swept 0", now=now - 600)   # last seen 10 minutes ago
    await r.delete(workers.beat_key("worker-b"))                  # its heartbeat has expired
    st = await workers.status(r, now=now)
    check("a live worker is listed by name", [x["id"] for x in st["alive"]] == ["worker-a"], st)
    check("a worker that stopped checking in is listed as stale",
          [x["id"] for x in st["stale"]] == ["worker-b"] and "without a clean shutdown" in st["detail"])
    check("overall status is alive while one worker is", st["status"] == "alive")
    await workers.forget(r, "worker-a")
    await workers.forget(r, "worker-b")
    st = await workers.status(r, now=now)
    check("no workers at all: reported as stopped, with a sentence",
          st["status"] == "stopped" and "not being answered" in st["detail"])

    worker = SalesWorker(redis=r, session_factory=async_session_factory, sender=RecordingSender(),
                         name="graceful-test")
    task = asyncio.create_task(worker.run())
    for _ in range(50):
        if await workers.is_alive(r, "graceful-test"):
            break
        await asyncio.sleep(0.1)
    check("a running worker checks in under its own name", await workers.is_alive(r, "graceful-test"))
    worker.stop()
    try:
        await asyncio.wait_for(task, timeout=10)
        stopped = True
    except asyncio.TimeoutError:
        stopped = False
    st = await workers.status(r)
    check("on SIGTERM it stops within seconds", stopped)
    import app.sales_worker as sw

    class _NoDatabase:
        def __call__(self):
            raise ConnectionError("postgres unreachable")

    saved = (sw.SWEEP_EVERY_SECONDS, sw.GIVE_UP_AFTER_SECONDS)
    sw.SWEEP_EVERY_SECONDS, sw.GIVE_UP_AFTER_SECONDS = 0.2, 0.5
    try:
        stuck = SalesWorker(redis=r, session_factory=_NoDatabase(), sender=RecordingSender(), name="stuck-test")
        try:
            await asyncio.wait_for(stuck.run(), timeout=15)
            gave_up = False
        except sw.WorkerStuck:
            gave_up = True
    finally:
        sw.SWEEP_EVERY_SECONDS, sw.GIVE_UP_AFTER_SECONDS = saved
    check("a worker that cannot reach Postgres gives up and exits, so Docker restarts it", gave_up)
    check("and it never checked in while broken", not await workers.is_alive(r, "stuck-test"))
    check("and removes itself, so a deploy is not reported as a crash",
          not await workers.is_alive(r, "graceful-test")
          and "graceful-test" not in [x["id"] for x in st["alive"] + st["stale"]])


async def test_custom_config(w: World):
    print("\n16. A business's own fields, stages and rules — no preset, no code")
    from app.routes.sales import router as sales_router

    app = FastAPI()
    app.include_router(sales_router)
    app.dependency_overrides[get_current_user] = lambda: w.owner(w.acc_b)
    custom = {
        "business": {"name": "Shop B"},
        "welcome_message": "Namaskaram{customer_name_comma}! This is {business_name}. Which event are you planning?",
        "offering_kinds": ["event package"],
        "lead_fields": [
            {"key": "event_date", "label": "Event date", "type": "date", "required_to_qualify": True},
            {"key": "guest_count", "label": "Guests", "type": "number", "required_to_qualify": True},
            {"key": "venue_type", "label": "Venue", "type": "choice", "options": ["indoor", "outdoor"]},
        ],
        "pipeline_stages": [
            {"key": "enquiry", "label": "Enquiry"},
            {"key": "quoted", "label": "Quote sent"},
            {"key": "booked", "label": "Advance paid", "kind": "won"},
            {"key": "dropped", "label": "Dropped", "kind": "lost"},
        ],
        "qualification_rules": [{"stage": "quoted", "all": [{"field": "event_date"}, {"field": "guest_count"}]}],
    }
    base = f"/api/v1/agents/{w.shop_b.id}/sales"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        r = await http.put(f"{base}/settings", json={"config": custom})
        # Shop B already has a lead in its old first stage, "new". Removing that
        # stage is refused until its leads are given a new stage.
        check("removing a stage that still has leads is refused, with the stage named",
              r.status_code == 409 and r.json()["detail"]["code"] == "stage_in_use"
              and r.json()["detail"]["stages"][0]["stage"] == "new", r.text[:200])
        r = await http.put(f"{base}/settings", json={"config": custom, "stage_moves": {"new": "booked"}})
        check("moving open leads into a won stage is refused (no sale nobody confirmed)",
              r.status_code == 422 and "same kind" in r.text, r.text[:200])
        r = await http.put(f"{base}/settings", json={"config": custom, "stage_moves": {"new": "enquiry"}})
        cfg = r.json().get("config", {})
        check("a hand-made configuration is accepted", r.status_code == 200, r.text[:150])
        check("its own lead fields are kept",
              [f["key"] for f in cfg.get("lead_fields", [])] == ["event_date", "guest_count", "venue_type"])
        check("its own stages are kept, in order",
              [s["key"] for s in cfg.get("pipeline_stages", [])] == ["enquiry", "quoted", "booked", "dropped"])
        check("its own rule is kept", cfg.get("qualification_rules", [{}])[0].get("stage") == "quoted")
        bad = {**custom, "qualification_rules": [{"stage": "quoted", "all": [{"field": "budget"}]}]}
        r = await http.put(f"{base}/settings", json={"config": bad})
        check("a rule on a field this business does not have is refused", r.status_code == 422, r.text[:120])
        r = await http.get(f"{base}/settings")
        check("the refused save changed nothing",
              [f["key"] for f in r.json()["config"]["lead_fields"]] == ["event_date", "guest_count", "venue_type"])
        sim = (await http.post(f"{base}/simulate", json={"text": "Vanakkam", "customer": "7"})).json()
        check("the same engine greets with this business's own words",
              sim["replies"] and sim["replies"][0]["body"].startswith("Namaskaram, Test customer! This is Shop B."),
              sim["replies"][0]["body"] if sim.get("replies") else sim)


async def main() -> int:
    url = os.environ.get("DATABASE_URL", "") or get_settings().DATABASE_URL
    if "_test" not in url:
        sys.exit("Refusing to run: the database name must end in _test.")
    set_llm(HandOffLLM())
    w = World()
    await w.setup()
    try:
        await test_webhook(w)
        await test_worker(w)
        await test_outbound(w)
        await test_opt_out(w)
        await test_api_and_simulator(w)
        await test_three_industries(w)
        await test_reminder_path(w)
        r = await test_real_redis()
        await test_concurrency(w, r)
        await test_concurrent_number_claims(w)
        await test_restart_recovery(w)
        await test_custom_config(w)
        await test_worker_registry(r)
        if r is not None:
            await r.aclose()
    finally:
        await w.teardown()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
