"""
Sales Assistant phase 4: leads, pipeline, inbox, takeover, manual replies,
escalations and lead analytics.

Run against the throwaway test database and test Redis (see CLAUDE.md):

    python test_sales_leads.py

No real AI, no real WhatsApp, no real email. The AI is ScriptLLM (each test
says what the "model" does); WhatsApp is RecordingSender; owner email is
RecordingNotifier; testenv.py blocks every non-local connection.

What it proves:
   1. A lead opens on the first message; more messages, redelivered webhooks
      and STOP never make a second one; campaign attribution is kept.
   2. AI capture: types checked, where each value came from, nothing
      stronger overwritten, qualification and rule-driven stage moves.
   3. The assistant can never confirm a booking or payment, or mark a sale.
   4. A person moves stages: won with an amount, lost, reopen rules; a
      returning customer gets a new, linked lead; a second lead by hand.
   5. Escalations: one per open question, one email each, resolve, repeat,
      no email for Test chat, optional pause of the AI.
   6. Takeover: waiting replies withdrawn, an AI reply in progress thrown
      away, messages still stored, STOP still answered, other chats
      unaffected; resume with the owner's replies in the AI's context.
   7. Manual replies: text, photo, saved message; the 24-hour window; own
      number; opted-out customers; double clicks.
   8. The inbox API: list, search, filters, detail, unread, notes.
   9. One business can never reach another's chats, leads or files.
  10. Phase 2 chats get their leads without losing anything, once.
  11. Lead and conversion analytics, every number, and campaign leads.
  12. Five example pipelines from configuration, an owner-only stage,
      and no industry words in the phase 4 code.
  13. No AI call when no reply could be sent (opt-out, takeover, paused).
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testenv  # noqa: F401  Must precede every app import.

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, func, select, update  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.database import async_session_factory  # noqa: E402
from app.middleware.auth import get_current_user  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.admin_user import AdminUser  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.channel_setting import ChannelSetting  # noqa: E402
from app.models.sales import (  # noqa: E402
    SalesCampaignTouch,
    SalesContact,
    SalesConversation,
    SalesEscalation,
    SalesLead,
    SalesLeadActivity,
    SalesMessage,
    SalesSettings,
)
from app.services.channel_settings import apply_update  # noqa: E402
from app.services.sales import ai as ai_mod  # noqa: E402
from app.services.sales import leads  # noqa: E402
from app.services.sales import memory  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402
from app.services.sales.inbound import ingest_change  # noqa: E402
from app.services.sales.notify import RecordingNotifier  # noqa: E402
from app.services.sales.outbound import deliver_conversation, queue_text  # noqa: E402
from app.services.sales.processor import process_conversation  # noqa: E402
from app.services.sales.sender import RecordingSender  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []
NOW = datetime.now(timezone.utc)
DAY = timedelta(days=1)
JPG = b"\xff\xd8\xff\xe0" + b"0" * 64


def check(name: str, ok: bool, detail="") -> None:
    RESULTS.append((name, bool(ok), str(detail)))
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + ("" if ok else f"  — {detail}"))


# ================================================================ a stand-in for the AI


def tool(name: str, **args) -> dict:
    return {"content": None, "usage": {"total_tokens": 1},
            "tool_calls": [{"id": f"c{uuid.uuid4().hex[:6]}", "function_name": name, "arguments": json.dumps(args)}]}


def say(text: str) -> dict:
    return {"content": text, "usage": {"total_tokens": 1}, "tool_calls": []}


def last_tool(messages) -> dict | None:
    for m in reversed(messages):
        if m.get("role") == "tool":
            return json.loads(m["content"])
        if m.get("role") == "user":
            return None
    return None


class ScriptLLM:
    def __init__(self, handler=None):
        self.handler = handler
        self.calls: list[list[dict]] = []

    async def chat_completion(self, messages, tools=None, tool_choice="auto", temperature=0.7, max_tokens=1024):
        self.calls.append([dict(m) for m in messages])
        if self.handler is None:
            raise AssertionError("The AI was called, but this test expected no AI call.")
        out = self.handler(messages, tools)
        if asyncio.iscoroutine(out):
            out = await out
        return out


def saver(details: dict, reply: str = "Noted, thank you!"):
    """A model that saves these details, then says `reply`."""

    def handler(messages, tools):
        if last_tool(messages) is None:
            return tool("save_customer_details", details=details)
        return say(reply)

    return handler


def asker(question: str, reason: str = "No saved answer."):
    def handler(messages, tools):
        if last_tool(messages) is None:
            return tool("request_human_support", question=question, reason=reason)
        return say("I've asked the team. They'll reply here soon.")

    return handler


def plain(text: str):
    return lambda messages, tools: say(text)


# ================================================================ the world

INDUSTRIES = (
    ("retail", "retail_showroom", "Kanchi Silks"),
    ("realty", "real_estate", "Chennai Homes"),
    ("edu", "education", "Bright Future Academy"),
    ("soft", "software_services", "Qode Studio"),
    ("salon", "appointment_services", "Glow Salon"),
    ("gym", "memberships", "Iron Gym"),
    ("custom", "generic", "Madurai Tiffin Caterers"),
)


class World:
    async def setup(self):
        s = uuid.uuid4().hex[:8]
        self.s = s
        self.agents: dict[str, Agent] = {}
        async with async_session_factory() as db:
            self.acc = Account(name=f"P4 owner {s}", slug=f"p4-{s}", platform="standalone")
            self.acc_other = Account(name=f"P4 other {s}", slug=f"p4o-{s}", platform="standalone")
            db.add_all([self.acc, self.acc_other])
            await db.flush()
            self.owner = AdminUser(email=f"owner-{s}@example.test", hashed_password="x", full_name="Lakshmi (owner)",
                                   account_id=self.acc.id, role="account_admin", is_active=True)
            self.staff = AdminUser(email=f"staff-{s}@example.test", hashed_password="x", full_name="Ravi (sales)",
                                   account_id=self.acc.id, role="account_admin", is_active=True)
            self.stranger = AdminUser(email=f"other-{s}@example.test", hashed_password="x", full_name="Other owner",
                                      account_id=self.acc_other.id, role="account_admin", is_active=True)
            db.add_all([self.owner, self.staff, self.stranger])
            for key, preset, name in INDUSTRIES:
                agent = Agent(account_id=self.acc.id, type="sales", name=name, slug=f"{key}-{s}", is_active=True)
                db.add(agent)
                self.agents[key] = agent
            self.other = Agent(account_id=self.acc_other.id, type="sales", name="Other Silks", slug=f"o-{s}",
                               is_active=True)
            db.add(self.other)
            await db.flush()
            for key, preset, name in INDUSTRIES + (("other", "retail_showroom", "Other Silks"),):
                agent = self.agents.get(key, self.other)
                cfg = load_preset(preset).model_dump(mode="json")
                cfg["business"] = {"name": name, "category": preset.replace("_", " ")}
                cfg["welcome_message"] = "Vanakkam{customer_name_comma}! Welcome to {business_name}."
                db.add(SalesSettings(agent_id=agent.id, config=cfg))
            row = ChannelSetting(agent_id=self.agents["retail"].id, channel="whatsapp", config={}, is_enabled=True)
            apply_update(row, is_enabled=True, values={"phone_number_id": f"pid-p4-{s}", "display_number":
                                                       "+91 98765 43210", "access_token": "EAA-test-only"})
            db.add(row)
            await db.commit()
        self.retail = self.agents["retail"]
        from app.main import app
        from redis.asyncio import Redis

        self.app = app
        self.redis = Redis.from_url(get_settings().REDIS_URL, decode_responses=True)
        await self.redis.ping()

    async def teardown(self):
        async with async_session_factory() as db:
            agent_ids = [a.id for a in self.agents.values()] + [self.other.id]
            await db.execute(delete(SalesCampaignTouch).where(SalesCampaignTouch.agent_id.in_(agent_ids)))
            for acc in (self.acc, self.acc_other):
                await db.execute(delete(Account).where(Account.id == acc.id))
            await db.execute(delete(AdminUser).where(AdminUser.id.in_([self.owner.id, self.staff.id,
                                                                       self.stranger.id])))
            await db.commit()
        await self.redis.aclose()
        ai_mod.set_llm(None)
        self.app.dependency_overrides.clear()

    def http(self, user=None, role="tenant_admin"):
        u = user or self.owner
        who = SimpleNamespace(id=u.id, role=role, account_id=u.account_id, email=u.email,
                              full_name=u.full_name)
        self.app.dependency_overrides[get_current_user] = lambda: who
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://t")

    def r(self, key="retail") -> str:
        agent = self.other if key == "other" else self.agents[key]
        return f"/api/v1/agents/{agent.id}/sales"


def value_for(wa_id: str, *, text=None, button=None, name="Priya", message_id=None) -> dict:
    msg: dict = {"from": wa_id, "id": message_id or f"wamid.L{uuid.uuid4().hex}",
                 "timestamp": str(int(datetime.now(timezone.utc).timestamp()))}
    if button:
        msg["type"] = "interactive"
        msg["interactive"] = {"type": "button_reply", "button_reply": {"id": button[0], "title": button[1]}}
    else:
        msg["type"] = "text"
        msg["text"] = {"body": text}
    return {"messaging_product": "whatsapp", "metadata": {"phone_number_id": "simulator"},
            "contacts": [{"wa_id": wa_id, "profile": {"name": name}}], "messages": [msg]}


class Chat:
    """One customer talking to one business, through the real pipeline."""

    def __init__(self, w: World, key: str, customer: str, name="Priya", simulated=True, notifier=None):
        self.w, self.name, self.simulated = w, name, simulated
        self.agent = w.other if key == "other" else w.agents[key]
        self.wa_id = f"sim-{customer}" if simulated else f"9198{customer.zfill(8)}"
        self.sender = RecordingSender()
        self.notifier = notifier
        self.conversation_id = None

    async def ingest(self, value: dict):
        async with async_session_factory() as db:
            res = await ingest_change(db, agent_id=self.agent.id, phone_number_id="simulator", value=value,
                                      simulated=self.simulated, now=datetime.now(timezone.utc))
            await db.commit()
        if res.conversation_ids:
            self.conversation_id = next(iter(res.conversation_ids))
        return res

    async def process(self, llm=None):
        return await process_conversation(async_session_factory, self.conversation_id, sender=self.sender,
                                          redis=self.w.redis, llm=llm or ScriptLLM(), notifier=self.notifier)

    async def send(self, text=None, *, button=None, llm=None, message_id=None):
        before = {m.id for m in await self.out()}
        await self.ingest(value_for(self.wa_id, text=text, button=button, name=self.name, message_id=message_id))
        report = await self.process(llm)
        new = [m for m in await self.out() if m.id not in before]
        return report, new

    async def out(self):
        if self.conversation_id is None:
            return []
        async with async_session_factory() as db:
            return (await db.execute(
                select(SalesMessage).where(SalesMessage.conversation_id == self.conversation_id,
                                           SalesMessage.direction == "out")
                .order_by(SalesMessage.created_at, SalesMessage.id))).scalars().all()

    async def conversation(self):
        async with async_session_factory() as db:
            return await db.get(SalesConversation, self.conversation_id)

    async def lead(self):
        async with async_session_factory() as db:
            c = await db.get(SalesConversation, self.conversation_id)
            return await db.get(SalesLead, c.lead_id) if c and c.lead_id else None

    async def leads(self):
        async with async_session_factory() as db:
            c = await db.get(SalesConversation, self.conversation_id)
            return (await db.execute(select(SalesLead).where(SalesLead.contact_id == c.contact_id)
                                     .order_by(SalesLead.created_at))).scalars().all()

    async def escalations(self):
        async with async_session_factory() as db:
            return (await db.execute(select(SalesEscalation).where(
                SalesEscalation.conversation_id == self.conversation_id)
                .order_by(SalesEscalation.first_raised_at))).scalars().all()

    async def activities(self, kind=None):
        lead = await self.lead()
        async with async_session_factory() as db:
            q = select(SalesLeadActivity).where(SalesLeadActivity.lead_id == lead.id)
            if kind:
                q = q.where(SalesLeadActivity.kind == kind)
            return (await db.execute(q.order_by(SalesLeadActivity.at))).scalars().all()


def values(lead) -> dict:
    return {k: v["value"] for k, v in (lead.fields or {}).items()}


def sources(lead) -> dict:
    return {k: v["source"] for k, v in (lead.fields or {}).items()}


# ================================================================ 1. opening leads


async def test_opening(w: World):
    print("\n1. One lead per opportunity")
    chat = Chat(w, "retail", "1001", name="Priya")
    await chat.send("Hi")
    lead = await chat.lead()
    check("the first message opens a lead, at the business's first stage",
          lead is not None and lead.stage == "new" and lead.stage_kind == "open", lead and lead.stage)
    check("it is a new customer's lead, found directly (no campaign)",
          lead.source == "direct" and not lead.is_returning and lead.created_by == "auto")
    await chat.send("Do you have silk sarees?", llm=ScriptLLM(plain("Yes, we do. Any colour in mind?")))
    await chat.send("maroon", llm=ScriptLLM(plain("Lovely choice.")))
    check("three more messages: still one lead", len(await chat.leads()) == 1, len(await chat.leads()))
    dup = f"wamid.DUP{uuid.uuid4().hex}"
    await chat.send("price?", llm=ScriptLLM(plain("Let me check.")), message_id=dup)
    await chat.ingest(value_for(chat.wa_id, text="price?", name="Priya", message_id=dup))
    await chat.process(ScriptLLM())
    check("a redelivered webhook: still one lead", len(await chat.leads()) == 1)
    check("the lead's last interaction follows the latest message",
          (await chat.lead()).last_interaction_at >= lead.last_interaction_at)

    stop = Chat(w, "retail", "1002", name="Stopper")
    await stop.send("STOP")
    check("a first message of STOP opens no lead", await stop.lead() is None)
    w.c_priya = chat

    # A campaign brings a customer: the lead remembers it.
    async with w.http() as http:
        resp = await http.post(f"{w.r()}/campaigns", json={
            "name": "Diwali", "code": "DIWL4", "objective": "promote_offer", "source": "instagram_ad",
            "starts_at": (NOW - DAY).isoformat(), "ends_at": (NOW + 10 * DAY).isoformat(),
            "prefilled_message": "Hi, I saw your Diwali offer"})
        w.diwali = resp.json()
    camp = Chat(w, "retail", "1003", name="Meena")
    await camp.send("Hi, I saw your Diwali offer (DIWL4)")
    lead = await camp.lead()
    check("a campaign arrival: the lead records the campaign that brought it",
          lead.source == "campaign" and str(lead.first_campaign_id) == w.diwali["id"]
          and str(lead.current_campaign_id) == w.diwali["id"], (lead.source, lead.first_campaign_id))
    w.c_meena = camp


# ================================================================ 2. AI capture


async def test_capture(w: World):
    print("\n2. What the customer says goes into the lead, checked, with where it came from")
    chat = w.c_priya
    llm = ScriptLLM(saver({"product_interest": "silk saree", "budget": "5000", "colour": "maroon",
                           "delivery_city": "Chennai", "visit_date": "Saturday", "made_up": "x"}))
    await chat.send("I want a silk saree in maroon, budget 5000", llm=llm)
    lead = await chat.lead()
    v, src = values(lead), sources(lead)
    check("valid details are saved in their types", v.get("product_interest") == "silk saree"
          and v.get("budget") == 5000 and v.get("colour") == "maroon", v)
    check("a value in her own words is marked 'customer'",
          src.get("budget") == "customer" and src.get("product_interest") == "customer", src)
    check("a value she never wrote ('Chennai') is marked 'ai', for the owner to glance at",
          src.get("delivery_city") == "ai", src)
    tool_results = [json.loads(m["content"]) for m in llm.calls[-1] if m.get("role") == "tool"]
    refused = tool_results[0].get("refused", {}) if tool_results else {}
    check("a date that is not a date, and a field the business does not have, are refused",
          "visit_date" in refused and "made_up" in refused and "visit_date" not in v, refused)
    check("every required detail is present: the lead is qualified, with the time",
          lead.qualified_at is not None)
    check("the business's rule moved it forward (product and budget -> Interested)", lead.stage == "interested",
          lead.stage)
    acts = [a.kind for a in await chat.activities()]
    check("each change is in the lead's history", acts.count("detail") >= 4 and "qualified" in acts
          and "stage" in acts, acts)

    await chat.send("ok 5500 is fine for me", llm=ScriptLLM(saver({"budget": 5500})))
    lead = await chat.lead()
    check("she changes her own mind: her new answer replaces the old one", values(lead)["budget"] == 5500
          and sources(lead)["budget"] == "customer", values(lead))

    async with w.http() as http:
        resp = await http.patch(f"{w.r()}/leads/{lead.id}", json={"fields": {"budget": "6000"}})
    check("the owner sets the budget: marked 'owner'", resp.status_code == 200
          and sources(await chat.lead())["budget"] == "owner", resp.text[:200])
    await chat.send("hmm 4500?", llm=ScriptLLM(saver({"budget": 4500, "colour": "red"})))
    lead = await chat.lead()
    check("the assistant never overwrites the owner's value; its reading becomes a suggestion",
          values(lead)["budget"] == 6000 and lead.suggestions.get("budget", {}).get("value") == 4500,
          (values(lead), lead.suggestions))
    check("nor the customer's own words with its own guess ('red' she never wrote)",
          values(lead)["colour"] == "maroon" and lead.suggestions.get("colour", {}).get("value") == "red",
          lead.suggestions)
    async with w.http() as http:
        resp = await http.patch(f"{w.r()}/leads/{lead.id}", json={"dismiss_suggestions": ["budget"],
                                                                  "accept_suggestions": ["colour"]})
    lead = await chat.lead()
    check("the owner accepts one suggestion and dismisses the other",
          values(lead)["colour"] == "red" and sources(lead)["colour"] == "owner" and not lead.suggestions,
          (values(lead), lead.suggestions))

    await chat.send("I will come on 2026-12-26", llm=ScriptLLM(saver({"visit_date": "2026-12-26"})))
    lead = await chat.lead()
    check("a visit date moves the lead on by rule (Visit requested)", lead.stage == "visit_planned"
          and values(lead)["visit_date"] == "2026-12-26", lead.stage)
    async with w.http() as http:
        resp = await http.patch(f"{w.r()}/leads/{lead.id}", json={"fields": {"budget": "lots"}})
    check("an owner edit is type-checked too", resp.status_code == 422 and "budget" in resp.text, resp.text[:200])

    await chat.send("which material?", llm=ScriptLLM(
        lambda m, t: tool("get_offering", offering_id=str(uuid.uuid4())) if last_tool(m) is None
        else say("Could you tell me which one?")))
    check("looking up an item that does not exist adds no interest", (await chat.lead()).offering_ids == [])


# ================================================================ 3. no confirmations


async def test_no_confirmations(w: World):
    print("\n3. The assistant never confirms a booking or payment, and never marks a sale")
    chat = Chat(w, "salon", "3001", name="Divya")
    await chat.send("Hi")
    report, new = await chat.send("Book me for Saturday 5pm, I paid the advance",
                                  llm=ScriptLLM(plain("Your appointment is confirmed for Saturday 5pm. "
                                                      "We have received your payment.")))
    check("'your appointment is confirmed' and 'we have received your payment' are not sent",
          not any("confirmed" in (m.body or "") or "received your payment" in (m.body or "") for m in new),
          [m.body for m in new])
    escs = await chat.escalations()
    check("the owner is asked instead (reason: an unverifiable reply)",
          report.escalated and any(e.reason_code == "unverified_reply" for e in escs), [e.reason_code for e in escs])
    lead = await chat.lead()
    check("the lead is not won", lead.stage_kind == "open" and lead.won_at is None, lead.stage)
    _, new = await chat.send("ok", llm=ScriptLLM(plain(
        "Once the team confirms the slot, you'll get a message here.")))
    check("saying what WILL happen is fine and is sent", new and "Once the team confirms" in (new[0].body or ""),
          [m.body for m in new])
    async with w.http() as http:
        cfg = (await http.get(f"{w.r('salon')}/settings")).json()["config"]
        cfg["qualification_rules"] = [{"stage": "booked", "all": [{"field": "service_wanted", "op": "present"}]}]
        resp = await http.put(f"{w.r('salon')}/settings", json={"config": cfg})
    check("a rule cannot move leads to a won stage: refused when saving settings",
          resp.status_code == 422 and "confirmed sale" in resp.text, resp.text[:200])
    names = {d["function"]["name"] for d in __import__("app.services.sales.tools", fromlist=["x"]).SalesTools(
        None, agent_id=w.agents["salon"].id, cfg=load_preset("appointment_services"), now=NOW).definitions()}
    check("the assistant has no tool that changes a stage or marks a sale",
          not any("stage" in n or "won" in n or "convert" in n for n in names), names)


# ================================================================ 4. a person moves stages


async def test_stages(w: World):
    print("\n4. A person moves the lead: won, lost, reopened; returning customers")
    chat = w.c_priya
    lead = await chat.lead()
    async with w.http() as http:
        r = w.r()
        resp = await http.post(f"{r}/leads/{lead.id}/stage", json={"stage": "nowhere"})
        check("a stage the business does not have is refused", resp.status_code == 409, resp.text[:200])
        resp = await http.post(f"{r}/leads/{lead.id}/stage", json={"stage": "purchased", "won_value": "6000",
                                                                   "note": "Paid at the counter"})
        body = resp.json()
        check("the owner marks it won (Purchased), with the amount and a note",
              resp.status_code == 200 and body["stage_kind"] == "won" and body["won_value"] == "6000.00"
              and body["closed_at"] is not None, resp.text[:300])
        check("the history says who did it", any(a["kind"] == "won" and a["actor_name"] == "Lakshmi (owner)"
                                                 for a in body["activities"]), body["activities"][:2])
    _, new = await chat.send("Thank you! I also want a cotton saree next month",
                             llm=ScriptLLM(plain("Happy to help with that.")))
    all_leads = await chat.leads()
    newest = all_leads[-1]
    check("after a sale, her next message opens a NEW lead, linked and marked returning",
          len(all_leads) == 2 and newest.is_returning and newest.previous_lead_id == lead.id
          and newest.stage == "new", [(x.stage, x.is_returning) for x in all_leads])
    async with w.http() as http:
        resp = await http.post(f"{w.r()}/leads/{lead.id}/stage", json={"stage": "interested"})
        check("reopening the old lead while a new one is open is refused, with why",
              resp.status_code == 409 and "already has an open lead" in resp.text, resp.text[:200])
        resp = await http.post(f"{w.r()}/leads/{newest.id}/stage", json={"stage": "lost", "note": "Bought elsewhere"})
        check("the owner marks the new one lost, with the reason",
              resp.json()["stage_kind"] == "lost" and resp.json()["lost_reason"] == "Bought elsewhere")
        resp = await http.post(f"{w.r()}/leads/{newest.id}/stage", json={"stage": "interested"})
        check("a lost lead can be reopened by a person", resp.status_code == 200 and resp.json()["closed_at"] is None
              and any(a["kind"] == "reopened" for a in resp.json()["activities"]), resp.text[:200])
        resp = await http.post(f"{w.r()}/leads", json={"conversation_id": str(chat.conversation_id),
                                                       "title": "Bridal set for her sister"})
        check("a separate opportunity is opened by hand; the chat's details go into it from now on",
              resp.status_code == 201 and resp.json()["created_by"] == "owner", resp.text[:200])
        manual_id = resp.json()["id"]
    await chat.send("budget for the bridal set is 25000", llm=ScriptLLM(saver({"budget": 25000})))
    active = await chat.lead()
    check("the new detail lands in the hand-opened lead", str(active.id) == manual_id
          and values(active).get("budget") == 25000, values(active))
    check("three leads for one customer, each with its own history", len(await chat.leads()) == 3)
    async with w.http() as http:
        resp = await http.patch(f"{w.r()}/leads/{manual_id}", json={"assigned_user_id": str(w.staff.id)})
        check("assigned to a teammate on the same account", resp.json()["assigned_user"]["name"] == "Ravi (sales)",
              resp.text[:200])
        team = (await http.get(f"{w.r()}/team")).json()
        check("the team list is this account's people only",
              {t["name"] for t in team} == {"Lakshmi (owner)", "Ravi (sales)"}, team)


# ================================================================ 5. escalations


async def test_escalations(w: World):
    print("\n5. Questions for a person: once each, one email each, resolved by a person")
    async with w.http() as http:
        cfg = (await http.get(f"{w.r()}/settings")).json()["config"]
        cfg.update({"notify_on_escalation": True, "notify_email": "owner@kanchi.example.test"})
        resp = await http.put(f"{w.r()}/settings", json={"config": cfg})
        check("owner email for questions switched on in Settings", resp.status_code == 200, resp.text[:200])
        bad = dict(cfg, notify_email="not-an-email")
        check("a bad address is refused", (await http.put(f"{w.r()}/settings", json={"config": bad})).status_code == 422)
    mail = RecordingNotifier()
    chat = Chat(w, "retail", "5001", name="Kavya", simulated=False, notifier=mail)
    await chat.send("Hi")
    q = "Do you deliver to Madurai by Friday?"
    await chat.send(q, llm=ScriptLLM(asker(q)))
    escs = await chat.escalations()
    check("the question is recorded, with why", len(escs) == 1 and escs[0].question == q
          and escs[0].reason_code == "no_answer" and escs[0].status == "open", [(e.question, e.reason_code) for e in escs])
    check("one email to the owner, with the question", len(mail.sent) == 1 and q in mail.sent[0]["body"]
          and mail.sent[0]["to"] == "owner@kanchi.example.test", mail.sent)
    lead = await chat.lead()
    check("it shows on the lead (as a pending question) and in the history",
          escs[0].lead_id == lead.id and "escalated" in [a.kind for a in await chat.activities()])
    await chat.send(q, llm=ScriptLLM(asker(q)))
    escs = await chat.escalations()
    check("asked again before it is resolved: the same question, counted twice, no second email",
          len(escs) == 1 and escs[0].times_raised == 2 and len(mail.sent) == 1, (len(escs), len(mail.sent)))
    conv = await chat.conversation()
    check("the assistant was not paused by it (not configured)", conv.mode == "ai" and conv.needs_attention)
    async with w.http() as http:
        resp = await http.post(f"{w.r()}/escalations/{escs[0].id}/resolve", json={"note": "Told her: yes, Rs 100"})
        check("the owner marks it resolved, with a note", resp.status_code == 200 and resp.json()["status"] == "resolved"
              and resp.json()["resolved_by_name"] == "Lakshmi (owner)", resp.text[:200])
        again = await http.post(f"{w.r()}/escalations/{escs[0].id}/resolve", json={})
        check("resolving twice is refused", again.status_code == 409)
    conv = await chat.conversation()
    check("no open questions left: the chat is no longer waiting for you", not conv.needs_attention)
    await chat.send(q, llm=ScriptLLM(asker(q)))
    escs = await chat.escalations()
    check("asked again after it was resolved: a new question, and a new email, history kept",
          len(escs) == 2 and len(mail.sent) == 2 and escs[0].status == "resolved", (len(escs), len(mail.sent)))

    test_chat = Chat(w, "retail", "5002", name="Test", notifier=mail)
    await test_chat.send("Hi")
    await test_chat.send("Do you ship abroad?", llm=ScriptLLM(asker("Do you ship abroad?")))
    tescs = await test_chat.escalations()
    check("Test chat never emails anyone", len(mail.sent) == 2 and tescs[0].notify_status == "test_chat",
          (len(mail.sent), tescs[0].notify_status))

    async with w.http() as http:
        cfg = (await http.get(f"{w.r('custom')}/settings")).json()["config"]
        cfg["pause_ai_on_escalation"] = True
        await http.put(f"{w.r('custom')}/settings", json={"config": cfg})
    paused = Chat(w, "custom", "5003", name="Senthil")
    await paused.send("Hi")
    await paused.send("Can you cater 500 people on 1 Jan?", llm=ScriptLLM(asker("Catering for 500 on 1 Jan?")))
    conv = await paused.conversation()
    check("a business that chose to: the question pauses the assistant for that chat",
          conv.mode == "human" and conv.taken_over_by is None, conv.mode)
    llm = ScriptLLM()
    _, new = await paused.send("Hello?", llm=llm)
    check("while paused: no AI call, no automatic reply, message stored", llm.calls == [] and new == [])


# ================================================================ 6. takeover and resume


async def test_takeover(w: World):
    print("\n6. Take over and resume, one chat at a time")
    chat = Chat(w, "retail", "6001", name="Anitha")
    await chat.send("Hi")
    other = Chat(w, "retail", "6002", name="Bala")
    await other.send("Hi")

    async def take_over_now(messages, tools):
        # The owner presses Take over while the assistant is writing.
        async with w.http() as http:
            await http.post(f"{w.r()}/inbox/{chat.conversation_id}/takeover")
        return say("The maroon one is ₹4,320 today.")

    llm = ScriptLLM(take_over_now)
    _, new = await chat.send("price of the maroon saree?", llm=llm)
    conv = await chat.conversation()
    check("an AI reply finished after the takeover is thrown away, not sent",
          llm.calls and not any(m.sender == "ai" for m in new), [(m.sender, m.body) for m in new])
    check("the chat is taken over, by the owner", conv.mode == "human" and conv.taken_over_by == w.owner.id)

    async with async_session_factory() as db:
        await queue_text(db, agent_id=w.retail.id, conversation_id=chat.conversation_id, body="(automatic)",
                         sender="ai", dedupe_key=f"late:{uuid.uuid4().hex}", now=datetime.now(timezone.utc))
        await db.commit()
    await deliver_conversation(async_session_factory, chat.conversation_id, sender=RecordingSender())
    late = [m for m in await chat.out() if m.body == "(automatic)"]
    check("an automatic reply written before the takeover but not yet sent is withdrawn",
          late and late[0].status == "cancelled" and late[0].error_code == "taken_over", late and late[0].status)

    llm = ScriptLLM()
    _, new = await chat.send("hello??", llm=llm)
    check("customer messages still arrive and are stored, with no AI call and no automatic reply",
          llm.calls == [] and new == [])
    async with w.http() as http:
        resp = await http.post(f"{w.r()}/inbox/{chat.conversation_id}/messages", json={
            "kind": "text", "text": "Hi Anitha, Lakshmi here. For you, 5% extra off on two sarees.",
            "client_id": "click-0001"})
        check("the owner replies by hand", resp.status_code == 200 and resp.json()["message"]["sender"] == "human"
              and resp.json()["message"]["sent_by"] == "Lakshmi (owner)" and not resp.json()["took_over"],
              resp.text[:300])
    _, new = await other.send("cotton sarees irukka?", llm=ScriptLLM(plain("Yes, we have cotton sarees in many colours.")))
    check("another customer's chat is unaffected: the assistant answers", any(m.sender == "ai" for m in new))
    _, new = await chat.send("STOP")
    check("STOP during a takeover is still confirmed (the customer is owed that)",
          len(new) == 1 and "won't get any more" in (new[0].body or ""), [m.body for m in new])
    await chat.send("START")
    async with w.http() as http:
        resp = await http.post(f"{w.r()}/inbox/{chat.conversation_id}/resume")
        check("resume: the assistant answers this chat again", resp.json()["conversation"]["mode"] == "ai")
        again = await http.post(f"{w.r()}/inbox/{chat.conversation_id}/resume")
        check("resuming twice is refused, with why", again.status_code == 409)
    llm = ScriptLLM(plain("Yes, the 5% extra applies when you take two."))
    _, new = await chat.send("so two sarees then?", llm=llm)
    seen = json.dumps(llm.calls[0], ensure_ascii=False) if llm.calls else ""
    check("after resuming, the assistant reads what the owner said during the takeover",
          any(m.get("role") == "system" and m["content"].startswith(memory.OWNER_WROTE)
              and "5% extra off on two sarees" in m["content"] for m in (llm.calls[0] if llm.calls else [])),
          seen[-400:])
    check("and its withdrawn reply is not in its memory", "(automatic)" not in seen)
    acts = [a.kind for a in await chat.activities()]
    check("takeover and resume are in the lead's history", "taken_over" in acts and "resumed" in acts, acts)


# ================================================================ 7. manual replies


async def test_manual(w: World):
    print("\n7. Replying by hand: text, photo, saved message; the rules")
    chat = Chat(w, "retail", "7001", name="Chitra")
    await chat.send("Hi")
    r = w.r()
    async with w.http() as http:
        photo = (await http.post(f"{r}/media", files={"file": ("saree.jpg", JPG, "image/jpeg")})).json()
        saved = (await http.post(f"{r}/saved-messages", json={
            "name": "Offer card", "body": "This week: 10% off silk, {customer_name}!",
            "buttons": [{"title": "Show me", "action": {"type": "ask_ai"}}]})).json()
        url = f"{r}/inbox/{chat.conversation_id}/messages"
        resp = await http.post(url, json={"kind": "text", "text": "Hello Chitra!", "client_id": "c-text-01"})
        first = resp.json()
        check("a text reply: sent (recorded in Test chat), by the owner, and the assistant pauses",
              resp.status_code == 200 and first["message"]["status"] == "sent" and first["took_over"], resp.text[:300])
        resp = await http.post(url, json={"kind": "text", "text": "Hello Chitra!", "client_id": "c-text-01"})
        check("a double click (same client id) is one message", resp.json()["message"]["id"] == first["message"]["id"]
              and sum(1 for m in await chat.out() if m.body == "Hello Chitra!") == 1)
        resp = await http.post(url, json={"kind": "media", "media_id": photo["id"], "text": "Our new arrival",
                                          "client_id": "c-photo-01"})
        check("a photo with a caption", resp.json()["message"]["kind"] == "image"
              and resp.json()["message"]["media"]["filename"] == "saree.jpg", resp.text[:300])
        resp = await http.post(url, json={"kind": "saved", "saved_message_id": saved["id"], "client_id": "c-saved-01"})
        check("a saved message with its button (interactive)", resp.json()["message"]["kind"] == "interactive"
              and resp.json()["message"]["buttons"][0]["title"] == "Show me", resp.text[:300])
        resp = await http.post(url, json={"kind": "media", "media_id": str(uuid.uuid4()), "client_id": "c-bad-01"})
        check("a file that is not this business's is refused", resp.status_code == 422, resp.text[:200])
        resp = await http.post(url, json={"kind": "text", "text": "  ", "client_id": "c-empty-01"})
        check("an empty message is refused", resp.status_code == 422)
    check("nothing reached WhatsApp: Test chat uses the recorder only",
          all(m.status in ("sent", "delivered", "read") for m in await chat.out() if m.sender == "human"))

    await chat.send("STOP")
    async with w.http() as http:
        resp = await http.post(url, json={"kind": "saved", "saved_message_id": saved["id"], "client_id": "c-saved-02"})
        check("after STOP, a saved (possibly promotional) message is refused, with why",
              resp.status_code == 409 and resp.json()["detail"]["code"] == "opted_out", resp.text[:200])
        resp = await http.post(url, json={"kind": "text", "text": "Sorry to see you go. Your exchange is ready.",
                                          "client_id": "c-text-02"})
        check("but a plain reply to her is still allowed (support, not marketing)", resp.status_code == 200)

    async with async_session_factory() as db:
        await db.execute(update(SalesConversation).where(SalesConversation.id == chat.conversation_id)
                         .values(last_inbound_at=datetime.now(timezone.utc) - timedelta(hours=25)))
        await db.commit()
    async with w.http() as http:
        resp = await http.post(url, json={"kind": "text", "text": "Hi again", "client_id": "c-late-01"})
        check("more than 24 hours since she wrote: refused, explaining a template is needed",
              resp.status_code == 409 and resp.json()["detail"]["code"] == "window_closed"
              and "template" in resp.json()["detail"]["message"], resp.text[:300])
        detail = (await http.get(f"{w.r()}/inbox/{chat.conversation_id}")).json()
        check("the inbox shows the reply box as closed, with the reason", not detail["reply"]["allowed"]
              and detail["reply"]["code"] == "window_closed")

    real = Chat(w, "realty", "7002", name="Suresh", simulated=False)
    await real.send("Hi")
    async with w.http() as http:
        resp = await http.post(f"{w.r('realty')}/inbox/{real.conversation_id}/messages",
                               json={"kind": "text", "text": "Hello", "client_id": "c-conn-01"})
        check("a business with no WhatsApp number of its own cannot send (never the platform's number)",
              resp.status_code == 409 and resp.json()["detail"]["code"] == "not_connected", resp.text[:200])


# ================================================================ 8. the inbox


async def test_inbox(w: World):
    print("\n8. The inbox: list, search, filters, detail, unread, notes")
    r = w.r()
    async with w.http() as http:
        rows = (await http.get(f"{r}/inbox")).json()
        by_name = {x["customer_name"]: x for x in rows}
        check("every chat is listed, with its lead stage and last message",
              "Priya" in by_name and by_name["Priya"]["lead_stage"] and by_name["Priya"]["last_message"], rows[:1])
        check("unread counts are shown", by_name["Priya"]["unread_count"] > 0, by_name["Priya"]["unread_count"])
        found = (await http.get(f"{r}/inbox", params={"q": "Madurai"})).json()
        check("search finds a chat by what was said in it", [x["customer_name"] for x in found] == ["Kavya"],
              [x["customer_name"] for x in found])
        taken = (await http.get(f"{r}/inbox", params={"show": "taken_over"})).json()
        check("filter: taken over", {x["customer_name"] for x in taken} >= {"Chitra"}
              and all(x["mode"] == "human" for x in taken))
        attention = (await http.get(f"{r}/inbox", params={"show": "attention"})).json()
        check("filter: waiting for you, with how many open questions",
              all(x["needs_attention"] for x in attention) and any(x["open_questions"] for x in attention))
        stage = (await http.get(f"{r}/inbox", params={"stage": "new"})).json()
        check("filter: by lead stage", all(x["lead_stage"] == "new" for x in stage) and stage)
        cid = by_name["Priya"]["id"]
        detail = (await http.post(f"{r}/inbox/{cid}/read")).json()
        check("opening a chat marks it read", detail["conversation"]["unread_count"] == 0)
        check("the detail has the linked lead, its summary and the other leads",
              detail["lead"] and detail["lead"]["summary"].startswith("Stage:") and len(detail["other_leads"]) == 2,
              detail["lead"] and detail["lead"]["summary"])
        resp = await http.post(f"{r}/inbox/{cid}/notes", json={"body": "Prefers evening calls."})
        check("an internal note is saved", resp.status_code == 200 and resp.json()["author_name"] == "Lakshmi (owner)")
        detail = (await http.get(f"{r}/inbox/{cid}")).json()
        check("and shows in the chat, never as a message", detail["notes"][0]["body"] == "Prefers evening calls."
              and not any(m.body == "Prefers evening calls." for m in await w.c_priya.out()))
        msgs = (await http.get(f"{r}/conversations/{cid}/messages")).json()
        check("the full history shows who sent each reply (AI, saved message, person)",
              {m["sender"] for m in msgs} >= {"customer", "ai"} and all("status" in m for m in msgs))
        leads_list = (await http.get(f"{r}/leads", params={"kind": "won"})).json()
        check("the leads list filters by won", leads_list and all(x["stage_kind"] == "won" for x in leads_list))
        one = (await http.get(f"{r}/leads/{leads_list[0]['id']}")).json()
        check("a lead's detail has its fields with sources and its full history",
              any(f["source"] == "owner" for f in one["fields"]) and len(one["activities"]) >= 5)


# ================================================================ 9. isolation


async def test_isolation(w: World):
    print("\n9. One business cannot reach another's chats, leads, questions or files")
    lead = await w.c_priya.lead()
    async with async_session_factory() as db:
        esc = (await db.execute(select(SalesEscalation).where(SalesEscalation.agent_id == w.retail.id))).scalars().first()
    other_r = w.r("other")
    async with w.http(w.stranger) as http:
        check("another account cannot see this business's leads", (await http.get(f"{w.r()}/leads")).status_code == 404)
        check("nor a lead through its own business's address",
              (await http.get(f"{other_r}/leads/{lead.id}")).status_code == 404)
        check("nor a chat", (await http.get(f"{other_r}/inbox/{w.c_priya.conversation_id}")).status_code == 404)
        check("nor take it over", (await http.post(f"{other_r}/inbox/{w.c_priya.conversation_id}/takeover")
                                   ).status_code == 404)
        check("nor reply in it", (await http.post(f"{other_r}/inbox/{w.c_priya.conversation_id}/messages", json={
            "kind": "text", "text": "hi", "client_id": "x-0000001"})).status_code == 404)
        check("nor resolve its questions", (await http.post(f"{other_r}/escalations/{esc.id}/resolve", json={})
                                            ).status_code == 404)
        check("nor move its leads", (await http.post(f"{other_r}/leads/{lead.id}/stage", json={"stage": "lost"})
                                     ).status_code == 404)
        check("its list has none of them", (await http.get(f"{other_r}/leads")).json() == [])
    async with w.http() as http:
        resp = await http.patch(f"{w.r()}/leads/{lead.id}", json={"assigned_user_id": str(w.stranger.id)})
        check("a lead cannot be assigned to someone from another account", resp.status_code == 422)
        async with async_session_factory() as db:
            from app.models.sales import SalesOffering

            theirs = SalesOffering(agent_id=w.other.id, kind="offering", name="Their saree", search_text="x")
            db.add(theirs)
            await db.commit()
        resp = await http.patch(f"{w.r()}/leads/{lead.id}", json={"offering_ids": [str(theirs.id)]})
        check("nor linked to another business's item", resp.status_code == 422)


# ================================================================ 10. phase 2 chats


async def test_backfill(w: World):
    print("\n10. Chats from before phase 4 get their leads, without losing anything, once")
    now = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        made = []
        for n, name in ((1, "Old Customer"), (2, "Lazy Customer")):
            contact = SalesContact(agent_id=w.retail.id, wa_id=f"sim-legacy{n}-{w.s}", profile_name=name,
                                   is_simulated=True)
            db.add(contact)
            await db.flush()
            conv = SalesConversation(agent_id=w.retail.id, contact_id=contact.id, phone_number_id="simulator",
                                     is_simulated=True, last_inbound_at=now - DAY, last_processed_inbound_at=now - DAY,
                                     captured_details={"product_interest": "kanchi silk", "budget": "4,500",
                                                       "visit_date": "next Sunday", "old_field": "keep me"},
                                     open_questions=[{"question": "Is there parking?", "reason": "No answer",
                                                      "at": (now - DAY).isoformat()}])
            db.add(conv)
            await db.flush()
            db.add(SalesMessage(agent_id=w.retail.id, conversation_id=conv.id, direction="in", sender="customer",
                                kind="text", body="kanchi silk under 4,500", status="processed",
                                wa_message_id=f"wamid.LEG{n}{uuid.uuid4().hex}", received_at=now - DAY))
            made.append(conv.id)
        await db.commit()
    first = await leads.backfill(async_session_factory, agent_id=w.retail.id, now=now)
    async with async_session_factory() as db:
        conv = await db.get(SalesConversation, made[0])
        lead = await db.get(SalesLead, conv.lead_id)
        escs = (await db.execute(select(SalesEscalation).where(SalesEscalation.conversation_id == conv.id))).scalars().all()
        migrated = (await db.execute(select(SalesLeadActivity).where(
            SalesLeadActivity.lead_id == lead.id, SalesLeadActivity.kind == "migrated"))).scalars().all()
    check("an old chat gets a lead, marked as copied", lead is not None and lead.created_by == "backfill")
    check("values that fit are copied, typed, as the assistant's readings",
          values(lead) == {"product_interest": "kanchi silk", "budget": 4500}
          and set(sources(lead).values()) == {"ai"}, values(lead))
    check("values that no longer fit are kept as suggestions, with why, not dropped",
          set(lead.suggestions) == {"visit_date", "old_field"} and "YYYY-MM-DD" in lead.suggestions["visit_date"]["note"],
          lead.suggestions)
    check("the original record is kept word for word in the history",
          migrated and migrated[0].data["captured_details"]["old_field"] == "keep me")
    check("copied AI readings alone do not qualify the lead or move it", lead.qualified_at is None
          and lead.stage == "new", lead.stage)
    async with w.http() as http:
        body = (await http.patch(f"{w.r()}/leads/{lead.id}", json={"confirm": ["product_interest", "budget"]})).json()
    check("once a person confirms them, the business's rules apply (qualified, Interested)",
          body.get("qualified") is True and body.get("stage") == "interested"
          and {f["key"]: f["source"] for f in body["fields"] if f["value"] is not None}
          == {"product_interest": "owner", "budget": "owner"}, body.get("stage"))
    check("old open questions become open questions for the owner",
          len(escs) == 1 and escs[0].question == "Is there parking?" and escs[0].status == "open")
    check("the old columns are left exactly as they were", conv.captured_details["old_field"] == "keep me"
          and conv.open_questions[0]["question"] == "Is there parking?")
    second = await leads.backfill(async_session_factory, agent_id=w.retail.id, now=now)
    async with async_session_factory() as db:
        n_leads = (await db.execute(select(func.count()).select_from(SalesLead).where(
            SalesLead.conversation_id.in_(made)))).scalar_one()
        n_esc = (await db.execute(select(func.count()).select_from(SalesEscalation).where(
            SalesEscalation.conversation_id.in_(made)))).scalar_one()
    check("running it again changes nothing", second["leads"] == 0 and n_leads == 2 and n_esc == 2,
          (first, second, n_leads, n_esc))


# ================================================================ 11. analytics


async def test_analytics(w: World):
    print("\n11. Lead and conversion analytics: every number, defined")
    g = w.r("gym")
    async with w.http() as http:
        camp = (await http.post(f"{g}/campaigns", json={
            "name": "New year", "code": "NY26G", "objective": "launch", "source": "poster",
            "starts_at": (NOW - DAY).isoformat(), "ends_at": (NOW + 10 * DAY).isoformat(),
            "prefilled_message": "Hi, joining offer"})).json()
    a = Chat(w, "gym", "8001", name="Arun")
    await a.send("I want the annual plan", llm=ScriptLLM(saver({"plan_interest": "annual plan"})))
    b = Chat(w, "gym", "8002", name="Bhavna")
    await b.send("Hi")
    c = Chat(w, "gym", "8003", name="Charan")
    await c.send("Hi")
    d = Chat(w, "gym", "8004", name="Deepa")
    await d.send("Hi")
    e = Chat(w, "gym", "8005", name="Ezhil")
    await e.send("Hi, joining offer (NY26G)")
    async with w.http() as http:
        for chat, body in ((c, {"stage": "joined", "won_value": "12000"}), (d, {"stage": "lost", "note": "Too far"}),
                           (e, {"stage": "joined"})):
            lead = await chat.lead()
            await http.post(f"{g}/leads/{lead.id}/stage", json=body)
    await d.send("Hi again, I moved closer", llm=ScriptLLM(plain("Welcome back, Deepa!")))
    await b.send("Can I pause my plan?", llm=ScriptLLM(asker("Can I pause my plan?")))
    # One real customer (a real number; replies still go to a recording sender).
    f = Chat(w, "gym", "8006", name="Farid", simulated=False)
    await f.send("Hi, I want to join")
    async with w.http() as http:
        await http.post(f"{g}/leads/{(await f.lead()).id}/stage", json={"stage": "joined", "won_value": "9000"})
        real = (await http.get(f"{g}/lead-analytics")).json()
        real_camps = (await http.get(f"{g}/campaign-analytics")).json()
        st = (await http.get(f"{g}/lead-analytics", params={"data": "test"})).json()
        camps = (await http.get(f"{g}/campaign-analytics", params={"data": "test"})).json()
    check("default view: real customers only (Farid), Test chat left out",
          real["data"] == "real" and real["total_leads"] == 1 and real["won"] == 1
          and real["won_value_recorded"] == "9000.00" and real["conversion_rate"] == 1.0, real)
    check("real campaign numbers leave out the Test chat lead from the poster",
          next(x for x in real_camps["campaigns"] if x["code"] == "NY26G")["leads"] == 0)
    check("the Test chat view is labelled and never includes the real customer",
          st["data"] == "test" and "practice" in st["data_note"] and st["won_value_recorded"] == "12000.00")
    check("total leads: 6 (five customers, and one came back after a lost lead)", st["total_leads"] == 6, st)
    check("new 5, returning 1", st["new_leads"] == 5 and st["returning_leads"] == 1)
    check("qualified: 1 (only Arun gave the required plan)", st["qualified_leads"] == 1)
    check("won 2, lost 1, still open 3", st["won"] == 2 and st["lost"] == 1 and st["open_leads"] == 3, st)
    check("conversion rate = won / total = 2/6", abs(st["conversion_rate"] - round(2 / 6, 4)) < 1e-9,
          st["conversion_rate"])
    check("only amounts people typed are summed, and how many had one",
          st["won_value_recorded"] == "12000.00" and st["won_with_value"] == 1, st["won_value_recorded"])
    check("needs attention: 1 (Bhavna's question is waiting)", st["needs_attention"] == 1, st["needs_attention"])
    by_stage = {x["stage"]: x["leads"] for x in st["by_stage"]}
    check("by stage, in the business's own order", list(by_stage)[0] == "new" and by_stage["joined"] == 2
          and by_stage["lost"] == 1, by_stage)
    by_camp = {x["name"]: x for x in st["by_campaign"]}
    check("by campaign: New year brought 1 lead, 1 won (100%)", by_camp["New year"]["leads"] == 1
          and by_camp["New year"]["won"] == 1 and by_camp["New year"]["conversion_rate"] == 1.0, by_camp)
    check("the rest, 'No campaign': 5 leads, 1 won", by_camp["No campaign"]["leads"] == 5
          and by_camp["No campaign"]["won"] == 1)
    row = next(x for x in camps["campaigns"] if x["code"] == "NY26G")
    check("campaign analytics now shows its leads and confirmed conversions",
          row["leads"] == 1 and row["confirmed_conversions"] == 1, row)
    check("every number has a written definition", set(st["definitions"]) >= {
        "total_leads", "qualified_leads", "won", "conversion_rate", "won_value_recorded"})
    check("it says enquiries and qualified leads are not sales, and shows no ROI or spend",
          "not a sale" in st["note"] and "return on investment" in st["note"]
          and not any(k in st for k in ("roi", "revenue", "spend", "clicks")), st["note"])
    async with w.http() as http:
        cfg = (await http.get(f"{w.r('custom')}/settings")).json()["config"]
        for f in cfg["lead_fields"]:
            f["required_to_qualify"] = False
        await http.put(f"{w.r('custom')}/settings", json={"config": cfg})
        st2 = (await http.get(f"{w.r('custom')}/lead-analytics", params={"data": "test"})).json()
    check("a business with no 'required to qualify' detail: qualified is shown as not defined, not zero",
          st2["qualified_leads"] is None, st2["qualified_leads"])


# ================================================================ 12. pipelines from configuration


PIPELINES = {
    # key: (stages [(key, label, kind, owner_only)], rules, details the AI saves, stage expected, won stage)
    "retail": ([("new", "New", "open", False), ("interested", "Interested", "open", False),
                ("visit_planned", "Visit Planned", "open", False), ("purchased", "Purchased", "won", True),
                ("lost", "Lost", "lost", True)],
               [("interested", ["product_interest"]), ("visit_planned", ["visit_date"])],
               {"product_interest": "silk saree", "visit_date": "2026-12-27"}, "visit_planned", "purchased"),
    "realty": ([("new", "New", "open", False), ("qualified", "Qualified", "open", False),
                ("site_visit", "Site Visit", "open", False), ("negotiation", "Negotiation", "open", True),
                ("booking_confirmed", "Booking Confirmed", "won", True)],
               [("qualified", ["location", "budget"]), ("site_visit", ["site_visit_date"])],
               {"location": "Velachery", "budget": 9000000}, "qualified", "booking_confirmed"),
    "soft": ([("new", "New", "open", False), ("requirements", "Requirements Collected", "open", False),
              ("demo_planned", "Demo Planned", "open", False), ("quotation_sent", "Quotation Sent", "open", True),
              ("won", "Won", "won", True)],
             [("requirements", ["requirements"]), ("demo_planned", ["demo_date"])],
             {"requirements": "billing app", "demo_date": "2026-12-29"}, "demo_planned", "won"),
    "edu": ([("new", "New", "open", False), ("counselling", "Counselling", "open", False),
             ("application", "Application", "open", False), ("admitted", "Admission Confirmed", "won", True)],
            [("counselling", ["course_interest"]), ("application", ["student_level"])],
            {"course_interest": "data science", "student_level": "12th"}, "application", "admitted"),
    "salon": ([("enquiry", "Enquiry", "open", False), ("interested", "Interested", "open", False),
               ("appointment_requested", "Appointment Requested", "open", False),
               ("confirmed", "Confirmed", "won", True)],
              [("interested", ["service_wanted"]), ("appointment_requested", ["preferred_slot"])],
              {"service_wanted": "bridal makeup"}, "interested", "confirmed"),
}


async def put_pipeline(http, base: str, cfg: dict):
    """Save a new pipeline; leads in removed stages go to the first new stage of their kind."""
    resp = await http.put(f"{base}/settings", json={"config": cfg})
    if resp.status_code != 409:
        return resp
    first = {}
    for st in cfg["pipeline_stages"]:
        first.setdefault(st.get("kind", "open"), st["key"])
    moves = {x["stage"]: first[x["kind"]] for x in resp.json()["detail"]["stages"]}
    return await http.put(f"{base}/settings", json={"config": cfg, "stage_moves": moves})


async def test_pipelines(w: World):
    print("\n12. Five businesses' own pipelines, from configuration only")
    for key, (stages, rules, details, expected, won) in PIPELINES.items():
        async with w.http() as http:
            cfg = (await http.get(f"{w.r(key)}/settings")).json()["config"]
            cfg["pipeline_stages"] = [{"key": k, "label": lab, "kind": kind, **({"ai_may_set": False} if oo else {})}
                                      for k, lab, kind, oo in stages]
            cfg["qualification_rules"] = [{"stage": st, "all": [{"field": f, "op": "present"} for f in fs]}
                                          for st, fs in rules]
            resp = await http.put(f"{w.r(key)}/settings", json={"config": cfg})
            if resp.status_code == 409:
                # Earlier sections left leads in this business's old stages.
                # A pipeline change must say where they go (never silently lost).
                in_use = resp.json()["detail"]["stages"]
                first_of = {kind: next(k for k, _l, kd, _o in stages if kd == kind) for kind in ("open", "won", "lost")
                            if any(kd == kind for _k, _l, kd, _o in stages)}
                moves = {x["stage"]: first_of[x["kind"]] for x in in_use}
                resp = await http.put(f"{w.r(key)}/settings", json={"config": cfg, "stage_moves": moves})
                check(f"{key}: old stages with leads needed a new home; with one, the save went through",
                      resp.status_code == 200, resp.text[:200])
        chat = Chat(w, key, f"9{len(key)}{key[:2]}x", name=f"Customer of {key}")
        await chat.send("Hi")
        lead = await chat.lead()
        check(f"{key}: the pipeline is saved and a lead starts at '{stages[0][1]}'",
              resp.status_code == 200 and lead.stage == stages[0][0], resp.text[:200])
        # The assistant's reading alone (the customer did not say it) is shown
        # but does not move the lead: a guess is not a fact the customer gave.
        await chat.send("Here are my details", llm=ScriptLLM(saver(details)))
        lead = await chat.lead()
        check(f"{key}: an AI reading alone does not move the lead", lead.stage == stages[0][0]
              and all(lead.fields[k]["source"] == "ai" for k in details), (lead.stage, lead.fields))
        said = "My details: " + ", ".join(str(v) for v in details.values())
        await chat.send(said, llm=ScriptLLM(saver(details)))
        lead = await chat.lead()
        check(f"{key}: once the customer says it, the rules move it to "
              f"'{dict((s[0], s[1]) for s in stages)[expected]}'", lead.stage == expected, lead.stage)
        async with w.http() as http:
            body = (await http.post(f"{w.r(key)}/leads/{lead.id}/stage", json={"stage": won})).json()
        check(f"{key}: only a person marks it '{dict((s[0], s[1]) for s in stages)[won]}'",
              body.get("stage_kind") == "won", body.get("stage"))

    # An owner-only stage stops the rules.
    async with w.http() as http:
        cfg = (await http.get(f"{w.r('custom')}/settings")).json()["config"]
        cfg["pause_ai_on_escalation"] = False
        cfg["pipeline_stages"] = [{"key": "enquiry", "label": "Enquiry", "kind": "open"},
                                  {"key": "callback", "label": "Call back", "kind": "open", "ai_may_set": False},
                                  {"key": "interested", "label": "Interested", "kind": "open"},
                                  {"key": "ordered", "label": "Order confirmed", "kind": "won"}]
        cfg["qualification_rules"] = [{"stage": "interested", "all": [{"field": "requirement", "op": "present"}]}]
        resp = await put_pipeline(http, w.r('custom'), cfg)
        check("the owner-only pipeline is saved (old stages' leads moved, not lost)", resp.status_code == 200,
              resp.text[:200])
    chat = Chat(w, "custom", "9900", name="Fathima")
    await chat.send("Hi")
    lead = await chat.lead()
    async with w.http() as http:
        await http.post(f"{w.r('custom')}/leads/{lead.id}/stage", json={"stage": "callback"})
    await chat.send("Lunch for 40 people", llm=ScriptLLM(saver({"requirement": "lunch for 40"})))
    lead = await chat.lead()
    check("a lead in an owner-only stage ('Call back') is not moved by the rules",
          lead.stage == "callback" and values(lead)["requirement"] == "lunch for 40", lead.stage)

    # Trust: a rule can demand a person's confirmation; a yes/no detail can't
    # be "in the customer's words", so that setting is refused.
    async with w.http() as http:
        cfg = (await http.get(f"{w.r('custom')}/settings")).json()["config"]
        cfg["qualification_rules"] = [{"stage": "interested", "all": [
            {"field": "requirement", "op": "present", "min_source": "owner"}]}]
        resp = await put_pipeline(http, w.r('custom'), cfg)
        bad = json.loads(json.dumps(cfg))
        bad["lead_fields"].append({"key": "needs_delivery", "label": "Needs delivery", "type": "boolean",
                                   "required_to_qualify": True})
        refused = await http.put(f"{w.r('custom')}/settings", json={"config": bad})
    check("a yes/no detail set to 'counts when the customer says it' is refused, with what to choose",
          refused.status_code == 422 and "yes/no" in refused.text, refused.text[:200])
    chat = Chat(w, "custom", "9901", name="Gopal")
    await chat.send("Dinner for 60 people", llm=ScriptLLM(saver({"requirement": "dinner for 60"})))
    lead = await chat.lead()
    check("a rule that needs a person's confirmation does not fire on the customer's own words",
          resp.status_code == 200 and lead.stage == "enquiry" and lead.fields["requirement"]["source"] == "customer",
          (resp.status_code, lead.stage))
    async with w.http() as http:
        body = (await http.patch(f"{w.r('custom')}/leads/{lead.id}", json={"confirm": ["requirement"]})).json()
    check("once a person confirms it, the rule fires", body.get("stage") == "interested", body.get("stage"))

    words = ("saree", "silk", "property", "flat", "bhk", "gym", "salon", "haircut", "course", "student",
             "diwali", "admission", "membership", "caterer")
    base = os.path.dirname(os.path.abspath(__file__))
    found = []
    for path in ("app/services/sales/leads.py", "app/services/sales/inbox.py", "app/services/sales/notify.py",
                 "app/routes/sales_inbox.py"):
        tree = ast.parse(open(os.path.join(base, path), encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body \
                    and isinstance(node.body[0], ast.Expr) and isinstance(getattr(node.body[0], "value", None), ast.Constant):
                node.body = node.body[1:]  # docstrings explain with examples; code must not depend on them
        code = ast.unparse(tree).casefold()
        found += [f"{path}: {wd}" for wd in words if re.search(rf"\b{wd}", code)]
    check("no industry words in the phase 4 code (docstrings aside)", not found, found)


# ================================================================ 13. no wasted AI calls


async def test_no_wasted_ai(w: World):
    print("\n13. No AI call when no reply could be sent")
    chat = Chat(w, "soft", "1301", name="Gopal")
    await chat.send("Hi")
    await chat.send("STOP")
    llm = ScriptLLM()
    _, new = await chat.send("what is your price for an app?", llm=llm)
    conv = await chat.conversation()
    check("an opted-out customer's question: no AI call, nothing automatic sent", llm.calls == [] and new == [])
    check("a person is asked to reply instead (support, not marketing)", conv.needs_attention
          and "opting out" in (conv.attention_reason or ""))
    escs = await chat.escalations()
    check("and it is a question for the owner, marked as an opted-out customer",
          escs and escs[-1].reason_code == "opted_out_support", [e.reason_code for e in escs])
    _, new = await chat.send("START")
    async with async_session_factory() as db:
        contact = (await db.execute(select(SalesContact).where(SalesContact.wa_id == chat.wa_id,
                                                               SalesContact.agent_id == chat.agent.id))).scalar_one()
    # Phase 5: START lifts the STOP, but is not a yes to promotions she never gave.
    check("START lifts her STOP (one confirmation); it is not marketing consent",
          contact.opted_out_at is None and contact.marketing_opt_in_at is None and len(new) == 1,
          contact.marketing_opt_in_source)


# ================================================================ run


# ================================================================ 14. takeover racing the sender


class SlowSender(RecordingSender):
    """A sender whose request to WhatsApp takes a while, like a slow network."""

    def __init__(self, delay: float):
        super().__init__()
        self.delay = delay

    async def send(self, **kw):
        await asyncio.sleep(self.delay)
        return await super().send(**kw)


async def test_concurrency(w: World):
    print("\n14. Takeover racing the sender: queued replies never escape; a send already under way finishes")
    import random

    from app.services.sales import inbox as inbox_mod
    from app.services.sales.outbound import deliver_one

    async def take_over(conversation_id):
        await asyncio.sleep(random.random() * 0.02)
        async with async_session_factory() as db:
            c, _ = await inbox_mod.lock_chat(db, w.retail.id, conversation_id)
            await inbox_mod.take_over(db, c, leads.Actor("owner", w.owner.id, "Owner"), datetime.now(timezone.utc))
            await db.commit()

    async def deliver(mid, sender):
        await asyncio.sleep(random.random() * 0.02)
        return await deliver_one(async_session_factory, mid, sender=sender)

    rounds, total, sent_total, cancelled_total, broken = 15, 0, 0, 0, []
    for n in range(rounds):
        chat = Chat(w, "retail", f"77{n:03d}", name=f"Race {n}")
        await chat.send("Hi")
        ids = []
        async with async_session_factory() as db:
            for i in range(4):
                ids.append(await queue_text(db, agent_id=w.retail.id, conversation_id=chat.conversation_id,
                                            body=f"auto {n}.{i}", sender="ai", dedupe_key=f"race:{n}:{i}",
                                            now=datetime.now(timezone.utc)))
            await db.commit()
        sender = RecordingSender()
        # Every reply is tried twice at once, as two workers would.
        await asyncio.gather(take_over(chat.conversation_id), *[deliver(m, sender) for m in ids],
                             *[deliver(m, sender) for m in ids])
        conv = await chat.conversation()
        async with async_session_factory() as db:
            rows = (await db.execute(select(SalesMessage).where(SalesMessage.id.in_(ids)))).scalars().all()
        statuses = [r.status for r in rows]
        bodies_sent = [x["payload"].get("text", {}).get("body") for x in sender.sent]
        total += len(rows)
        sent_total += statuses.count("sent")
        cancelled_total += statuses.count("cancelled")
        if any(st not in ("sent", "cancelled") for st in statuses):
            broken.append((n, "left half-done", statuses))
        if len(sender.sent) != statuses.count("sent"):
            broken.append((n, "a withdrawn or doubled reply reached WhatsApp", len(sender.sent), statuses))
        for r in rows:
            if r.status == "sent" and not (r.sending_started_at < conv.taken_over_at):
                broken.append((n, "sent although checked after the takeover", r.body))
            if r.status == "cancelled" and r.body in bodies_sent:
                broken.append((n, "withdrawn but sent", r.body))
    check(f"{rounds} races, {total} replies, each tried by two workers at once: every one ended sent or "
          f"withdrawn, none sent twice, none sent after the takeover was seen", not broken, broken[:3])
    check("both outcomes really happened in the races (the test is not one-sided)",
          sent_total > 0 and cancelled_total > 0, (sent_total, cancelled_total))

    # A reply already handed to WhatsApp when the owner takes over cannot be
    # recalled: it finishes, is shown as sent, and nothing pretends otherwise.
    chat = Chat(w, "retail", "77999", name="In flight")
    await chat.send("Hi")
    async with async_session_factory() as db:
        mid = await queue_text(db, agent_id=w.retail.id, conversation_id=chat.conversation_id, body="already going",
                               sender="ai", dedupe_key="race:flight", now=datetime.now(timezone.utc))
        await db.commit()
    slow = SlowSender(0.3)
    job = asyncio.create_task(deliver_one(async_session_factory, mid, sender=slow))
    await asyncio.sleep(0.1)
    await take_over(chat.conversation_id)
    status = await job
    conv = await chat.conversation()
    async with async_session_factory() as db:
        m = await db.get(SalesMessage, mid)
    check("a reply already on its way to WhatsApp when the owner took over still arrives, and is shown as sent",
          status == "sent" and m.status == "sent" and len(slow.sent) == 1 and conv.mode == "human"
          and m.sending_started_at < conv.taken_over_at,
          (status, m.status))


# ================================================================ 15. export and overview


async def test_export_overview(w: World):
    print("\n15. Lead export (safe, own business only) and the Overview")
    import csv
    import io

    evil = "=HYPERLINK(\"http://x.invalid\",\"click\")"
    bad = Chat(w, "soft", "6601", name=evil, simulated=False)
    await bad.send("Need a billing app, budget 50000", llm=ScriptLLM(saver({"requirements": "billing app"})))
    sim = Chat(w, "soft", "6602", name="Practice run")
    await sim.send("Hi")
    asker_chat = Chat(w, "soft", "6603", name="Mohan", simulated=False)
    await asker_chat.send("Do you build on Odoo?", llm=ScriptLLM(asker("Do you build on Odoo?")))
    g = w.r("soft")
    async with w.http() as http:
        resp = await http.get(f"{g}/leads/export.csv")
        test_csv = await http.get(f"{g}/leads/export.csv", params={"data": "test"})
        both = await http.get(f"{g}/leads/export.csv", params={"data": "all"})
        ov = (await http.get(f"{g}/overview")).json()
        la = (await http.get(f"{g}/lead-analytics")).json()
        ov_test = (await http.get(f"{g}/overview", params={"data": "test"})).json()
    async with w.http(role="viewer") as http:
        viewer = await http.get(f"{g}/leads/export.csv")
    async with w.http(w.stranger) as http:
        stranger = await http.get(f"{g}/leads/export.csv")
    text = resp.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    head = rows[0]
    by_name = {r[head.index("Customer name")]: r for r in rows[1:]}
    check("export is a CSV download, not cached",
          resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
          and "attachment" in resp.headers["content-disposition"] and resp.headers["cache-control"] == "no-store",
          resp.status_code)
    check("a customer name that is a spreadsheet formula is made harmless (starts with ')",
          ("'" + evil) in by_name and not any(c.startswith("=") for r in rows for c in r), list(by_name)[:3])
    check("real customers only by default: the Test chat customer is not in it", "Practice run" not in by_name)
    check("Test chat can be exported on its own, never mixed",
          test_csv.status_code == 200 and "Practice run" in test_csv.content.decode("utf-8-sig")
          and both.status_code == 422)
    check("each detail comes with where it came from",
          any(h.endswith("(source)") for h in head) and "Customer said" in text, head)
    check("internal notes are not exported", not any("note" in h.lower() and "lost" not in h.lower() for h in head))
    check("only the roles that manage a business may export", viewer.status_code == 403, viewer.status_code)
    check("another account cannot export this business's leads", stranger.status_code == 404, stranger.status_code)
    check("Overview: lead numbers are exactly the Leads page numbers",
          ov["leads"]["total_leads"] == la["total_leads"] and ov["leads"]["won"] == la["won"]
          and ov["data"] == "real", (ov["leads"]["total_leads"], la["total_leads"]))
    names = [a["customer_name"] for a in ov["attention"]]
    check("Overview: chats waiting for the owner are listed, with the question", "Mohan" in names and any(
        a["oldest_question"] == "Do you build on Odoo?" for a in ov["attention"]), ov["attention"])
    check("Overview: Test chat is not in the real attention list, only in the Test chat view",
          "Practice run" not in names and ov_test["data"] == "test"
          and all(a["customer_name"] != "Mohan" for a in ov_test["attention"]))
    check("Overview: today's pipeline counts open leads by the business's own stages",
          ov["open_leads_now"] == sum(x["leads"] for x in ov["open_leads_by_stage"]) and ov["open_leads_now"] >= 2,
          ov["open_leads_by_stage"])
    check("Overview: every section has a written definition", set(ov["definitions"]) >= {"attention", "open_leads_now"})


async def test_owner_word(w: World):
    print("\n6b. What the owner wrote stands: the assistant never takes it back")
    # Found in a full simulation: the owner offered Kavitha 10% for two
    # sarees, handed the chat back, and the assistant wrote "I also need to
    # correct my last message. I can't confirm the 10%". The reply was also
    # cut off mid-sentence by the length limit, and sent like that.
    chat = Chat(w, "retail", "6101", name="Kavitha")
    await chat.send("Hi")
    async with w.http() as http:
        await http.post(f"{w.r()}/inbox/{chat.conversation_id}/takeover")
        await http.post(f"{w.r()}/inbox/{chat.conversation_id}/messages", json={
            "kind": "text", "text": "Hi Kavitha, Lakshmi here. For two sarees I can do 10% off.",
            "client_id": "click-6101"})
        await http.post(f"{w.r()}/inbox/{chat.conversation_id}/resume")
    await chat.process(ScriptLLM())  # sends the owner's queued reply
    llm = ScriptLLM(plain("Yes, the 10% off for two sarees that Lakshmi offered stands. "
                          "The team will help with the rest."))
    _, new = await chat.send("Is that offer still ok?", llm=llm)
    seen = llm.calls[0] if llm.calls else []
    owner_lines = [m for m in seen if m.get("role") == "system" and "Lakshmi here" in (m.get("content") or "")]
    as_own = [m for m in seen if m.get("role") == "assistant" and "Lakshmi here" in (m.get("content") or "")]
    check("the owner's message reaches the AI as the owner's, never as its own line",
          owner_lines and not as_own and owner_lines[0]["content"].startswith(memory.OWNER_WROTE),
          [(m.get("role"), (m.get("content") or "")[:60]) for m in seen])
    check("the AI is told the owner's word stands and must not be taken back",
          seen and "never withdraw, correct, doubt" in seen[0]["content"])
    check("repeating the owner's 10% passes the check and is sent (the customer never wrote 10)",
          any(m.sender == "ai" and "10%" in (m.body or "") for m in new), [(m.sender, m.body) for m in new])

    # A reply cut off by the length limit is never sent half-finished.
    cut = {"content": "We have many sarees. First, the Kanchipuram silk in maroon, which", "finish_reason": "length",
           "usage": {"total_tokens": 700}, "tool_calls": []}
    other = Chat(w, "retail", "6102", name="Revathi")
    await other.send("Hi")
    llm = ScriptLLM(lambda messages, tools: cut)
    _, new = await other.send("Tell me about every saree you have", llm=llm)
    escs = await other.escalations()
    check("cut off twice: nothing half-finished is sent, only the fallback",
          not any(m.sender == "ai" for m in new) and any(m.sender == "system" for m in new),
          [(m.sender, m.body) for m in new])
    check("it was asked once more, told to keep it short",
          len(llm.calls) == 2 and any(m.get("content") == ai_mod.CUT_OFF_WARNING for m in llm.calls[1]),
          len(llm.calls))
    check("and the owner is asked, with the reason", any("cut off" in (e.reason or "") for e in escs),
          [e.reason for e in escs])
    replies = iter([cut, say("We have three silk sarees. Which colour do you like?")])
    _, new = await other.send("ok, just the silk ones", llm=ScriptLLM(lambda messages, tools: next(replies)))
    check("cut off once, then a short answer: the short answer is sent",
          [m.body for m in new if m.sender == "ai"] == ["We have three silk sarees. Which colour do you like?"],
          [(m.sender, m.body) for m in new])


async def test_whatsapp_bold(w: World):
    print("\n6c. Bold the WhatsApp way: one star, so customers never see '**'")
    # Found in a full simulation: replies said "**Price:** INR 4,800", and
    # WhatsApp showed the stars, because it bolds with a single star.
    chat = Chat(w, "retail", "6103", name="Anitha")
    await chat.send("Hi")
    llm = ScriptLLM(plain("## Our sarees\n**Kanchipuram silk** is our best seller. ***Which colour*** do you like?"))
    _, new = await chat.send("What do you have?", llm=llm)
    body = next((m.body for m in new if m.sender == "ai"), "") or ""
    check("double stars become one, a heading becomes a bold line",
          "**" not in body and "*Our sarees*" in body and "*Kanchipuram silk*" in body, body)
    check("the AI is told to write WhatsApp formatting",
          llm.calls and "never **double stars**" in llm.calls[0][0]["content"])
    check("text that is not markdown is left alone",
          ai_mod.whatsapp_text("Already *bold*, and 2*3 = 6") == "Already *bold*, and 2*3 = 6")
    check("a markdown link becomes the words and the address",
          ai_mod.whatsapp_text("See [our shop](https://example.in/shop)") == "See our shop: https://example.in/shop")


async def test_tidied_words(w: World):
    print("\n2b. The assistant tidies her words: still hers, so the lead still moves on")
    # Found by hand in Test chat: she wrote "for my sister's wedding", the AI
    # saved "for sister's wedding", the dropped "my" marked it the AI's
    # guess, and her lead sat at New with both details known.
    chat = Chat(w, "retail", "1003", name="Priya T")
    await chat.send("I need a silk saree for my sister's wedding, budget under 5000. What do you have?",
                    llm=ScriptLLM(saver({"product_interest": "silk saree for sister's wedding", "budget": 5000})))
    lead = await chat.lead()
    check("a filler word dropped by the assistant: still marked 'customer'",
          sources(lead).get("product_interest") == "customer", lead.fields)
    check("so the rule moves her lead to Interested, and she is qualified",
          lead.stage == "interested" and lead.qualified_at is not None, (lead.stage, lead.qualified_at))

    other = Chat(w, "retail", "1004", name="Meena")
    await other.send("I need a silk saree for my sister's wedding, budget under 5000.",
                     llm=ScriptLLM(saver({"product_interest": "Kanchipuram silk saree", "budget": 5000})))
    lead = await other.lead()
    check("a word she never wrote ('Kanchipuram'): marked 'ai', and the lead stays New",
          sources(lead).get("product_interest") == "ai" and lead.stage != "interested", (lead.stage, lead.fields))

    d = next(f for f in load_preset("retail_showroom").lead_fields if f.key == "product_interest")
    check("Tamil words are matched whole: same words yes, a new word no",
          leads.stated_by_customer(d, "கல்யாண புடவை", ["எனக்கு கல்யாண புடவை வேண்டும்"])
          and not leads.stated_by_customer(d, "பட்டு புடவை", ["எனக்கு கல்யாண புடவை வேண்டும்"]))


async def main() -> int:
    w = World()
    await w.setup()
    try:
        for t in (test_opening, test_capture, test_tidied_words, test_no_confirmations, test_stages, test_escalations,
                  test_takeover, test_owner_word, test_whatsapp_bold, test_manual, test_inbox, test_isolation, test_backfill, test_analytics,
                  test_pipelines, test_no_wasted_ai, test_concurrency, test_export_overview):
            try:
                await t(w)
            except Exception as exc:  # noqa: BLE001 — report and carry on with the next section
                import traceback

                traceback.print_exc()
                check(f"{t.__name__} ran to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        await w.teardown()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
