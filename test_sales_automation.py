"""
Sales Assistant phase 5: Meta templates, marketing consent, follow-ups, broadcasts.

Run against the throwaway test database and test Redis (see CLAUDE.md):

    python test_sales_automation.py

No real AI, no real WhatsApp, no real email. The AI is ScriptLLM; WhatsApp is
RecordingSender (and an httpx MockTransport standing in for Meta's template
list); testenv.py blocks every non-local connection.

What it proves:
   1. Template sync keeps Meta's full parts; statuses and webhooks; which
      templates are refused (rejected, paused, disabled, one-time-passcode,
      unsupported parts).
   2. Variable mapping: checked, filled per customer, missing values refused,
      values cleaned, the exact wire Meta expects (named, media, URL, coupon,
      quick-reply payloads).
   3. Inbox: a template can be sent when the window is closed; free text
      cannot; marketing needs consent; STOP blocks.
   4. Consent: an enquiry is not consent; STOP, START, resubscription, opt-in
      and stop-promotions buttons, the owner's record with evidence; history
      is append-only; one business's STOP never touches another.
   5. Follow-ups: rule checks; planned once; open window -> saved message,
      closed -> template, neither -> skipped with the reason; attempts.
   6. A customer reply cancels waiting follow-ups (and withdraws a queued one).
   7. Takeover cancels and pauses promotions; resuming the AI does not restart them.
   8. Ended campaigns and offers stop their follow-ups; dates; quiet hours.
   9. Two scheduler runs at once: one message. Restart and "uncertain".
  10. Broadcasts: who is eligible and why not; explicit confirmation of the
      exact preview (test_sales_safety.py has the edge cases); consent changes after scheduling; cancel; throttling.
  11. Rate limits and safe retries.
  12. One business can never reach another's templates, rules, broadcasts,
      follow-ups or consent.
  13. Overview numbers, and Test chat kept out of real numbers.
  14. Replies to templates: button actions, the AI resumes with context,
      obsolete follow-ups cancelled.
  15. Six industry demos from configuration; no industry words in phase 5 code;
      the scheduler job and separate tables.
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

import httpx  # noqa: E402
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
    SalesCampaign,
    SalesCampaignTouch,
    SalesContact,
    SalesConversation,
    SalesLead,
    SalesMessage,
    SalesOffer,
    SalesSettings,
)
from app.models.sales_automation import (  # noqa: E402
    SalesBroadcastRecipient,
    SalesConsentEvent,
    SalesFollowup,
    SalesFollowupRule,
)
from app.models.whatsapp_template_status import SYNC_MARKER, WhatsAppTemplateStatus  # noqa: E402
from app.services import whatsapp_approvals  # noqa: E402
from app.services.channel_settings import apply_update  # noqa: E402
from app.services.sales import ai as ai_mod  # noqa: E402
from app.services.sales import automation, broadcasts, followups, templates  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402
from app.services.sales.inbound import ingest_change  # noqa: E402
from app.services.sales.outbound import deliver_conversation, mark_stale_sending  # noqa: E402
from app.services.sales.processor import process_conversation  # noqa: E402
from app.services.sales.sender import RecordingSender, SendOutcome  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
JPG = b"\xff\xd8\xff\xe0" + b"0" * 64


def check(name: str, ok: bool, detail="") -> None:
    RESULTS.append((name, bool(ok), str(detail)))
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + ("" if ok else f"  — {detail}"))


def now() -> datetime:
    return datetime.now(timezone.utc)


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


def plain(text: str):
    return lambda messages, tools: say(text)


def saver(details: dict, reply: str = "Noted, thank you!"):
    def handler(messages, tools):
        if last_tool(messages) is None:
            return tool("save_customer_details", details=details)
        return say(reply)
    return handler


# ================================================================ templates Meta "approved"


def body_c(text, examples=None, named=None):
    c = {"type": "BODY", "text": text}
    if examples:
        c["example"] = {"body_text": [examples]}
    if named:
        c["example"] = {"body_text_named_params": [{"param_name": k, "example": v} for k, v in named.items()]}
    return c


TEMPLATES = [
    # name, language, status, category, components, parameter_format, rejected reason
    ("checking_in", "en", "APPROVED", "UTILITY", [
        body_c("Hi {{1}}, just checking in about {{2}}. Reply here with any questions. - {{3}}",
               ["Priya", "the silk saree", "Kanchi Silks"]),
        {"type": "FOOTER", "text": "Reply STOP to opt out"},
        {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Yes, interested"},
                                        {"type": "QUICK_REPLY", "text": "Talk to someone"},
                                        {"type": "QUICK_REPLY", "text": "Stop promotions"}]},
    ], "positional", None),
    ("festive_offer", "en", "APPROVED", "MARKETING", [
        {"type": "HEADER", "format": "IMAGE"},
        body_c("Hello {{first_name}}! {{offer}} at {{shop}} till {{ends}}.",
               named={"first_name": "Priya", "offer": "20% off", "shop": "Kanchi Silks", "ends": "15 Jan"}),
        {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Show me"},
                                        {"type": "QUICK_REPLY", "text": "I agree to offers"},
                                        {"type": "URL", "text": "See offer", "url": "https://shop.example/o/{{1}}",
                                         "example": ["pongal"]},
                                        {"type": "COPY_CODE", "text": "Copy code", "example": "PONGAL20"}]},
    ], "named", None),
    ("visit_reminder", "en", "APPROVED", "UTILITY", [
        {"type": "HEADER", "format": "TEXT", "text": "Reminder for {{1}}", "example": {"header_text": ["Priya"]}},
        body_c("Your {{1}} is on {{2}}. Reply to change it.", ["visit", "21 Dec"]),
    ], "positional", None),
    ("old_rejected", "en", "REJECTED", "UTILITY", [body_c("Old text {{1}}", ["x"])], "positional", "INVALID_FORMAT"),
    ("paused_promo", "en", "PAUSED", "MARKETING", [body_c("Big sale!")], "positional", None),
    ("login_code", "en", "APPROVED", "AUTHENTICATION", [body_c("{{1}} is your code.", ["123456"])], "positional", None),
    ("map_header", "en", "APPROVED", "UTILITY", [{"type": "HEADER", "format": "LOCATION"},
                                                 body_c("Our shop is here.")], "positional", None),
]


async def seed_templates(db, waba: str, at: datetime) -> None:
    await db.execute(delete(WhatsAppTemplateStatus).where(WhatsAppTemplateStatus.business_account_id == waba))
    for name, lang, status, cat, comps, fmt, reason in TEMPLATES:
        body = next((c["text"] for c in comps if c["type"] == "BODY"), "")
        db.add(WhatsAppTemplateStatus(business_account_id=waba, name=name, language=lang, status=status,
                                      category=cat, body=body, buttons=[], components=comps, parameter_format=fmt,
                                      rejected_reason=reason, meta_template_id=f"{abs(hash(name)) % 10**9}",
                                      synced_at=at))
    db.add(WhatsAppTemplateStatus(business_account_id=waba, name=SYNC_MARKER, language="*", status="SYNCED",
                                  synced_at=at))


# ================================================================ the world


INDUSTRIES = (
    ("retail", "retail_showroom", "Kanchi Silks"),
    ("realty", "real_estate", "Chennai Homes"),
    ("edu", "education", "Bright Future Academy"),
    ("soft", "software_services", "Qode Studio"),
    ("salon", "appointment_services", "Glow Salon"),
    ("gym", "memberships", "Iron Gym"),
)


class World:
    async def setup(self):
        s = uuid.uuid4().hex[:8]
        self.s = s
        self.agents: dict[str, Agent] = {}
        self.waba: dict[str, str] = {}
        async with async_session_factory() as db:
            self.acc = Account(name=f"P5 owner {s}", slug=f"p5-{s}", platform="standalone")
            self.acc_other = Account(name=f"P5 other {s}", slug=f"p5o-{s}", platform="standalone")
            db.add_all([self.acc, self.acc_other])
            await db.flush()
            self.owner = AdminUser(email=f"owner5-{s}@example.test", hashed_password="x", full_name="Lakshmi (owner)",
                                   account_id=self.acc.id, role="tenant_admin", is_active=True)
            self.stranger = AdminUser(email=f"other5-{s}@example.test", hashed_password="x", full_name="Other owner",
                                      account_id=self.acc_other.id, role="tenant_admin", is_active=True)
            db.add_all([self.owner, self.stranger])
            for key, preset, name in INDUSTRIES:
                agent = Agent(account_id=self.acc.id, type="sales", name=name, slug=f"{key}-{s}", is_active=True)
                db.add(agent)
                self.agents[key] = agent
            self.other = Agent(account_id=self.acc_other.id, type="sales", name="Other Silks", slug=f"o5-{s}",
                               is_active=True)
            db.add(self.other)
            await db.flush()
            for key, preset, name in INDUSTRIES + (("other", "retail_showroom", "Other Silks"),):
                agent = self.agents.get(key, self.other)
                cfg = load_preset(preset).model_dump(mode="json")
                cfg["business"] = {"name": name, "category": preset.replace("_", " "), "address": "12 Main Road"}
                cfg["welcome_message"] = "Vanakkam{customer_name_comma}! Welcome to {business_name}."
                # Quiet hours off and a generous daily limit, except where a
                # test is about them: time-of-day must not make a test flaky.
                cfg["automation"] = {"quiet_start": "00:00", "quiet_end": "00:00", "daily_limit": 10}
                db.add(SalesSettings(agent_id=agent.id, config=cfg))
                waba = f"waba-{key}-{s}"
                self.waba[key] = waba
                row = ChannelSetting(agent_id=agent.id, channel="whatsapp", config={}, is_enabled=True)
                apply_update(row, is_enabled=True, values={"phone_number_id": f"pid-{key}-{s}",
                                                           "business_account_id": waba,
                                                           "display_number": "+91 98765 43210",
                                                           "access_token": "EAA-test-only"})
                db.add(row)
                await seed_templates(db, waba, now())
            await db.commit()
        from redis.asyncio import Redis

        from app.main import app
        self.app = app
        self.redis = Redis.from_url(get_settings().REDIS_URL, decode_responses=True)
        await self.redis.ping()
        self.sender = RecordingSender()

    async def teardown(self):
        async with async_session_factory() as db:
            agent_ids = [a.id for a in self.agents.values()] + [self.other.id]
            await db.execute(delete(SalesCampaignTouch).where(SalesCampaignTouch.agent_id.in_(agent_ids)))
            await db.execute(delete(WhatsAppTemplateStatus).where(
                WhatsAppTemplateStatus.business_account_id.in_(list(self.waba.values()))))
            for acc in (self.acc, self.acc_other):
                await db.execute(delete(Account).where(Account.id == acc.id))
            await db.execute(delete(AdminUser).where(AdminUser.id.in_([self.owner.id, self.stranger.id])))
            await db.commit()
        await self.redis.aclose()
        ai_mod.set_llm(None)
        self.app.dependency_overrides.clear()

    def http(self, user=None, role="tenant_admin"):
        u = user or self.owner
        who = SimpleNamespace(id=u.id, role=role, account_id=u.account_id, email=u.email, full_name=u.full_name)
        self.app.dependency_overrides[get_current_user] = lambda: who
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://t")

    def r(self, key="retail") -> str:
        agent = self.other if key == "other" else self.agents[key]
        return f"/api/v1/agents/{agent.id}/sales"

    async def cfg_patch(self, key: str, **automation_values):
        agent = self.other if key == "other" else self.agents[key]
        async with async_session_factory() as db:
            row = await db.get(SalesSettings, agent.id)
            cfg = dict(row.config)
            cfg["automation"] = {**cfg.get("automation", {}), **automation_values}
            row.config = cfg
            await db.commit()


def value_for(wa_id: str, *, text=None, button=None, quick=None, name="Priya", message_id=None,
              context_id=None) -> dict:
    msg: dict = {"from": wa_id, "id": message_id or f"wamid.A{uuid.uuid4().hex}",
                 "timestamp": str(int(now().timestamp()))}
    if quick:
        msg["type"] = "button"
        msg["button"] = {"payload": quick[0], "text": quick[1]}
    elif button:
        msg["type"] = "interactive"
        msg["interactive"] = {"type": "button_reply", "button_reply": {"id": button[0], "title": button[1]}}
    else:
        msg["type"] = "text"
        msg["text"] = {"body": text}
    if context_id:
        msg["context"] = {"from": "simulator", "id": context_id}
    return {"messaging_product": "whatsapp", "metadata": {"phone_number_id": "simulator"},
            "contacts": [{"wa_id": wa_id, "profile": {"name": name}}], "messages": [msg]}


class Chat:
    """One customer talking to one business, through the real pipeline."""

    def __init__(self, w: World, key: str, customer: str, name="Priya", simulated=True):
        self.w, self.name, self.simulated = w, name, simulated
        self.agent = w.other if key == "other" else w.agents[key]
        self.key = key
        self.wa_id = f"sim-{customer}" if simulated else f"9198{customer.zfill(8)}"
        self.sender = w.sender
        self.conversation_id = None

    async def send(self, text=None, *, button=None, quick=None, llm=None, context_id=None):
        async with async_session_factory() as db:
            res = await ingest_change(db, agent_id=self.agent.id, phone_number_id="simulator",
                                      value=value_for(self.wa_id, text=text, button=button, quick=quick,
                                                      name=self.name, context_id=context_id),
                                      simulated=self.simulated, now=now())
            await db.commit()
        if res.conversation_ids:
            self.conversation_id = next(iter(res.conversation_ids))
        return await process_conversation(async_session_factory, self.conversation_id, sender=self.sender,
                                          redis=self.w.redis, llm=llm or ScriptLLM(plain("Thank you! Happy to help.")))

    async def conv(self) -> SalesConversation:
        async with async_session_factory() as db:
            return await db.get(SalesConversation, self.conversation_id)

    async def contact(self) -> SalesContact:
        async with async_session_factory() as db:
            c = await db.get(SalesConversation, self.conversation_id)
            return await db.get(SalesContact, c.contact_id)

    async def lead(self) -> SalesLead | None:
        async with async_session_factory() as db:
            c = await db.get(SalesConversation, self.conversation_id)
            return await db.get(SalesLead, c.lead_id) if c.lead_id else None

    async def out(self):
        async with async_session_factory() as db:
            return (await db.execute(select(SalesMessage).where(
                SalesMessage.conversation_id == self.conversation_id, SalesMessage.direction == "out")
                .order_by(SalesMessage.created_at, SalesMessage.id))).scalars().all()

    async def followups(self):
        async with async_session_factory() as db:
            return (await db.execute(select(SalesFollowup).where(
                SalesFollowup.conversation_id == self.conversation_id)
                .order_by(SalesFollowup.created_at, SalesFollowup.attempt))).scalars().all()

    async def age(self, hours: float):
        """Move this chat's clock back, as if `hours` had passed since its last messages."""
        d = timedelta(hours=hours)
        async with async_session_factory() as db:
            c = await db.get(SalesConversation, self.conversation_id)
            c.last_inbound_at = c.last_inbound_at - d if c.last_inbound_at else None
            c.last_outbound_at = c.last_outbound_at - d if c.last_outbound_at else None
            c.last_processed_inbound_at = c.last_processed_inbound_at - d if c.last_processed_inbound_at else None
            if c.lead_id:
                lead = await db.get(SalesLead, c.lead_id)
                lead.stage_changed_at = lead.stage_changed_at - d
            await db.execute(update(SalesMessage).where(SalesMessage.conversation_id == c.id).values(
                created_at=SalesMessage.created_at - d, sent_at=SalesMessage.sent_at - d))
            await db.execute(update(SalesFollowup).where(SalesFollowup.conversation_id == c.id).values(
                created_at=SalesFollowup.created_at - d, due_at=SalesFollowup.due_at - d))
            await db.execute(update(SalesFollowup).where(SalesFollowup.conversation_id == c.id,
                                                         SalesFollowup.sent_at.is_not(None)).values(
                sent_at=SalesFollowup.sent_at - d))
            await db.commit()

    async def set_consent(self, granted: bool):
        async with async_session_factory() as db:
            c = await db.get(SalesConversation, self.conversation_id)
            contact = await db.get(SalesContact, c.contact_id)
            from app.services.sales import consent
            if granted:
                consent.grant(db, contact, source="owner_recorded", scope="Offers", evidence="Signed the form (test)",
                              now=now(), by_name="test")
            else:
                consent.revoke(db, contact, source="owner_revoked", reason="test", now=now())
            await db.commit()


async def run_clock(w: World, at: datetime | None = None, chats=()):
    """One scheduler minute, then the worker sends what was queued."""
    at = at or now()
    result = await followups.run(async_session_factory, now=at)
    result.update({f"b_{k}": v for k, v in (await broadcasts.dispatch(async_session_factory, now=at)).items()})
    for chat in chats:
        await deliver_conversation(async_session_factory, chat.conversation_id, sender=w.sender, now=at)
    async with async_session_factory() as db:
        await automation.reconcile(db, at)
        await db.commit()
    return result


async def mapping_for(w: World, key: str, name: str, body: dict) -> dict:
    async with w.http() as http:
        resp = await http.put(f"{w.r(key)}/templates/mapping", json={"name": name, "language": "en", **body})
    return resp


async def map_standard(w: World, key: str) -> dict:
    """The mappings most tests use: checking_in (utility) and visit_reminder."""
    ids = {}
    resp = await mapping_for(w, key, "checking_in", {
        "variables": {"body.1": {"source": "customer.name", "fallback": "there"},
                      "body.2": {"source": "lead.stage", "fallback": "your enquiry"},
                      "body.3": {"source": "business.name"}},
        "button_actions": {"0": {"type": "ask_ai"}, "1": {"type": "request_human"},
                           "2": {"type": "stop_promotions"}}})
    ids["checking_in"] = resp.json()["mapping"]["id"]
    return ids


async def preview_bc(w: World, key: str, broadcast_id: str) -> dict:
    async with w.http() as http:
        return (await http.post(f"{w.r(key)}/broadcasts/{broadcast_id}/preview")).json()


def yes(pv: dict, **kw) -> dict:
    """The owner's confirmation of exactly this preview."""
    return {"confirm": True, "preview_token": pv["preview_token"], "expected_recipients": pv["eligible"], **kw}


async def patch_lead(w: World, key: str, chat, **body):
    lead = await chat.lead()
    async with w.http() as http:
        return await http.patch(f"{w.r(key)}/leads/{lead.id}", json=body)


async def make_rule(w: World, key: str, **kw) -> dict:
    body = {"name": "Silence follow-up", "enabled": True, "trigger": "no_reply", "delay_minutes": 60,
            "purpose": "service", "max_attempts": 1, "quiet_start": "00:00", "quiet_end": "00:00", **kw}
    async with w.http() as http:
        resp = await http.post(f"{w.r(key)}/followup-rules", json=body)
    return resp


# ================================================================ 1. templates from Meta


async def test_sync_and_status(w: World):
    print("\n1. Template sync, statuses, refusals")
    meta_list = {"data": [
        {"id": "111", "name": "checking_in", "language": "en", "status": "APPROVED", "category": "UTILITY",
         "parameter_format": "POSITIONAL", "components": TEMPLATES[0][4]},
        {"id": "222", "name": "festive_offer", "language": "en", "status": "APPROVED", "category": "MARKETING",
         "parameter_format": "NAMED", "components": TEMPLATES[1][4]},
        {"id": "333", "name": "old_rejected", "language": "en", "status": "REJECTED", "category": "UTILITY",
         "rejected_reason": "INVALID_FORMAT", "components": TEMPLATES[3][4]},
    ]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "a sync must only read from Meta"
        return httpx.Response(200, json=meta_list)

    waba = f"waba-sync-{w.s}"
    async with async_session_factory() as db:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rep = await whatsapp_approvals.sync(db, business_account_id=waba, access_token="t", api_version="v21.0",
                                                client=client)
        rows = (await db.execute(select(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == waba))).scalars().all()
    by = {r.name: r for r in rows}
    check("a sync reads only (GET), and keeps every template plus a 'synced' marker",
          rep.templates == 3 and rep.approved == 2 and SYNC_MARKER in by, (rep, list(by)))
    fo = by["festive_offer"]
    check("Meta's full parts are kept: header, body, footer, every button type, and named parameters",
          fo.parameter_format == "named" and any(c["type"] == "HEADER" for c in fo.components)
          and len(next(c for c in fo.components if c["type"] == "BUTTONS")["buttons"]) == 4, fo.components)
    parsed = templates.parse(fo)
    keys = [s.key for s in parsed.slots]
    check("the blanks are found: media header, named body blanks, URL and coupon buttons",
          keys == ["header.media", "body.first_name", "body.offer", "body.shop", "body.ends", "button.2", "button.3"],
          keys)
    check("Meta's example values are read for the preview",
          next(s for s in parsed.slots if s.key == "body.offer").example == "20% off")
    # Webhook: Meta pauses a template.
    async with async_session_factory() as db:
        msg = await whatsapp_approvals.apply_webhook_change(db, waba, "message_template_status_update", {
            "event": "PAUSED", "message_template_name": "checking_in", "message_template_language": "en",
            "message_template_id": 111, "reason": "LOW_QUALITY"})
        row = (await db.execute(select(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == waba, WhatsAppTemplateStatus.name == "checking_in"))).scalar_one()
        await db.execute(delete(WhatsAppTemplateStatus).where(WhatsAppTemplateStatus.business_account_id == waba))
        await db.commit()
    check("Meta's status webhook pauses the template here too", row.status == "PAUSED", msg)
    check("a paused template is refused, with Meta's status in the reason",
          templates.problems(row, None)[0][0] == "not_approved" and "PAUSED" in templates.problems(row, None)[0][1])

    async with w.http() as http:
        listing = (await http.get(f"{w.r()}/templates")).json()
    t = {x["name"]: x for x in listing["templates"]}
    check("the business sees its own account's templates, with the note that saved messages are different",
          set(t) == {n for n, *_ in TEMPLATES} and "saved message is different" in listing["note"], list(t))
    check("rejected: refused with Meta's reason", t["old_rejected"]["problems"][0]["code"] == "not_approved"
          and "INVALID_FORMAT" in t["old_rejected"]["problems"][0]["message"])
    check("paused: refused", t["paused_promo"]["problems"][0]["code"] == "not_approved")
    check("one-time-passcode templates are never used by Sales",
          any(p["code"] == "authentication" for p in t["login_code"]["problems"]))
    check("a part we cannot fill (a location header) is refused, saying which part",
          any(p["code"] == "unsupported" and "location" in p["message"] for p in t["map_header"]["problems"]))
    check("an approved template with no mapping yet is not 'usable', and its blanks are listed",
          not t["checking_in"]["usable"] and t["checking_in"]["unmapped"] == ["body.1", "body.2", "body.3"])
    check("the sources offered include the business's own lead details (no industry list)",
          any(s["value"].startswith("lead.") for s in listing["sources"])
          and {"customer.name", "business.name", "campaign.name"} <= {s["value"] for s in listing["sources"]})


# ================================================================ 2. mapping and filling


async def test_mapping_and_fill(w: World):
    print("\n2. Variable mapping, filling, the wire")
    r = await mapping_for(w, "retail", "checking_in", {"variables": {"body.9": {"source": "customer.name"}}})
    check("a blank the template does not have is refused", r.status_code == 422 and "body.9" in r.text, r.text)
    r = await mapping_for(w, "retail", "checking_in", {"variables": {"body.1": {"source": "lead.no_such_field"}}})
    check("a source that is not this business's is refused", r.status_code == 422, r.text)
    r = await mapping_for(w, "retail", "checking_in", {"variables": {"body.1": {"source": "fixed", "value": "  "}}})
    check("an empty fixed value is refused", r.status_code == 422, r.text)
    r = await mapping_for(w, "retail", "checking_in", {"button_actions": {"0": {"type": "launch_rockets"}}})
    check("an unknown button action is refused", r.status_code == 422, r.text)
    r = await mapping_for(w, "retail", "festive_offer", {"variables": {
        "header.media": {"source": "media", "media_id": str(uuid.uuid4())}}})
    check("a media header must use one of this business's own files", r.status_code == 422, r.text)
    w.ids = await map_standard(w, "retail")
    async with w.http() as http:
        photo = (await http.post(f"{w.r()}/media", files={"file": ("pongal.jpg", JPG, "image/jpeg")})).json()
    w.photo = photo
    retail_cfg_fields = [f.key for f in load_preset("retail_showroom").lead_fields]
    r = await mapping_for(w, "retail", "festive_offer", {
        "variables": {"header.media": {"source": "media", "media_id": photo["id"]},
                      "body.first_name": {"source": "customer.name", "fallback": "friend"},
                      "body.offer": {"source": "fixed", "value": "20% off\nall silk"},
                      "body.shop": {"source": "business.name"},
                      "body.ends": {"source": "campaign.ends_on", "fallback": "this Sunday"},
                      "button.2": {"source": "fixed", "value": "pongal sale"},
                      "button.3": {"source": "fixed", "value": "PONGAL20"}},
        "button_actions": {"0": {"type": "ask_ai"}, "1": {"type": "opt_in_marketing"}}})
    check("a full mapping saves, and the template is now usable", r.status_code == 200 and r.json()["usable"], r.text)
    w.ids["festive_offer"] = r.json()["mapping"]["id"]
    r2 = await mapping_for(w, "retail", "visit_reminder", {"variables": {
        "header.1": {"source": "customer.name"},
        "body.1": {"source": "fixed", "value": "showroom visit"},
        "body.2": {"source": f"lead.{retail_cfg_fields[0]}"}}})
    w.ids["visit_reminder"] = r2.json()["mapping"]["id"]

    async with async_session_factory() as db:
        agent = (await db.execute(select(Agent).where(Agent.id == w.agents["retail"].id))).scalar_one()
        row = await templates.meta_row(db, agent, "festive_offer", "en")
        mapping = await templates.get_mapping(db, agent.id, w.ids["festive_offer"])
        cfg = load_preset("retail_showroom")
        cfg.business.name = "Kanchi Silks"
        filled = templates.fill(row, mapping, templates.Context(cfg=cfg, contact=SalesContact(
            wa_id="sim-1", profile_name="Priya")))
        comps = filled.wire["template"]["components"]
        named = next(c for c in comps if c["type"] == "body")["parameters"]
        check("named blanks carry their names, in Meta's send format",
              {p["parameter_name"] for p in named} == {"first_name", "offer", "shop", "ends"})
        check("a value with a line break is cleaned (Meta refuses new lines in a blank)",
              next(p for p in named if p["parameter_name"] == "offer")["text"] == "20% off all silk")
        check("a missing value uses the owner's fallback ('this Sunday')", "till this Sunday" in filled.text,
              filled.text)
        header = next(c for c in comps if c["type"] == "header")["parameters"][0]
        check("the image header points at the business's own file (uploaded at send time)",
              header == {"type": "image", "image": {"media_ref": photo["id"]}}, header)
        url = next(c for c in comps if c.get("sub_type") == "url")
        check("the URL button's blank is URL-encoded", url["parameters"][0]["text"] == "pongal%20sale", url)
        coupon = next(c for c in comps if c.get("sub_type") == "copy_code")
        check("the coupon button gets its code", coupon["parameters"][0] == {"type": "coupon_code",
                                                                             "coupon_code": "PONGAL20"})
        quick = [c for c in comps if c.get("sub_type") == "quick_reply"]
        payload = quick[0]["parameters"][0]["payload"]
        check("each quick-reply button carries which business template and which button it is",
              templates.parse_button_payload(payload) == (uuid.UUID(w.ids["festive_offer"]), 0), payload)
        m2 = await templates.get_mapping(db, agent.id, w.ids["checking_in"])
        r_ci = await templates.meta_row(db, agent, "checking_in", "en")
        m2.variables = {**m2.variables, "body.1": {"source": "customer.name"}}
        try:
            templates.fill(r_ci, m2, templates.Context(cfg=cfg, contact=SalesContact(wa_id="sim-2", profile_name="")))
            refused = None
        except templates.TemplateError as exc:
            refused = exc
        check("a blank with no value and no fallback is refused, naming the blank (never 'Hello ,')",
              refused is not None and refused.code == "missing_value" and "body.1" in str(refused), refused)
        await db.rollback()


# ================================================================ 3. inbox


async def test_inbox_templates(w: World):
    print("\n3. Inbox: templates when the window is closed")
    chat = Chat(w, "retail", "3001", name="Divya")
    await chat.send("Do you have kanjivaram sarees?")
    await chat.age(30)  # the 24-hour window has closed
    base = w.r()
    async with w.http() as http:
        txt = await http.post(f"{base}/inbox/{chat.conversation_id}/messages",
                              json={"kind": "text", "text": "Hi Divya", "client_id": "p5-text-1"})
        check("a free-text reply is refused once the window is closed, pointing to templates",
              txt.status_code == 409 and "template" in txt.text.lower(), txt.text[:200])
        info = (await http.get(f"{base}/conversations/{chat.conversation_id}/automation")).json()
        names = {t["name"]: t for t in info["templates"]}
        check("the inbox knows the window is closed and lists the templates that can go now",
              info["window_open"] is False and "checking_in" in names, info)
        check("the marketing template is listed as not allowed for a customer who has not agreed to offers",
              names["festive_offer"]["allowed"] is False and info["consent"]["label"] == "No marketing consent")
        resp = await http.post(f"{base}/conversations/{chat.conversation_id}/send-template",
                               json={"template_id": w.ids["festive_offer"], "client_id": "p5-tpl-1"})
        check("sending a MARKETING template without consent is refused", resp.status_code == 409
              and resp.json()["detail"]["code"] == "no_marketing_consent", resp.text[:200])
        resp = await http.post(f"{base}/conversations/{chat.conversation_id}/send-template",
                               json={"template_id": w.ids["checking_in"], "client_id": "p5-tpl-2"})
        body = resp.json()
        check("a utility template goes, window closed or not, and sending by hand takes the chat over",
              resp.status_code == 200 and body["took_over"] and "Hi Divya" in body["text"], resp.text[:300])
        again = await http.post(f"{base}/conversations/{chat.conversation_id}/send-template",
                                json={"template_id": w.ids["checking_in"], "client_id": "p5-tpl-2"})
        check("a double click is one message", again.json()["message_id"] == body["message_id"])
    await deliver_conversation(async_session_factory, chat.conversation_id, sender=w.sender)
    msg = next(m for m in await chat.out() if str(m.id) == body["message_id"])
    wire = msg.payload["wire"]
    check("the worker sends it outside the window, as a template, by the owner",
          msg.status == "sent" and wire["type"] == "template" and msg.sender == "human", (msg.status, msg.error))
    async with w.http() as http:
        await http.post(f"{base}/inbox/{chat.conversation_id}/resume")
    await chat.send("STOP")
    async with w.http() as http:
        resp = await http.post(f"{base}/conversations/{chat.conversation_id}/send-template",
                               json={"template_id": w.ids["checking_in"], "client_id": "p5-tpl-3"})
    check("nothing is sent to a customer who said STOP", resp.status_code == 409
          and resp.json()["detail"]["code"] == "opted_out", resp.text[:200])


# ================================================================ 4. consent


async def test_consent(w: World):
    print("\n4. Marketing consent")
    chat = Chat(w, "retail", "4001", name="Karthik")
    await chat.send("What is the price of the blue saree?")
    c = await chat.contact()
    check("an enquiry is NOT consent to promotions", c.marketing_opt_in_at is None)
    async with w.http() as http:
        bad = await http.post(f"{w.r()}/contacts/{c.id}/consent", json={"action": "grant", "evidence": "yes"})
        check("the owner recording consent must say where and how it was given", bad.status_code == 422, bad.text)
        ok = await http.post(f"{w.r()}/contacts/{c.id}/consent", json={
            "action": "grant", "evidence": "Signed the offers form at the counter on 12 Dec"})
        check("with evidence, it is recorded", ok.status_code == 200 and ok.json()["marketing"]
              and ok.json()["history"][-1]["source"] == "owner_recorded" and ok.json()["history"][-1]["by"])
    async with w.http(role="viewer") as http:
        viewer = await http.post(f"{w.r()}/contacts/{c.id}/consent", json={"action": "revoke"})
    check("only a role that manages the business can change consent", viewer.status_code == 403, viewer.status_code)
    await chat.send("STOP")
    c = await chat.contact()
    async with async_session_factory() as db:
        evs = (await db.execute(select(SalesConsentEvent).where(SalesConsentEvent.contact_id == c.id)
                                .order_by(SalesConsentEvent.at))).scalars().all()
    check("STOP removes consent and is recorded with its time and how it came",
          c.opted_out_at is not None and c.marketing_opt_in_at is None and evs[-1].source == "customer_stop"
          and evs[-1].status == "revoked", [(e.status, e.source) for e in evs])
    async with w.http() as http:
        refused = await http.post(f"{w.r()}/contacts/{c.id}/consent", json={
            "action": "grant", "evidence": "They said yes on the phone today"})
    check("the owner cannot override a STOP: only the customer can", refused.status_code == 409, refused.text)
    await chat.send("START")
    c = await chat.contact()
    check("START after a STOP, with consent before it: a resubscription, recorded",
          c.opted_out_at is None and c.marketing_opt_in_at is not None and c.marketing_opt_in_source == "resubscribed with START",
          c.marketing_opt_in_source)
    # Someone who never agreed: START lifts STOP but grants nothing.
    chat2 = Chat(w, "retail", "4002", name="Selvi")
    await chat2.send("Hello")
    await chat2.send("STOP")
    await chat2.send("START")
    c2 = await chat2.contact()
    check("START from someone who never agreed to offers lifts the STOP but gives no marketing consent",
          c2.opted_out_at is None and c2.marketing_opt_in_at is None)
    # The same person, two businesses: isolated.
    other_biz = Chat(w, "gym", "4001", name="Karthik")
    await other_biz.send("Hi, gym timings?")
    await other_biz.set_consent(True)
    await chat.send("STOP")
    c_gym = await other_biz.contact()
    check("one business's STOP never touches the same number at another business",
          c_gym.opted_out_at is None and c_gym.marketing_opt_in_at is not None)
    async with async_session_factory() as db:
        before = (await db.execute(select(func.count()).select_from(SalesConsentEvent).where(
            SalesConsentEvent.contact_id == c.id))).scalar_one()
    check("history is kept in full, every yes and no (append-only)", before >= 4, before)
    w.c_selvi = chat2


# ================================================================ 5. follow-ups


async def test_followups(w: World):
    print("\n5. Follow-up rules: create, plan, open and closed windows")
    async with w.http() as http:
        saved = (await http.post(f"{w.r()}/saved-messages", json={
            "name": "Gentle nudge", "body": "Hi {customer_name}, any questions about the saree? Happy to help."})).json()
    w.saved = saved
    bad = await make_rule(w, "retail", delay_minutes=5)
    check("a silence follow-up sooner than 30 minutes is refused", bad.status_code == 422, bad.text)
    bad = await make_rule(w, "retail", template_id=w.ids["festive_offer"])
    check("a MARKETING template on a rule not marked as a promotion is refused, with why",
          bad.status_code == 422 and "MARKETING" in bad.text, bad.text)
    bad = await make_rule(w, "retail")
    check("a rule needs something to send", bad.status_code == 422, bad.text)
    bad = await make_rule(w, "retail", trigger="stage_stuck", saved_message_id=saved["id"])
    check("a stuck-in-stage rule needs its stages", bad.status_code == 422, bad.text)
    bad = await make_rule(w, "retail", trigger="date_approaching", saved_message_id=saved["id"], date_field="nope")
    check("a date rule needs one of the business's date details", bad.status_code == 422, bad.text)
    resp = await make_rule(w, "retail", saved_message_id=saved["id"], template_id=w.ids["checking_in"], max_attempts=2,
                           delay_minutes=60)
    check("a valid rule saves", resp.status_code == 201, resp.text)
    w.rule_silence = resp.json()

    # Open window: the saved message.
    a = Chat(w, "retail", "5001", name="Priya")
    await a.send("Hi, do you have silk sarees under 5000?")
    async with async_session_factory() as db:
        planned = await followups.plan(db, now())
        await db.commit()
    fus = await a.followups()
    check("the follow-up is written down when the silence starts, due an hour after our last message",
          len(fus) == 1 and fus[0].status == "scheduled" and fus[0].attempt == 1, [(f.status, f.attempt) for f in fus])
    async with async_session_factory() as db:
        again = await followups.plan(db, now())
        await db.commit()
    check("planning again writes nothing new (one key per follow-up)", len(await a.followups()) == 1, again)
    t0 = now()
    res = await run_clock(w, at=t0 + 2 * HOUR, chats=[a])
    fu = (await a.followups())[0]
    out = await a.out()
    sent = next(m for m in out if m.id == fu.message_id)
    check("inside the 24-hour window, the saved message is sent", fu.status == "sent" and fu.kind == "saved"
          and sent.status == "sent" and "Happy to help" in (sent.body or ""), (fu.status, fu.kind, res))
    check("it is an automatic message (withdrawable by a takeover), linked to its rule",
          sent.sender == "rule" and sent.payload["automation"]["rule_id"] == w.rule_silence["id"])
    # Second attempt: closed window, template.
    await _plan_once(t0 + 32 * HOUR)
    fus = await a.followups()
    check("still no reply: attempt 2 is planned (the rule allows 2)", len(fus) == 2 and fus[1].attempt == 2,
          [(f.attempt, f.status) for f in fus])
    await run_clock(w, at=t0 + 33 * HOUR, chats=[a])
    fus = await a.followups()
    msg = next(m for m in await a.out() if m.id == fus[1].message_id)
    check("outside the window, the approved template is sent instead", fus[1].status == "sent"
          and fus[1].kind == "template" and msg.payload["wire"]["type"] == "template", (fus[1].status, fus[1].reason))
    await _plan_once(t0 + 70 * HOUR)
    check("after the last attempt, nothing more is planned", len(await a.followups()) == 2)
    w.c_priya = a

    # Closed window with no template: skipped with the reason.
    resp = await make_rule(w, "realty", name="Saved only", saved_message_id=None, template_id=None)
    async with w.http() as http:
        s2 = (await http.post(f"{w.r('realty')}/saved-messages", json={"name": "Nudge", "body": "Any questions?"})).json()
    resp = await make_rule(w, "realty", name="Saved only", saved_message_id=s2["id"])
    b = Chat(w, "realty", "5002", name="Karthik")
    await b.send("2BHK in Velachery?")
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    await run_clock(w, at=now() + 30 * HOUR, chats=[b])
    fu = (await b.followups())[0]
    check("window closed and no template: skipped, saying exactly that", fu.status == "skipped"
          and fu.reason_code == "window_closed_no_template" and "24 hours" in fu.reason, (fu.status, fu.reason))

    async with w.http() as http:
        listing = (await http.get(f"{w.r()}/followups", params={"status": "sent"})).json()["followups"]
        skipped = (await http.get(f"{w.r('realty')}/followups", params={"status": "skipped"})).json()["followups"]
    check("the owner's lists: sent ones with their rule and customer; skipped ones with the reason",
          any(f["customer"] == "Priya" and f["rule"] == "Silence follow-up" for f in listing)
          and skipped and skipped[0]["reason"], (len(listing), skipped[:1]))
    async with w.http() as http:
        d = await http.delete(f"{w.r()}/followup-rules/{w.rule_silence['id']}")
    check("a rule with history cannot be deleted (switch it off instead)", d.status_code == 409, d.text)


# ================================================================ 6. replies cancel


async def test_reply_cancels(w: World):
    print("\n6. A reply cancels waiting follow-ups")
    a = Chat(w, "retail", "6001", name="Meena")
    await a.send("Need a wedding saree")
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    await asyncio.sleep(1.1)  # WhatsApp stamps messages to the second
    await a.send("Actually, what colours do you have?")
    fu = (await a.followups())[0]
    check("the customer replied: the waiting follow-up is cancelled, with the reason",
          fu.status == "cancelled" and fu.reason_code == "customer_replied", (fu.status, fu.reason_code))
    # Queued but not yet sent, then a reply arrives.
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    await followups.dispatch(async_session_factory, now=now() + 2 * HOUR)
    fu = [f for f in await a.followups() if f.status == "claimed"][0]
    await asyncio.sleep(1.1)
    await a.send("Hello? Are you there?")
    async with async_session_factory() as db:
        msg = await db.get(SalesMessage, fu.message_id)
        fu2 = await db.get(SalesFollowup, fu.id)
    check("a follow-up already queued is withdrawn when the customer writes first",
          msg.status == "cancelled" and fu2.status == "cancelled" and fu2.reason_code == "customer_replied",
          (msg.status, fu2.status))
    # STOP is not a reply: the reason says STOP, and it is not counted as an answer.
    b = Chat(w, "retail", "6002", name="Sundari")
    await b.send("Price of the green saree?")
    await _plan_once()
    await asyncio.sleep(1.1)
    await b.send("STOP")
    fu = (await b.followups())[0]
    check("a STOP cancels waiting follow-ups with the reason 'the customer sent STOP', not 'replied'",
          fu.status == "cancelled" and fu.reason_code == "opted_out" and fu.replied_at is None,
          (fu.status, fu.reason_code))


# ================================================================ 7. takeover


async def test_takeover(w: World):
    print("\n7. Takeover suppresses; resuming the AI does not restart promotions")
    async with w.http() as http:
        sv = (await http.post(f"{w.r('edu')}/saved-messages", json={"name": "Admissions", "body": "Admissions open!"})).json()
    promo = await make_rule(w, "edu", name="Promo", purpose="marketing", saved_message_id=sv["id"])
    service = await make_rule(w, "edu", name="Nudge", saved_message_id=sv["id"])
    check("both rules save", promo.status_code == 201 and service.status_code == 201, (promo.text, service.text))
    a = Chat(w, "edu", "7001", name="Anitha")
    await a.send("Is there a Class 11 science batch?")
    await a.set_consent(True)
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    fus = await a.followups()
    check("a promotion and a service follow-up are both planned for a consenting customer", len(fus) == 2, len(fus))
    async with w.http() as http:
        t = await http.post(f"{w.r('edu')}/inbox/{a.conversation_id}/takeover")
    fus = await a.followups()
    conv = await a.conv()
    check("taking over cancels every waiting follow-up, saying a person took over",
          t.status_code == 200 and all(f.status == "cancelled" and f.reason_code == "owner_took_over" for f in fus),
          [(f.status, f.reason_code) for f in fus])
    check("and pauses promotions for this customer", conv.promotions_paused_at is not None)
    async with w.http() as http:
        await http.post(f"{w.r('edu')}/inbox/{a.conversation_id}/resume")
    await asyncio.sleep(1.1)  # WhatsApp stamps messages to the second
    await a.send("Ok, and the fees?")
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    new = [f for f in await a.followups() if f.status == "scheduled"]
    rules = {str(f.rule_id) for f in new}
    check("after the AI resumes, a new service follow-up may be planned, but no promotion",
          service.json()["id"] in rules and promo.json()["id"] not in rules, rules)
    async with w.http() as http:
        r = await http.post(f"{w.r('edu')}/conversations/{a.conversation_id}/promotions/resume")
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    rules = {str(f.rule_id) for f in await a.followups() if f.status == "scheduled"}
    check("only a person turning promotions back on lets them plan again", r.status_code == 200
          and promo.json()["id"] in rules, rules)


# ================================================================ 8. campaigns, offers, dates, quiet hours


async def test_campaigns_dates_quiet(w: World):
    print("\n8. Ended campaigns and offers; dates; quiet hours")
    base = w.r("salon")
    async with w.http() as http:
        offer = (await http.post(f"{base}/offers", json={"name": "Bridal 15%", "discount_type": "percent",
                                                          "value": "15", "applies_to": {"all": True}})).json()
        camp = (await http.post(f"{base}/campaigns", json={
            "name": "Bridal season", "code": "BRDL5", "objective": "promote_offer", "source": "instagram_ad",
            "starts_at": (now() - DAY).isoformat(), "ends_at": (now() + 2 * DAY).isoformat(),
            "prefilled_message": "Hi, I saw the bridal offer", "offer_ids": [offer["id"]]})).json()
        sv = (await http.post(f"{base}/saved-messages", json={"name": "Ending", "body": "The bridal offer ends soon!"})).json()
    r = await make_rule(w, "salon", name="Offer ending", trigger="offer_expiring", delay_minutes=24 * 60,
                        saved_message_id=sv["id"], purpose="service")
    check("an 'offer ending' reminder must be marked as a promotion", r.status_code == 422, r.text)
    r = await make_rule(w, "salon", name="Offer ending", trigger="offer_expiring", delay_minutes=24 * 60,
                        saved_message_id=sv["id"], purpose="marketing")
    check("as a promotion, it saves", r.status_code == 201, r.text)
    a = Chat(w, "salon", "8001", name="Revathi")
    await a.send("Hi, I saw the bridal offer (BRDL5)")
    await a.set_consent(True)
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    fu = (await a.followups())[0]
    check("planned for one day before the campaign ends", abs((fu.due_at - (datetime.fromisoformat(
        camp["ends_at"]) - DAY)).total_seconds()) < 5, (fu.due_at, camp["ends_at"]))
    async with async_session_factory() as db:
        await db.execute(update(SalesOffer).where(SalesOffer.id == uuid.UUID(offer["id"])).values(is_active=False))
        await db.commit()
    await run_clock(w, at=fu.due_at + timedelta(minutes=1), chats=[a])
    fu = (await a.followups())[0]
    check("the offer was switched off before the reminder: cancelled, 'offer has ended'",
          fu.status == "cancelled" and fu.reason_code == "campaign_ended" and "offer" in fu.reason, (fu.status, fu.reason))
    async with async_session_factory() as db:
        await db.execute(update(SalesCampaign).where(SalesCampaign.id == uuid.UUID(camp["id"])).values(
            ends_at=now() - HOUR))
        await db.commit()
    b = Chat(w, "salon", "8002", name="Gayathri")
    await b.send("Hi, I saw the bridal offer (BRDL5)")
    await b.set_consent(True)
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    check("an ended campaign plans nothing new", not await b.followups())

    # A date coming up: business time zone, at a time of day.
    cfg = load_preset("real_estate")
    date_key = next(f.key for f in cfg.lead_fields if f.type == "date")
    async with w.http() as http:
        sv = (await http.post(f"{w.r('realty')}/saved-messages", json={"name": "Visit", "body": "See you at the site!"})).json()
    r = await make_rule(w, "realty", name="Visit reminder", trigger="date_approaching", date_field=date_key,
                        delay_minutes=24 * 60, at_time="11:00", saved_message_id=sv["id"],
                        template_id=None)
    check("a date rule saves, and does not cancel on a reply by default", r.status_code == 201
          and r.json()["cancel_on_reply"] is False, r.text)
    visit = (now() + 3 * DAY).astimezone(automation.zone(cfg)).date()
    c = Chat(w, "realty", "8003", name="Suresh")
    await c.send(f"Can I visit on {visit.isoformat()}?", llm=ScriptLLM(saver({date_key: visit.isoformat()})))
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()

    async def dated():
        return [f for f in await c.followups() if f.anchor.startswith("date:")]

    check("a date the customer only asked for is not an appointment: no reminder is planned", not await dated())
    ok = await patch_lead(w, "realty", c, confirm=[date_key])
    check("the owner confirms the date", ok.status_code == 200, ok.text[:200])
    await _plan_once()
    fu = (await dated())[0]
    expected = automation.at_local(visit, "11:00", automation.zone(cfg)) - DAY
    check("the visit reminder is due at 11:00 business time, one day before", fu.due_at == expected,
          (fu.due_at, expected))
    await c.send("Great, see you then")
    fu = (await dated())[0]
    check("'see you then' does not cancel a visit reminder", fu.status == "scheduled", fu.status)
    new_day = visit + timedelta(days=1)
    await c.send(f"Sorry, can we make it {new_day.isoformat()}?", llm=ScriptLLM(saver({date_key: new_day.isoformat()})))
    await run_clock(w, at=fu.due_at + timedelta(minutes=1), chats=[c])
    held = (await dated())[0]
    check("the customer asked for another day after it was confirmed: the reminder waits for the owner, "
          "it does not go out with the old date", held.status == "scheduled"
          and held.reason_code == "date_in_question" and held.message_id is None, (held.status, held.reason_code))
    ok = await patch_lead(w, "realty", c, accept_suggestions=[date_key])
    await _plan_once()
    await run_clock(w, at=held.due_at + timedelta(minutes=1), chats=[c])
    fus = await dated()
    check("the owner accepts the new day: the old reminder is cancelled as replaced, a new one is planned",
          fus[0].status == "cancelled" and fus[0].reason_code == "superseded" and len(fus) == 2
          and fus[1].anchor.endswith(new_day.isoformat()), [(f.status, f.anchor) for f in fus])

    # Quiet hours.
    q = await make_rule(w, "gym", name="Quiet test", saved_message_id=None,
                        template_id=None)
    async with w.http() as http:
        sv = (await http.post(f"{w.r('gym')}/saved-messages", json={"name": "Hi", "body": "Still keen on joining?"})).json()
    q = await make_rule(w, "gym", name="Quiet test", saved_message_id=sv["id"], quiet_start="21:00", quiet_end="09:00")
    g = Chat(w, "gym", "8004", name="Arun")
    await g.send("Membership price?")
    async with async_session_factory() as db:
        await followups.plan(db, now())
        await db.commit()
    tz = automation.zone(cfg)
    late = datetime.combine((now() + DAY).astimezone(tz).date(), datetime.min.time(), tz).replace(hour=23)
    late = late.astimezone(timezone.utc)
    await followups.dispatch(async_session_factory, now=late)
    fu = (await g.followups())[0]
    morning = datetime.combine((late.astimezone(tz) + DAY).date(), datetime.min.time(), tz).replace(hour=9)
    check("at 11pm business time it waits until quiet hours end at 9am, and says so",
          fu.status == "scheduled" and fu.due_at == morning.astimezone(timezone.utc) and fu.reason_code == "quiet_hours",
          (fu.status, fu.due_at, fu.reason))


# ================================================================ 9. duplicates, restart, uncertain


async def test_duplicates_restart(w: World):
    print("\n9. Duplicate scheduler runs, restart, uncertain delivery")
    a = Chat(w, "soft", "9001", name="Lakshmi")
    async with w.http() as http:
        sv = (await http.post(f"{w.r('soft')}/saved-messages", json={"name": "Quote", "body": "Any questions on the quote?"})).json()
    r = await make_rule(w, "soft", name="Quote follow-up", saved_message_id=sv["id"])
    await a.send("Can you quote for a billing app?")
    results = await asyncio.gather(*[_plan_once() for _ in range(4)])
    check("four planners at once: one follow-up", len(await a.followups()) == 1, results)
    later = now() + 2 * HOUR
    stats = await asyncio.gather(*[followups.dispatch(async_session_factory, now=later) for _ in range(4)])
    queued = sum(s.get("queued", 0) for s in stats)
    out = [m for m in await a.out() if (m.dedupe_key or "").startswith("followup:")]
    check("four dispatchers at once: claimed once, queued once, one message", queued == 1 and len(out) == 1,
          (queued, len(out), [dict(s) for s in stats]))

    # A run that died after claiming and before queueing.
    b = Chat(w, "soft", "9002", name="Ravi")
    await b.send("Quote for a website?")
    await _plan_once()
    fu = (await b.followups())[0]
    async with async_session_factory() as db:
        await db.execute(update(SalesFollowup).where(SalesFollowup.id == fu.id).values(
            status="claimed", claim_token=uuid.uuid4(), claimed_at=later - timedelta(minutes=10)))
        await db.commit()
    await followups.dispatch(async_session_factory, now=later)
    fu = (await b.followups())[0]
    check("a claim left by a dead run is recovered after 5 minutes, then queued once",
          fu.status == "claimed" and fu.message_id is not None, (fu.status, fu.message_id))
    # The worker died mid-send: uncertain, never resent.
    async with async_session_factory() as db:
        await db.execute(update(SalesMessage).where(SalesMessage.id == fu.message_id).values(
            status="sending", sending_started_at=now() - timedelta(minutes=30)))
        await db.commit()
    stale = await mark_stale_sending(async_session_factory)
    await run_clock(w, at=later, chats=[b])
    fu = (await b.followups())[0]
    async with async_session_factory() as db:
        msg = await db.get(SalesMessage, fu.message_id)
        count = (await db.execute(select(func.count()).select_from(SalesMessage).where(
            SalesMessage.conversation_id == b.conversation_id,
            SalesMessage.dedupe_key == f"followup:{fu.id}"))).scalar_one()
    check("a send with no recorded answer becomes 'uncertain', on the message and the follow-up, with why",
          stale >= 1 and msg.status == "uncertain" and fu.status == "uncertain" and "twice" in fu.reason,
          (msg.status, fu.status, fu.reason))
    check("and it is never resent automatically", count == 1 and msg.status == "uncertain")
    # A sender that raises: uncertain too.
    c = Chat(w, "soft", "9003", name="Kavin")
    await c.send("Price for an app?")
    await _plan_once()
    await followups.dispatch(async_session_factory, now=later)

    class Raising(RecordingSender):
        async def send(self, **kw):
            raise RuntimeError("connection dropped after send")

    await deliver_conversation(async_session_factory, c.conversation_id, sender=Raising(), now=later)
    fu = (await c.followups())[0]
    check("a send that raises (answer unknown) is uncertain, never 'sent' or retried", fu.status == "uncertain",
          (fu.status, fu.reason))


async def _plan_once(at: datetime | None = None):
    async with async_session_factory() as db:
        n = await followups.plan(db, at or now())
        await db.commit()
        return n


# ================================================================ 10. broadcasts


async def test_broadcasts(w: World):
    print("\n10. Broadcasts")
    people = {}
    for n, (cust, name, consent_on) in enumerate([("10001", "Asha", True), ("10002", "Bala", True),
                                                   ("10003", "Chitra", False), ("10004", "Deepa", True),
                                                   ("10005", "Elango", True)]):
        chat = Chat(w, "retail", cust, name=name)
        await chat.send("Hi, show me silk sarees")
        if consent_on:
            await chat.set_consent(True)
        people[name] = chat
    await people["Deepa"].send("STOP")
    async with w.http() as http:
        await http.post(f"{w.r()}/inbox/{people['Elango'].conversation_id}/takeover")
        await http.post(f"{w.r()}/inbox/{people['Elango'].conversation_id}/resume")
    real = Chat(w, "retail", "10006", name="Real Ramesh", simulated=False)
    await real.send("Hi")
    await real.set_consent(True)

    async with w.http() as http:
        bad = await http.post(f"{w.r()}/broadcasts", json={"name": "x", "audience": {"data": "both"}})
        check("an audience is either real customers or Test chat, never both", bad.status_code == 422, bad.text)
        resp = await http.post(f"{w.r()}/broadcasts", json={
            "name": "Pongal sale", "template_id": w.ids["festive_offer"], "audience": {"data": "test"},
            "per_minute": 2})
        b = resp.json()
        check("a draft broadcast saves", resp.status_code == 201 and b["status"] == "draft", resp.text[:200])
        pv = (await http.post(f"{w.r()}/broadcasts/{b['id']}/preview")).json()
    ex = {e["code"]: e["count"] for e in pv["excluded"]}
    names = {p["customer"] for p in pv["recipients"]}
    check("only customers who agreed to offers are eligible", {"Asha", "Bala"} <= names
          and not names & {"Chitra", "Deepa", "Elango", "Real Ramesh"}, names)
    check("everyone left out is counted with the reason: no consent, STOP, promotions paused after takeover",
          ex.get("no_marketing_consent", 0) >= 1 and ex.get("opted_out", 0) >= 1 and ex.get("promotions_paused", 0) >= 1,
          pv["excluded"])
    check("Test chat broadcasts never include real customers (and say so)",
          "Real Ramesh" not in names and pv["data"] == "test" and "Test chat" in pv["data_note"])
    asha = next(p for p in pv["recipients"] if p["customer"] == "Asha")
    check("a per-recipient preview shows exactly what Asha will read", "Hello Asha!" in asha["text"], asha["text"])
    async with w.http() as http:
        no = await http.post(f"{w.r()}/broadcasts/{b['id']}/schedule", json=yes(pv, confirm=False))
        check("nothing is scheduled without the owner's explicit confirmation", no.status_code == 422, no.text)
        wrong = await http.post(f"{w.r()}/broadcasts/{b['id']}/schedule", json=yes(
            pv, expected_recipients=pv["eligible"] + 1))
        check("a confirmation for a different number than the audience now has is refused, with the new number",
              wrong.status_code == 409 and wrong.json()["detail"]["code"] == "count_changed", wrong.text[:200])
    async with w.http(role="viewer") as http:
        v = await http.post(f"{w.r()}/broadcasts/{b['id']}/schedule", json=yes(pv))
    check("only a role that manages the business can start a broadcast", v.status_code == 403, v.status_code)
    async with w.http() as http:
        ok = await http.post(f"{w.r()}/broadcasts/{b['id']}/schedule", json=yes(pv))
    sb = ok.json()
    check("confirmed: scheduled, with who confirmed and how many", ok.status_code == 200
          and sb["status"] == "scheduled" and sb["confirmed_recipients"] == pv["eligible"] and sb["confirmed_by"],
          ok.text[:300])
    # Consent changes after scheduling: Bala withdraws before the send.
    await people["Bala"].set_consent(False)
    res1 = await run_clock(w, chats=list(people.values()))
    res2 = await run_clock(w, chats=list(people.values()))
    async with w.http() as http:
        detail = (await http.get(f"{w.r()}/broadcasts/{b['id']}")).json()
    recs = {r["customer"]: r for r in detail["recipients"]}
    check("the speed limit holds even when two runs fall in the same minute (2 a minute)",
          res1.get("b_queued", 0) + res1.get("b_skipped", 0) <= 2
          and res2.get("b_queued", 0) + res2.get("b_skipped", 0) == 0, (dict(res1), dict(res2)))
    check("a customer who withdrew consent after scheduling is skipped at send time, with the reason",
          recs["Bala"]["status"] == "skipped" and recs["Bala"]["reason_code"] == "no_marketing_consent", recs["Bala"])
    check("Asha gets it", recs["Asha"]["status"] == "sent", recs["Asha"])
    later = now() + timedelta(minutes=2)
    for _ in range(4):
        await run_clock(w, at=later, chats=list(people.values()))
        later += timedelta(minutes=1)
    async with w.http() as http:
        detail = (await http.get(f"{w.r()}/broadcasts/{b['id']}")).json()
    check("when everyone is handled, the broadcast completes", detail["status"] == "completed", detail["status"])
    asha_msg = next(m for m in await people["Asha"].out() if (m.dedupe_key or "").startswith("broadcast:"))
    check("its message is a template, marked as a promotion, from the broadcast",
          asha_msg.payload["wire"]["type"] == "template" and asha_msg.payload["marketing"] is True
          and asha_msg.payload["automation"]["broadcast_id"] == b["id"])
    # A STOP between queueing and sending: stopped by the worker's last check.
    async with w.http() as http:
        b2 = (await http.post(f"{w.r()}/broadcasts", json={
            "name": "New arrivals", "template_id": w.ids["festive_offer"], "audience": {"data": "test"},
            "per_minute": 50})).json()
        pv2 = (await http.post(f"{w.r()}/broadcasts/{b2['id']}/preview")).json()
        await http.post(f"{w.r()}/broadcasts/{b2['id']}/schedule", json=yes(pv2))
    await broadcasts.dispatch(async_session_factory, now=now())
    target = next(c for c in people.values() if c.name == "Asha")
    await target.send("STOP")
    await deliver_conversation(async_session_factory, target.conversation_id, sender=w.sender)
    async with w.http() as http:
        d2 = (await http.get(f"{w.r()}/broadcasts/{b2['id']}")).json()
    rec = next(r for r in d2["recipients"] if r["customer"] == "Asha")
    check("a STOP after queueing: the message is withdrawn before sending", rec["status"] in ("cancelled", "skipped")
          and rec["reason_code"] == "opted_out", rec)
    # Cancel a scheduled broadcast.
    fresh = Chat(w, "retail", "10007", name="Fathima")
    await fresh.send("Hi")
    await fresh.set_consent(True)
    async with w.http() as http:
        b3 = (await http.post(f"{w.r()}/broadcasts", json={
            "name": "Later", "template_id": w.ids["festive_offer"], "audience": {"data": "test"}})).json()
        pv3 = (await http.post(f"{w.r()}/broadcasts/{b3['id']}/preview")).json()
        s3 = await http.post(f"{w.r()}/broadcasts/{b3['id']}/schedule", json=yes(
            pv3, send_at=(now() + DAY).isoformat()))
        c3 = await http.post(f"{w.r()}/broadcasts/{b3['id']}/cancel")
        d3 = (await http.get(f"{w.r()}/broadcasts/{b3['id']}")).json()
    check("a scheduled broadcast can be cancelled: every recipient cancelled, and the limit is said plainly",
          s3.status_code == 200 and c3.status_code == 200 and d3["status"] == "cancelled"
          and all(r["status"] == "cancelled" for r in d3["recipients"]) and "cannot be recalled" in c3.json()["note"],
          (s3.text[:200], d3["status"]))
    # Duplicate prevention.
    async with async_session_factory() as db:
        n = (await db.execute(select(func.count()).select_from(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.broadcast_id == uuid.UUID(b["id"])))).scalar_one()
        dupes = (await db.execute(select(SalesMessage.conversation_id, func.count()).where(
            SalesMessage.dedupe_key == f"broadcast:{b['id']}").group_by(SalesMessage.conversation_id)
            .having(func.count() > 1))).all()
    check("one row and at most one message per customer per broadcast", n == pv["eligible"] and not dupes, (n, dupes))
    # A paused template cannot be broadcast.
    async with async_session_factory() as db:
        await db.execute(update(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == w.waba["retail"],
            WhatsAppTemplateStatus.name == "festive_offer").values(status="PAUSED"))
        await db.commit()
    async with w.http() as http:
        b4 = (await http.post(f"{w.r()}/broadcasts", json={
            "name": "Paused", "template_id": w.ids["festive_offer"], "audience": {"data": "test"}})).json()
        s4 = await http.post(f"{w.r()}/broadcasts/{b4['id']}/schedule", json={
            "confirm": True, "preview_token": "x", "expected_recipients": 1})
    check("a template Meta paused cannot be broadcast", s4.status_code == 409
          and s4.json()["detail"]["code"] == "not_approved", s4.text[:200])
    async with async_session_factory() as db:
        await db.execute(update(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == w.waba["retail"],
            WhatsAppTemplateStatus.name == "festive_offer").values(status="APPROVED"))
        await db.commit()
    w.bcast = b
    w.people = people


# ================================================================ 11. limits and retries


async def test_limits_retries(w: World):
    print("\n11. Daily limit and safe retries")
    await w.cfg_patch("gym", daily_limit=1)
    async with w.http() as http:
        sv = (await http.post(f"{w.r('gym')}/saved-messages", json={"name": "Trial", "body": "Want a free trial?"})).json()
        sv2 = (await http.post(f"{w.r('gym')}/saved-messages", json={"name": "Plans", "body": "Our plans start at 999."})).json()
    await make_rule(w, "gym", name="Limit A", saved_message_id=sv["id"])
    await make_rule(w, "gym", name="Limit B", saved_message_id=sv2["id"])
    a = Chat(w, "gym", "11001", name="Hari")
    await a.send("Is there a trial?")
    await _plan_once()
    await run_clock(w, at=now() + 2 * HOUR, chats=[a])
    fus = await a.followups()
    sent = [f for f in fus if f.status == "sent"]
    waiting = [f for f in fus if f.status == "scheduled" and f.reason_code == "daily_limit"]
    check("one automated message a day: the second waits, saying why", len(sent) == 1 and len(waiting) >= 1,
          [(f.status, f.reason_code) for f in fus])
    await w.cfg_patch("gym", daily_limit=10)
    # A retryable failure: requeued, then sent once.
    b = Chat(w, "gym", "11002", name="Jaya")
    await b.send("Timings?")
    await _plan_once()
    later = now() + 2 * HOUR
    await followups.dispatch(async_session_factory, now=later)
    flaky = RecordingSender(script=[SendOutcome("failed", error_code="131000", error="Something went wrong",
                                                retryable=True)])
    await deliver_conversation(async_session_factory, b.conversation_id, sender=flaky, now=later)
    fus = [f for f in await b.followups() if f.message_id]
    async with async_session_factory() as db:
        msgs = {f.id: await db.get(SalesMessage, f.message_id) for f in fus}
    failed_once = [f for f in fus if msgs[f.id].status == "queued" and msgs[f.id].attempts == 1]
    check("a temporary WhatsApp error: the follow-up stays 'being sent', the message waits to retry",
          len(failed_once) == 1 and failed_once[0].status == "claimed",
          [(f.status, msgs[f.id].status, msgs[f.id].attempts) for f in fus])
    await deliver_conversation(async_session_factory, b.conversation_id, sender=flaky, now=later + timedelta(minutes=10))
    async with async_session_factory() as db:
        fu = await db.get(SalesFollowup, failed_once[0].id)
        msg = await db.get(SalesMessage, fu.message_id)
    check("the retry succeeds: sent, two attempts recorded, nothing doubled", fu.status == "sent"
          and msg.status == "sent" and msg.attempts == 2, (fu.status, msg.status, msg.attempts))


# ================================================================ 12. isolation


async def test_isolation(w: World):
    print("\n12. One business can never reach another's")
    other = w.r("other")
    mine = w.r()
    async with w.http(user=w.stranger) as http:
        r1 = await http.get(f"{mine}/templates")
        r2 = await http.get(f"{mine}/followup-rules")
        r3 = await http.get(f"{mine}/broadcasts/{w.bcast['id']}")
        r4 = await http.get(f"{mine}/followups")
        c = await w.c_priya.contact()
        r5 = await http.get(f"{mine}/contacts/{c.id}/consent")
    check("another account cannot see this business's templates, rules, broadcasts, follow-ups or consent",
          all(r.status_code in (403, 404) for r in (r1, r2, r3, r4, r5)),
          [r.status_code for r in (r1, r2, r3, r4, r5)])
    async with w.http(user=w.stranger) as http:
        r = await http.get(f"{other}/broadcasts/{w.bcast['id']}")
        rr = await http.post(f"{other}/followups/{(await w.c_priya.followups())[0].id}/cancel")
        rt = await http.post(f"{other}/templates/{w.ids['checking_in']}/preview", json={})
        rs = await http.put(f"{other}/templates/mapping", json={"name": "checking_in", "language": "en",
                                                                 "variables": {}, "button_actions": {}})
    check("even through its own business, it cannot name this business's broadcast, follow-up or template",
          r.status_code == 404 and rr.status_code == 404 and rt.status_code == 404, (r.status_code, rr.status_code,
                                                                                    rt.status_code))
    check("it sees only its own WhatsApp account's templates", rs.status_code == 200
          and rs.json()["mapping"]["id"] != w.ids["checking_in"], rs.status_code)
    # A button payload from this business's template, sent to the other business: not honoured.
    chat = Chat(w, "other", "12001", name="Mallika")
    await chat.send("Hi")
    stranger_payload = templates.button_payload(w.ids["checking_in"], 2)  # "Stop promotions" in retail
    await chat.set_consent(True)
    await chat.send(quick=(stranger_payload, "Stop promotions"),
                    llm=ScriptLLM(plain("How can I help?")))
    c = await chat.contact()
    check("a template button from another business does nothing here (consent untouched)",
          c.marketing_opt_in_at is not None)


# ================================================================ 13. analytics


async def test_analytics(w: World):
    print("\n13. Overview numbers, and Test chat kept out")
    async with w.http() as http:
        # Some follow-ups were sent "later" by the test's clock: include them.
        until = (now() + 5 * DAY).isoformat()
        test = (await http.get(f"{w.r()}/overview", params={"data": "test", "until": until})).json()
        real = (await http.get(f"{w.r()}/overview", params={"until": until})).json()
    async with async_session_factory() as db:
        aid = w.agents["retail"].id
        sent = (await db.execute(select(func.count()).select_from(SalesFollowup).where(
            SalesFollowup.agent_id == aid, SalesFollowup.sent_at.is_not(None)))).scalar_one()
        b_sent = (await db.execute(select(func.count()).select_from(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.agent_id == aid, SalesBroadcastRecipient.sent_at.is_not(None)))).scalar_one()
        scheduled = (await db.execute(select(func.count()).select_from(SalesFollowup).where(
            SalesFollowup.agent_id == aid, SalesFollowup.status == "scheduled"))).scalar_one()
    f, b = test["followups"], test["broadcasts"]
    check("Test chat view: follow-ups sent and scheduled match the rows", f["sent"] == sent
          and f["scheduled_now"] == scheduled, (f, sent, scheduled))
    check("Test chat view: broadcast messages sent match the rows", b["sent"] == b_sent, (b, b_sent))
    check("unsubscribes within 7 days of a broadcast are counted (Asha said STOP)", b["unsubscribed"] >= 1, b)
    check("the real view leaves every Test chat follow-up and broadcast out",
          real["followups"]["sent"] == 0 and real["broadcasts"]["sent"] == 0, (real["followups"], real["broadcasts"]))
    check("every number has a written definition", {"followups_sent", "broadcasts_replied",
                                                    "broadcasts_unsubscribed"} <= set(test["definitions"]))
    check("stopped follow-ups are broken down by reason", isinstance(f["stopped_reasons"], list)
          and all("reason" in x for x in f["stopped_reasons"]))


# ================================================================ 14. template replies


async def test_template_replies(w: World):
    print("\n14. Replies to templates: buttons, the AI resumes with context")
    a = w.people["Bala"]
    await a.set_consent(True)
    async with w.http() as http:
        resp = await http.post(f"{w.r()}/conversations/{a.conversation_id}/send-template",
                               json={"template_id": w.ids["checking_in"], "client_id": "p5-reply-1"})
        await http.post(f"{w.r()}/inbox/{a.conversation_id}/resume")
    await deliver_conversation(async_session_factory, a.conversation_id, sender=w.sender)
    tpl = next(m for m in await a.out() if str(m.id) == resp.json()["message_id"])
    seen = []

    def handler(messages, tools):
        seen.append(messages)
        return say("Lovely! Which colour do you prefer?")

    await a.send(quick=(templates.button_payload(w.ids["checking_in"], 0), "Yes, interested"),
                 llm=ScriptLLM(handler), context_id=tpl.wa_message_id)
    joined = json.dumps(seen[-1]) if seen else ""
    check("a quick-reply tap with 'let the assistant answer' runs the AI with the button's title",
          seen and "Yes, interested" in joined, joined[:300])
    check("the AI's history shows the template that was sent (context recovered)",
          "Sent the approved template" in joined and "checking_in" in joined, joined[:400])
    async with async_session_factory() as db:
        inbound = (await db.execute(select(SalesMessage).where(
            SalesMessage.conversation_id == a.conversation_id, SalesMessage.direction == "in")
            .order_by(SalesMessage.created_at.desc()).limit(1))).scalar_one()
    check("the reply is linked to the template it answers", (inbound.payload or {}).get("context", {}).get("id")
          == tpl.wa_message_id)
    await a.send(quick=(templates.button_payload(w.ids["checking_in"], 2), "Stop promotions"))
    c = await a.contact()
    async with async_session_factory() as db:
        ev = (await db.execute(select(SalesConsentEvent).where(SalesConsentEvent.contact_id == c.id)
                               .order_by(SalesConsentEvent.at.desc()).limit(1))).scalar_one()
    out = await a.out()
    check("'Stop promotions' withdraws marketing consent only: recorded, confirmed, chat still open",
          c.marketing_opt_in_at is None and c.opted_out_at is None and ev.source == "template_button"
          and any("won't get offers" in (m.body or "") for m in out), (c.marketing_opt_in_at, ev.source))
    # Opt-in button on a marketing template.
    chat = Chat(w, "retail", "14001", name="Nila")
    await chat.send("Hi")
    await chat.send(quick=(templates.button_payload(w.ids["festive_offer"], 1), "I agree to offers"))
    c = await chat.contact()
    async with async_session_factory() as db:
        ev = (await db.execute(select(SalesConsentEvent).where(SalesConsentEvent.contact_id == c.id))).scalars().all()
    check("an 'I agree to offers' tap records consent, with what they agreed to and the tap as evidence",
          c.marketing_opt_in_at is not None and ev and ev[-1].source == "customer_button"
          and "Kanchi Silks" in ev[-1].scope and "Tapped" in ev[-1].evidence, [(e.source, e.scope) for e in ev])
    # A reply to a follow-up credits it and cancels the rest.
    p = w.c_priya
    fus = [f for f in await p.followups() if f.status == "sent"]
    await p.age(40)  # they were sent by a clock up to 33 hours ahead: put them in the past
    await p.send("Sorry for the delay, yes I'm still interested")
    fus2 = {f.id: f for f in await p.followups()}
    check("a reply within 7 days credits the last follow-up it got, as inferred, and only that one",
          len(fus) == 2 and fus2[fus[-1].id].reply_match == "inferred" and fus2[fus[0].id].replied_at is None,
          [(f.attempt, f.reply_match) for f in fus2.values()])


# ================================================================ 15. industries, purity, scheduler


DEMOS = (
    ("retail", "Product offer follow-up", "no_reply", None),
    ("realty", "Site visit follow-up", "date_approaching", "date"),
    ("soft", "Quotation follow-up", "stage_stuck", "stage"),
    ("edu", "Admission follow-up", "no_reply", None),
    ("salon", "Appointment request follow-up", "stage_stuck", "stage"),
    ("gym", "Membership enquiry follow-up", "no_reply", None),
)


async def test_industries_and_purity(w: World):
    print("\n15. Six industries from configuration; no industry code; the scheduler")
    for key, title, trigger, needs in DEMOS:
        cfg = load_preset(dict((k, p) for k, p, _ in INDUSTRIES)[key])
        kw = {"name": title, "trigger": trigger, "template_id": None}
        async with w.http() as http:
            sv = (await http.post(f"{w.r(key)}/saved-messages", json={"name": title[:60],
                                                                     "body": f"{title}: any questions?"})).json()
        kw["saved_message_id"] = sv["id"]
        if needs == "date":
            df = next((f.key for f in cfg.lead_fields if f.type == "date"), None)
            if df is None:
                check(f"{title}: this business has a date detail to watch", False, [f.key for f in cfg.lead_fields])
                continue
            kw.update(date_field=df, delay_minutes=60 * 24, at_time="10:00")
        if needs == "stage":
            kw.update(stages=[next(s.key for s in cfg.pipeline_stages if s.kind == "open")], delay_minutes=60 * 48)
        r = await make_rule(w, key, **kw)
        check(f"{title} ({cfg.business.category or key}): set up from the business's own stages and details",
              r.status_code == 201, r.text[:200])
    words = ("saree", "silk", "property", "flat", "bhk", "gym", "salon", "haircut", "course", "student",
             "admission", "quotation", "membership", "site visit", "real estate")
    files = ["app/services/sales/templates.py", "app/services/sales/consent.py", "app/services/sales/automation.py",
             "app/services/sales/followups.py", "app/services/sales/broadcasts.py", "app/routes/sales_automation.py"]
    found = []
    for path in files:
        tree = ast.parse(open(path, encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.strip().startswith(("The problem", "Sales Assistant")) or len(node.value) > 200:
                    continue  # docstrings explain with examples; code must not branch on them
                low = node.value.lower()
                found += [(path, wd) for wd in words if re.search(rf"\b{wd}\b", low)]
    check("no industry words in phase 5 code (strings the code acts on)", not found, found[:5])
    from app.scheduler import SchedulerService

    sched = SchedulerService()
    sched._register_jobs()
    job = sched.scheduler.get_job("sales_automation")
    check("the scheduler process runs follow-ups and broadcasts as their own job, one at a time",
          job is not None and job.max_instances == 1 and sched.scheduler.get_job("reminder_tick") is not None)
    from app.models.sales_automation import SalesFollowup as F

    check("follow-ups live in their own table, apart from reminder occurrences",
          F.__tablename__ == "sales_followups" and "occurrence" not in {c.name for c in F.__table__.columns})


# ================================================================ main


async def main() -> int:
    w = World()
    await w.setup()
    try:
        for t in (test_sync_and_status, test_mapping_and_fill, test_inbox_templates, test_consent, test_followups,
                  test_reply_cancels, test_takeover, test_campaigns_dates_quiet, test_duplicates_restart,
                  test_broadcasts, test_limits_retries, test_isolation, test_analytics, test_template_replies,
                  test_industries_and_purity):
            try:
                await t(w)
            except Exception as exc:  # noqa: BLE001
                import traceback

                traceback.print_exc()
                check(f"{t.__name__} ran to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        await w.teardown()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
