"""
Sales Assistant phase 3: campaigns.

Run against the throwaway test database and test Redis (see CLAUDE.md):

    python test_sales_campaigns.py

No real AI and no real WhatsApp. The AI is ScriptLLM (each test says what the
"model" does); WhatsApp is RecordingSender; testenv.py blocks every
non-local connection.

What it proves, in the order of the phase 3 test list:
   1. Create and edit campaigns through the API, with every refusal.
   2. Link and QR: the business's own number, the code in the text, encoded.
   3. Opening a link or QR counts nothing.
   4. Detection by code; the campaign welcome with its buttons, no AI call.
   5. Campaign prices and discounts, through the existing pricing engine.
   6. Campaign AI instructions sit below the hard rules and cannot bypass them.
   7. Ad-referral attribution (webhook shape and simulator).
   8. Unknown, expired, inactive and archived codes fall back safely.
   9. A campaign that ends while the AI is thinking does not get its price sent.
  10. Several campaigns per business; a returning customer through another.
  11. Duplicate webhook deliveries and repeated codes do not inflate counts.
  12. Businesses cannot reach each other's campaigns, codes or ads.
  13. Opt-outs: no campaign promotion after STOP.
  14. No campaign: the default behaviour is unchanged.
  15. Analytics: every number checked against the scenarios above.
  16. History rules: no delete after use, no code change after use.
  17. Six industries and a custom business, one engine, no industry code.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testenv  # noqa: F401  Must precede every app import.

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, func, select, update  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.database import async_session_factory  # noqa: E402
from app.middleware.auth import get_current_user  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.channel_setting import ChannelSetting  # noqa: E402
from app.models.sales import (  # noqa: E402
    SalesCampaign,
    SalesCampaignTouch,
    SalesContact,
    SalesConversation,
    SalesMessage,
    SalesSettings,
)
from app.services.channel_settings import apply_update  # noqa: E402
from app.services.sales import ai as ai_mod  # noqa: E402
from app.services.sales import campaigns as cmp  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402
from app.services.sales.inbound import ingest_change  # noqa: E402
from app.services.sales.processor import process_conversation  # noqa: E402
from app.services.sales.sender import RecordingSender  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []
NOW = datetime.now(timezone.utc)
DAY = timedelta(days=1)
TRANSCRIPTS: list[str] = []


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


def money(value: str) -> str:
    from decimal import Decimal

    d = Decimal(value)
    return f"₹{int(d):,}" if d == d.to_integral_value() else f"₹{d:,.2f}"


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


def searcher(keywords: str):
    """A model that searches for `keywords`, then lists what came back with its price."""

    def handler(messages, tools):
        result = last_tool(messages)
        if result is None:
            return tool("search_offerings", keywords=keywords)
        items = result.get("results") or []
        if not items:
            return say("Sorry, nothing matches that right now.")
        return say("Here is what we have:\n" + "\n".join(
            f"{i + 1}. {it['name']} – {money(it['final_price'])}" for i, it in enumerate(items)))

    return handler


# ================================================================ the world


INDUSTRIES = (
    # key, preset, business name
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
            self.acc = Account(name=f"P3 owner {s}", slug=f"p3-{s}", platform="standalone")
            self.acc_other = Account(name=f"P3 other {s}", slug=f"p3o-{s}", platform="standalone")
            db.add_all([self.acc, self.acc_other])
            await db.flush()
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
                if key == "custom":
                    # A business's own goals: the engine has never heard of them.
                    cfg["campaign_objectives"] = [{"key": "festival_orders", "label": "Festival bulk orders"},
                                                  {"key": "enquiries", "label": "Get enquiries"}]
                db.add(SalesSettings(agent_id=agent.id, config=cfg))
            # The retail shop's own connected number, for links and QR codes.
            row = ChannelSetting(agent_id=self.agents["retail"].id, channel="whatsapp", config={}, is_enabled=True)
            apply_update(row, is_enabled=True, values={"phone_number_id": f"pid-p3-{s}", "display_number":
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
            # Touches hold their campaign without ON DELETE (history), so they
            # go first; everything else cascades from the accounts.
            await db.execute(delete(SalesCampaignTouch).where(SalesCampaignTouch.agent_id.in_(agent_ids)))
            for acc in (self.acc, self.acc_other):
                await db.execute(delete(Account).where(Account.id == acc.id))
            await db.commit()
        await self.redis.aclose()
        ai_mod.set_llm(None)
        self.app.dependency_overrides.clear()

    def http(self, account=None):
        user = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=(account or self.acc).id,
                               email="owner@example.test")
        self.app.dependency_overrides[get_current_user] = lambda: user
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://t")


def value_for(wa_id: str, *, text=None, button=None, referral=None, name="Priya", message_id=None) -> dict:
    msg: dict = {"from": wa_id, "id": message_id or f"wamid.T{uuid.uuid4().hex}",
                 "timestamp": str(int(datetime.now(timezone.utc).timestamp()))}
    if button:
        msg["type"] = "interactive"
        msg["interactive"] = {"type": "button_reply", "button_reply": {"id": button[0], "title": button[1]}}
    else:
        msg["type"] = "text"
        msg["text"] = {"body": text}
    if referral:
        msg["referral"] = referral
    return {"messaging_product": "whatsapp", "metadata": {"phone_number_id": "simulator"},
            "contacts": [{"wa_id": wa_id, "profile": {"name": name}}], "messages": [msg]}


class Chat:
    """One customer talking to one business, through the real pipeline."""

    def __init__(self, w: World, agent, customer: str, name="Priya"):
        self.w, self.agent, self.name = w, agent, name
        self.wa_id = f"sim-{customer}"
        self.sender = RecordingSender()
        self.conversation_id = None

    async def ingest(self, value: dict):
        async with async_session_factory() as db:
            res = await ingest_change(db, agent_id=self.agent.id, phone_number_id="simulator", value=value,
                                      simulated=True, now=datetime.now(timezone.utc))
            await db.commit()
        if res.conversation_ids:
            self.conversation_id = next(iter(res.conversation_ids))
        return res

    async def process(self, llm=None):
        return await process_conversation(async_session_factory, self.conversation_id, sender=self.sender,
                                          redis=self.w.redis, llm=llm or ScriptLLM())

    async def send(self, text=None, *, button=None, referral=None, llm=None, message_id=None):
        before = {m.id for m in await self.out()}
        await self.ingest(value_for(self.wa_id, text=text, button=button, referral=referral, name=self.name,
                                    message_id=message_id))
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

    async def contact(self):
        async with async_session_factory() as db:
            c = await db.get(SalesConversation, self.conversation_id)
            return await db.get(SalesContact, c.contact_id)

    async def touches(self):
        async with async_session_factory() as db:
            return (await db.execute(select(SalesCampaignTouch).where(
                SalesCampaignTouch.conversation_id == self.conversation_id)
                .order_by(SalesCampaignTouch.at, SalesCampaignTouch.id))).scalars().all()


def campaign_body(name, code, objective="promote_offer", **kw) -> dict:
    body = {"name": name, "code": code, "objective": objective, "source": "instagram_ad",
            "starts_at": (NOW - DAY).isoformat(), "ends_at": (NOW + 10 * DAY).isoformat(),
            "prefilled_message": f"Hi, I saw your {name} offer"}
    body.update(kw)
    return body


# ================================================================ 1. create and edit


async def seed_retail(w: World):
    print("\n1. The shop creates its catalogue, offers, a welcome with buttons, and campaigns through the API")
    r = f"/api/v1/agents/{w.retail.id}/sales"
    ids = {}
    async with w.http() as http:
        for code, name, cat, price in (("KS-101", "Kanchipuram silk saree, maroon", "silk saree", "4800"),
                                       ("KS-102", "Soft silk saree, peacock blue", "silk saree", "3900"),
                                       ("KS-201", "Cotton saree, green", "cotton saree", "1350")):
            resp = await http.post(f"{r}/offerings", json={"code": code, "name": name, "category": cat,
                                                           "price": price, "stock_qty": 5})
            ids[code] = resp.json()["id"]
        # Everyone gets 10% on silk. Diwali ad customers get 20% instead.
        ids["everyday"] = (await http.post(f"{r}/offers", json={
            "name": "Silk week 10%", "discount_type": "percent", "value": "10",
            "applies_to": {"categories": ["silk saree"]}})).json()["id"]
        resp = await http.post(f"{r}/offers", json={
            "name": "Diwali ad 20%", "discount_type": "percent", "value": "20",
            "applies_to": {"categories": ["silk saree"]}, "campaign_only": True,
            "ends_at": (NOW + 30 * DAY).isoformat()})
        check("a campaign-only offer is saved", resp.status_code == 201 and resp.json()["campaign_only"], resp.text)
        ids["diwali_offer"] = resp.json()["id"]
        ids["old_offer"] = (await http.post(f"{r}/offers", json={
            "name": "Old ad 50%", "discount_type": "percent", "value": "50",
            "applies_to": {"all": True}, "campaign_only": True})).json()["id"]

        listed = {o["code"]: o for o in (await http.get(f"{r}/offerings")).json()}
        check("the catalogue page still shows the everyday price (campaign-only offers are not for everyone)",
              listed["KS-101"]["final_price"] == "4320.00", listed["KS-101"]["final_price"])

        welcome = (await http.post(f"{r}/saved-messages", json={
            "name": "Diwali welcome", "body": "Happy Diwali{customer_name_comma}! 20% off all silk sarees at "
                                              "{business_name}, this week only.",
            "buttons": [{"title": "Show silk sarees", "action": {"type": "ask_ai",
                                                                 "instructions": "Show the silk sarees."}},
                        {"title": "Talk to us", "action": {"type": "request_human"}}]})).json()
        ids["welcome"] = welcome["id"]
        ids["welcome_buttons"] = welcome["buttons"]

        body = campaign_body("Diwali", "diw25", description="Instagram Diwali reel",
                             ad_ids=["AD-111", "AD-111 "], welcome_saved_message_id=ids["welcome"],
                             offering_ids=[ids["KS-101"], ids["KS-102"]], offer_ids=[ids["diwali_offer"]],
                             ai_instructions="Mention the Diwali gift wrap is free. Recommend silk first.")
        resp = await http.post(f"{r}/campaigns", json=body)
        diw = resp.json()
        check("a campaign is created", resp.status_code == 201, resp.text[:200])
        check("its code is stored in capitals", diw.get("code") == "DIW25", diw.get("code"))
        check("the pre-filled message carries the code", diw.get("prefilled_message", "").endswith("(DIW25)"),
              diw.get("prefilled_message"))
        check("ad ids are cleaned and de-duplicated", diw.get("ad_ids") == ["AD-111"], diw.get("ad_ids"))
        check("it is live now", diw.get("state") == "live", diw.get("state"))
        check("its objective shows the business's own label", diw.get("objective_label") == "Promote an offer",
              diw.get("objective_label"))
        ids["DIW25"] = diw["id"]

        web = (await http.post(f"{r}/campaigns", json=campaign_body(
            "Website button", "WEB10", objective="enquiries", source="website",
            welcome_text="Thanks for visiting our website{customer_name_comma}! Ask me about any saree."))).json()
        ids["WEB10"] = web["id"]
        old = (await http.post(f"{r}/campaigns", json=campaign_body(
            "Last year's sale", "OLD24", starts_at=(NOW - 40 * DAY).isoformat(),
            ends_at=(NOW - DAY).isoformat(), welcome_text="Old sale welcome", offer_ids=[ids["old_offer"]],
            ad_ids=["AD-OLD"]))).json()
        ids["OLD24"] = old["id"]
        check("an ended campaign is saved and shown as expired", old.get("state") == "expired", old)
        paused = (await http.post(f"{r}/campaigns", json=campaign_body(
            "Paused poster", "POS77", source="poster", is_active=False, welcome_text="Paused welcome"))).json()
        ids["POS77"] = paused["id"]
        check("a paused campaign is shown as inactive", paused.get("state") == "inactive", paused.get("state"))
        future = (await http.post(f"{r}/campaigns", json=campaign_body(
            "Pongal", "PON26", starts_at=(NOW + 5 * DAY).isoformat(), ends_at=(NOW + 9 * DAY).isoformat(),
            welcome_text="Pongal welcome"))).json()
        ids["PON26"] = future["id"]
        check("a future campaign is shown as not started", future.get("state") == "not_started")

        # Refusals, each with one plain sentence.
        cases = [
            ("the same code twice in one business", campaign_body("Dup", "DIW25"), 409),
            ("a code that could be an ordinary word (no digit)", campaign_body("X", "HELLO"), 422),
            ("a code with spaces or symbols", campaign_body("X", "DI W25!"), 422),
            ("an end before the start", campaign_body("X", "BAD01", ends_at=(NOW - 2 * DAY).isoformat()), 422),
            ("an objective the business does not have", campaign_body("X", "BAD02", objective="world_peace"), 422),
            ("an unknown source", campaign_body("X", "BAD03", source="billboard_on_moon"), 422),
            ("an ad id already used by another campaign", campaign_body("X", "BAD04", ad_ids=["AD-111"]), 409),
        ]
        for label, payload, status in cases:
            resp = await http.post(f"{r}/campaigns", json=payload)
            check(f"refused: {label}", resp.status_code == status, f"{resp.status_code} {resp.text[:120]}")

        resp = await http.patch(f"{r}/campaigns/{ids['WEB10']}", json={**campaign_body(
            "Website chat button", "WEB10", objective="enquiries", source="website",
            welcome_text="Thanks for visiting our website{customer_name_comma}! Ask me about any saree.")})
        check("a campaign is edited", resp.status_code == 200 and resp.json()["name"] == "Website chat button",
              resp.text[:150])

        listed = (await http.get(f"{r}/campaigns", params={"q": "diwali"})).json()
        check("search finds a campaign by name", [c["code"] for c in listed] == ["DIW25"], listed)
        listed = (await http.get(f"{r}/campaigns", params={"q": "web1"})).json()
        check("search finds a campaign by code", [c["code"] for c in listed] == ["WEB10"])
        listed = (await http.get(f"{r}/campaigns", params={"state": "live"})).json()
        check("the status filter shows only live campaigns", sorted(c["code"] for c in listed) == ["DIW25", "WEB10"],
              [c["code"] for c in listed])
    w.ids = ids


# ================================================================ 2–3. link and QR


async def test_link_and_qr(w: World):
    print("\n2–3. The WhatsApp link and QR code, and opening them counts nothing")
    r = f"/api/v1/agents/{w.retail.id}/sales"
    async with w.http() as http:
        link = (await http.get(f"{r}/campaigns/{w.ids['DIW25']}/link")).json()
        check("the link is ready", link.get("ready"), link)
        url = urlparse(link.get("url") or "")
        check("it opens the shop's own number, digits only",
              url.scheme == "https" and url.netloc == "wa.me" and url.path == "/919876543210", link.get("url"))
        text = parse_qs(url.query).get("text", [""])[0]
        check("the pre-filled text arrives exactly, with the code", text == "Hi, I saw your Diwali offer (DIW25)",
              text)
        check("spaces and brackets are percent-encoded", "%20" in link["url"] and "%28DIW25%29" in link["url"],
              link["url"])

        tamil = cmp.whatsapp_link("+91 98765-43210", "வணக்கம் & offer? (DIW25)")
        q = parse_qs(urlparse(tamil).query)["text"][0]
        check("Tamil letters, & and ? survive the link", q == "வணக்கம் & offer? (DIW25)" and "&" not in
              tamil.split("?", 1)[1].replace("text=", ""), tamil)

        svg = await http.get(f"{r}/campaigns/{w.ids['DIW25']}/qr")
        check("the QR code comes back as an SVG", svg.status_code == 200 and svg.headers["content-type"]
              .startswith("image/svg+xml") and svg.text.lstrip().startswith("<svg"), svg.text[:80])
        import io

        import segno

        expected = io.BytesIO()
        segno.make(link["url"], error="m", micro=False).save(expected, kind="svg", scale=8, border=4,
                                                             xmldecl=False, svgns=True)
        check("the QR code encodes exactly the campaign link", svg.content == expected.getvalue())
        png = await http.get(f"{r}/campaigns/{w.ids['DIW25']}/qr", params={"format": "png", "download": "true"})
        check("a PNG download is offered with a file name", png.content[:8] == b"\x89PNG\r\n\x1a\n" and
              'filename="campaign-DIW25.png"' in png.headers.get("content-disposition", ""),
              png.headers.get("content-disposition"))

        realty = f"/api/v1/agents/{w.agents['realty'].id}/sales"
        made = (await http.post(f"{realty}/campaigns", json=campaign_body(
            "Site visit", "VIS01", objective="bookings"))).json()
        no_number = (await http.get(f"{realty}/campaigns/{made['id']}/link")).json()
        check("no connected number: no link, and a sentence saying what to do",
              not no_number["ready"] and "Channel config" in (no_number["reason"] or "") and no_number["url"] is None
              and no_number["prefilled_text"].endswith("(VIS01)"), no_number)
        resp = await http.get(f"{realty}/campaigns/{made['id']}/qr")
        check("no connected number: no QR code either", resp.status_code == 409)
        await http.delete(f"{realty}/campaigns/{made['id']}")

        stats = (await http.get(f"{r}/campaign-analytics")).json()
        diw = next(c for c in stats["campaigns"] if c["code"] == "DIW25")
        check("after opening the link and QR three times: still 0 enquiries", diw["enquiries"] == 0, diw)


# ================================================================ 4–6. arrival, welcome, prices, AI


async def test_arrival_by_code(w: World):
    print("\n4. A customer arrives with the pre-filled message: campaign welcome, buttons, no AI")
    chat = Chat(w, w.retail, "3001", name="Priya")
    w.priya = chat
    report, new = await chat.send("Hi, I saw your Diwali offer (DIW25)")
    check("one reply, the campaign's saved welcome",
          len(new) == 1 and (new[0].payload or {}).get("saved_message_name") == "Diwali welcome",
          [(m.dedupe_key, (m.payload or {}).get("saved_message_name")) for m in new])
    check("the welcome is personalised and names the business",
          new and new[0].body.startswith("Happy Diwali, Priya! 20% off all silk sarees at Kanchi Silks"),
          new and new[0].body)
    check("its buttons come from the saved-message builder",
          new and [b["title"] for b in (new[0].payload or {}).get("buttons", [])] ==
          ["Show silk sarees", "Talk to us"], new and new[0].payload)
    check("no AI was needed for an unchanged pre-filled message", report.ai_runs == 0)
    t = await chat.touches()
    check("the arrival is written down once, by code, as a new enquiry",
          len(t) == 1 and t[0].method == "code" and t[0].counts_as_enquiry and t[0].contact_was_new
          and t[0].campaign_state == "live" and str(t[0].campaign_id) == w.ids["DIW25"],
          [(x.method, x.counts_as_enquiry, x.campaign_state) for x in t])
    contact, conv = await chat.contact(), await chat.conversation()
    check("the customer's first source is the Diwali campaign",
          contact.acquisition_source == "campaign" and str(contact.acquisition_campaign_id) == w.ids["DIW25"])
    check("the chat is now in the Diwali campaign", str(conv.campaign_id) == w.ids["DIW25"])

    print("\n5. Campaign prices: the campaign's offer through the same pricing engine")
    llm = ScriptLLM(searcher("silk saree"))
    report, new = await chat.send("show me silk sarees", llm=llm)
    body = new[-1].body if new else ""
    check("the Diwali price is quoted: ₹4,800 − 20% = ₹3,840 (not the everyday 10%)", "₹3,840" in body, body)
    check("the second item too: ₹3,900 − 20% = ₹3,120", "₹3,120" in body, body)
    facts = ((new[-1].payload or {}).get("facts") or {}).get("offerings") if new else None
    check("the reply records which offer gave the price",
          facts and any(f.get("offer") == "Diwali ad 20%" for f in facts), facts)
    TRANSCRIPTS.append(f"Kanchi Silks (retail, seasonal discount) — DIW25\n  customer: Hi, I saw your Diwali offer "
                       f"(DIW25)\n  assistant: Happy Diwali, Priya! 20% off all silk sarees… [Show silk sarees] "
                       f"[Talk to us]\n  customer: show me silk sarees\n  assistant: {body}")

    plain = Chat(w, w.retail, "3002", name="Ravi")
    await plain.send("Hi")
    _, new = await plain.send("show me silk sarees", llm=ScriptLLM(searcher("silk saree")))
    body = new[-1].body if new else ""
    check("a customer who did not come through the campaign gets the everyday price (₹4,320)",
          "₹4,320" in body and "₹3,840" not in body, body)
    w.ravi = plain

    print("\n6. Campaign instructions sit below the hard rules and cannot make a price true")
    system = llm.calls[0][0]["content"]
    hard = system.find("HARD RULES")
    camp = system.find("Mention the Diwali gift wrap is free.")
    check("the AI is told which campaign the customer came through", "“Diwali”" in system, system[-600:])
    check("the campaign's instructions are below the hard rules", 0 <= hard < camp, (hard, camp))
    check("the featured items are named, with ids, for the AI to look up",
          "Kanchipuram silk saree, maroon (id " in system and w.ids["KS-101"] in system)
    check("the AI is told campaign instructions never make a price true",
          "never make a price, discount or promise true" in system)

    def greedy(messages, tools):
        result = last_tool(messages)
        if result is None:
            return tool("search_offerings", keywords="silk saree")
        return say("Special for you: maroon Kanchipuram silk at ₹2,400, 50% off!")

    _, new = await chat.send("any bigger discount?", llm=ScriptLLM(greedy))
    bodies = [m.body for m in new]
    check("an invented campaign price is never sent", not any("₹2,400" in (b or "") for b in bodies), bodies)

    # A campaign button still works through the saved-message builder.
    show = next(b for b in w.ids["welcome_buttons"] if b["title"] == "Show silk sarees")
    report, new = await chat.send(button=(show["id"], show["title"]), llm=ScriptLLM(searcher("silk saree")))
    check("the campaign welcome's AI button answers with the campaign price",
          report.ai_runs >= 1 and new and "₹3,840" in new[-1].body, [m.body for m in new])


async def test_ad_referral(w: World):
    print("\n7. A click-to-WhatsApp ad: attributed from Meta's referral, even when she edits the text")
    chat = Chat(w, w.retail, "3003", name="Meena")
    referral = {"source_type": "ad", "source_id": "AD-111", "source_url": "https://example.test/ad",
                "headline": "Diwali silk"}
    report, new = await chat.send("hello, is this available?", referral=referral,
                                  llm=ScriptLLM(lambda m, t: say("Yes! Which saree would you like?")))
    t = await chat.touches()
    check("attributed by the ad id, not by text", len(t) == 1 and t[0].method == "ad_referral"
          and t[0].matched == "AD-111" and str(t[0].campaign_id) == w.ids["DIW25"], [(x.method, x.matched) for x in t])
    conv = await chat.conversation()
    check("Meta's referral is kept on the chat, as before", (conv.referral or {}).get("source_id") == "AD-111")
    check("the chat is in the Diwali campaign", str(conv.campaign_id) == w.ids["DIW25"])
    w.meena = chat

    async with w.http() as http:
        resp = await http.post(f"/api/v1/agents/{w.retail.id}/sales/simulate",
                               json={"customer": "3010", "customer_name": "Sim", "text": "Hi", "ad_id": "AD-111"})
        sim = resp.json()
        async with async_session_factory() as db:
            touch = (await db.execute(select(SalesCampaignTouch).where(
                SalesCampaignTouch.conversation_id == uuid.UUID(sim["conversation_id"])))).scalar_one_or_none()
        check("the simulator can pretend an ad click too", resp.status_code == 200 and touch is not None
              and touch.method == "ad_referral", resp.text[:200])
        check("and the simulated ad customer gets the campaign welcome",
              sim["replies"] and sim["replies"][0]["body"].startswith("Happy Diwali"), sim["replies"][:1])


async def test_fallbacks(w: World):
    print("\n8. Unknown, expired, paused, not-started and archived codes fall back to the default assistant")
    default_welcome = "Vanakkam, {n}! Welcome to Kanchi Silks."

    chat = Chat(w, w.retail, "3020", name="Kavi")
    _, new = await chat.send("Hi (ZZZ99)")
    check("unknown code: the business's own welcome", [m.body for m in new] == [default_welcome.format(n="Kavi")],
          [m.body for m in new])
    check("unknown code: nothing is attributed", await chat.touches() == [])
    async with async_session_factory() as db:
        inbound = (await db.execute(select(SalesMessage).where(
            SalesMessage.conversation_id == chat.conversation_id, SalesMessage.direction == "in"))).scalars().all()
    check("unknown code: noted on the message for the owner",
          inbound and (inbound[0].payload or {}).get("unknown_campaign_code") == "ZZZ99", inbound[0].payload)
    contact = await chat.contact()
    check("unknown code: the customer is recorded as direct", contact.acquisition_source == "direct")

    for code, title, name, state in (("OLD24", "Last year's sale", "Anu", "expired"),
                                     ("POS77", "Paused poster", "Babu", "inactive"),
                                     ("PON26", "Pongal", "Chitra", "not_started")):
        c = Chat(w, w.retail, f"30{30 + len(name)}{code[-2:]}", name=name)
        # The old poster's message, unchanged: a greeting, so the ordinary welcome.
        _, new = await c.send(f"Hi, I saw your {title} offer ({code})")
        bodies = [m.body for m in new]
        check(f"{state} campaign: the default welcome, not the campaign's", bodies ==
              [default_welcome.format(n=name)], bodies)
        t = await c.touches()
        check(f"{state} campaign: recorded, but not as an enquiry", len(t) == 1 and not t[0].counts_as_enquiry
              and t[0].campaign_state == state, [(x.campaign_state, x.counts_as_enquiry) for x in t])
        conv = await c.conversation()
        check(f"{state} campaign: the chat is not put in it", conv.campaign_id is None)
        if code == "OLD24":
            _, new = await c.send("silk saree price?", llm=ScriptLLM(searcher("silk saree")))
            body = new[-1].body if new else ""
            check("expired campaign: its 50% offer is never given (₹4,320 everyday price instead of ₹2,400)",
                  "₹4,320" in body and "₹2,400" not in body, body)

    old_ad = Chat(w, w.retail, "3040", name="Deepa")
    _, new = await old_ad.send("Hi", referral={"source_type": "ad", "source_id": "AD-OLD"})
    t = await old_ad.touches()
    check("an old ad still running on Meta: recorded as expired, default welcome",
          len(t) == 1 and t[0].campaign_state == "expired" and [m.body for m in new] ==
          [default_welcome.format(n="Deepa")], ([m.body for m in new], [x.campaign_state for x in t]))


async def test_campaign_ends_while_thinking(w: World):
    print("\n9. A campaign that ends while the AI is thinking: its discount is not sent")
    async with w.http() as http:
        made = (await http.post(f"/api/v1/agents/{w.retail.id}/sales/campaigns", json=campaign_body(
            "Flash sale", "FLA55", welcome_text="Flash sale welcome", offer_ids=[w.ids["diwali_offer"]]))).json()
    chat = Chat(w, w.retail, "3050", name="Ezhil")
    await chat.send("Hi (FLA55)")
    calls = {"n": 0}

    async def racing(messages, tools):
        result = last_tool(messages)
        if result is None:
            return tool("search_offerings", keywords="maroon silk")
        calls["n"] += 1
        if calls["n"] == 1:
            async with async_session_factory() as db:
                await db.execute(update(SalesCampaign).where(SalesCampaign.id == uuid.UUID(made["id"]))
                                 .values(ends_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
                await db.commit()
        items = result.get("results") or []
        return say(f"The maroon silk is {money(items[0]['final_price'])}.") if items else say("None left.")

    report, new = await chat.send("maroon silk price?", llm=ScriptLLM(racing))
    sent = [m.body for m in new if m.sender == "ai"]
    check("the AI ran again once the campaign had ended", report.ai_runs == 2, report.ai_runs)
    check("only the everyday price was sent (₹4,320), never the flash price ₹3,840",
          sent == ["The maroon silk is ₹4,320."], sent)
    conv = await chat.conversation()
    check("the chat leaves the ended campaign", conv.campaign_id is None)


async def test_multiple_and_returning(w: World):
    print("\n10. Several campaigns at once; a returning customer through another campaign")
    web = Chat(w, w.retail, "3060", name="Farah")
    _, new = await web.send("Hi, I saw your Website chat button offer (WEB10)")
    check("the website campaign greets with its own text welcome",
          [m.body for m in new] == ["Thanks for visiting our website, Farah! Ask me about any saree."],
          [m.body for m in new])

    # Priya came through Diwali. Days later (same visit here) she taps the website button.
    _, new = await w.priya.send("Hi, I saw your Website chat button offer (WEB10)")
    check("Priya, already a customer, gets the website welcome",
          [m.body for m in new] == ["Thanks for visiting our website, Priya! Ask me about any saree."],
          [m.body for m in new])
    t = await w.priya.touches()
    last = t[-1]
    check("her new touch counts for the website campaign, as a returning customer",
          str(last.campaign_id) == w.ids["WEB10"] and last.counts_as_enquiry and not last.contact_was_new,
          [(str(x.campaign_id)[:8], x.counts_as_enquiry, x.contact_was_new) for x in t])
    contact = await w.priya.contact()
    check("her original source stays the Diwali campaign",
          str(contact.acquisition_campaign_id) == w.ids["DIW25"] and contact.acquisition_source == "campaign")
    conv = await w.priya.conversation()
    check("the chat is now in the website campaign", str(conv.campaign_id) == w.ids["WEB10"])
    _, new = await w.priya.send("silk saree price?", llm=ScriptLLM(searcher("silk saree")))
    body = new[-1].body if new else ""
    check("and the Diwali-only price no longer applies to her (₹4,320)", "₹4,320" in body and "₹3,840" not in body,
          body)

    # Ravi first wrote directly; later he arrives through Diwali.
    _, new = await w.ravi.send("Hi, I saw your Diwali offer (DIW25)")
    contact = await w.ravi.contact()
    check("a direct customer arriving later through a campaign stays 'direct' as first source",
          contact.acquisition_source == "direct" and contact.acquisition_campaign_id is None)
    check("but gets the campaign welcome now", new and new[0].body.startswith("Happy Diwali, Ravi"),
          [m.body for m in new])


async def test_duplicates(w: World):
    print("\n11. Duplicate webhooks and repeated codes do not inflate anything")
    chat = Chat(w, w.retail, "3070", name="Gita")
    wamid = f"wamid.DUP{uuid.uuid4().hex}"
    value = value_for(chat.wa_id, text="Hi (DIW25)", name="Gita", message_id=wamid)
    await chat.ingest(value)
    await chat.ingest(value)  # Meta delivers it again
    await chat.process()
    await chat.ingest(value)  # and once more, after it was handled
    await chat.process()
    await chat.process()  # a second worker picks the chat up too
    async with async_session_factory() as db:
        n_in = (await db.execute(select(func.count()).select_from(SalesMessage).where(
            SalesMessage.conversation_id == chat.conversation_id, SalesMessage.direction == "in"))).scalar_one()
    check("three deliveries of one message: stored once", n_in == 1, n_in)
    t = await chat.touches()
    check("and attributed once", len(t) == 1 and t[0].counts_as_enquiry, len(t))
    check("one welcome was sent", len(await chat.out()) == 1, len(await chat.out()))

    await chat.send("Is the maroon one there (DIW25)?",
                    llm=ScriptLLM(lambda m, t: say("Let me check that for you.")))
    t = await chat.touches()
    # Both arrive within one second, so order by enquiry flag, not by time.
    check("the same code again in the same visit: recorded, not a second enquiry",
          len(t) == 2 and sorted(x.counts_as_enquiry for x in t) == [False, True],
          [x.counts_as_enquiry for x in t])
    w.gita = chat


async def test_cross_tenant(w: World):
    print("\n12. Codes, ads and ids never cross between businesses")
    r_other = f"/api/v1/agents/{w.other.id}/sales"
    r = f"/api/v1/agents/{w.retail.id}/sales"
    chat = Chat(w, w.other, "3080", name="Hari")
    _, new = await chat.send("Hi (DIW25)")
    check("Kanchi Silks' code sent to another business: no touch there", await chat.touches() == [])
    check("and that business answers with its own welcome", [m.body for m in new] ==
          ["Vanakkam, Hari! Welcome to Other Silks."], [m.body for m in new])
    chat2 = Chat(w, w.other, "3081", name="Indu")
    await chat2.send("hello", referral={"source_type": "ad", "source_id": "AD-111"})
    check("Kanchi Silks' ad id sent to another business: no touch there", await chat2.touches() == [])

    async with w.http(w.acc_other) as http:
        resp = await http.post(f"{r_other}/campaigns", json=campaign_body("Their Diwali", "DIW25"))
        check("another business may use the same code for itself", resp.status_code == 201, resp.text[:150])
        theirs = resp.json()["id"]
        resp = await http.get(f"{r}/campaigns")
        check("another account cannot list this shop's campaigns", resp.status_code == 404)
        resp = await http.get(f"{r_other}/campaigns/{w.ids['DIW25']}")
        check("another account cannot open this shop's campaign through its own agent", resp.status_code == 404)
        resp = await http.post(f"{r_other}/campaigns", json=campaign_body(
            "Steal", "STE01", welcome_saved_message_id=w.ids["welcome"]))
        check("cannot use this shop's saved message as a welcome", resp.status_code == 422, resp.text[:120])
        resp = await http.post(f"{r_other}/campaigns", json=campaign_body("Steal", "STE02",
                                                                           offering_ids=[w.ids["KS-101"]]))
        check("cannot feature this shop's items", resp.status_code == 422)
        resp = await http.post(f"{r_other}/campaigns", json=campaign_body("Steal", "STE03",
                                                                           offer_ids=[w.ids["diwali_offer"]]))
        check("cannot attach this shop's offers", resp.status_code == 422)
        resp = await http.get(f"{r_other}/campaign-analytics")
        names = [c["code"] for c in resp.json()["campaigns"]]
        check("its analytics show only its own campaigns", names == ["DIW25"] and
              resp.json()["campaigns"][0]["campaign_id"] == theirs, names)

    chat3 = Chat(w, w.other, "3082", name="Jaya")
    await chat3.send("Hi (DIW25)")
    t = await chat3.touches()
    check("the other business's own DIW25 goes to its own campaign", len(t) == 1 and str(t[0].campaign_id) == theirs)

    async with w.http() as http:
        resp = await http.get(f"{r}/campaigns/{theirs}")
        check("this shop cannot open the other business's campaign", resp.status_code == 404)
        resp = await http.get(f"{r}/campaigns/{theirs}/qr")
        check("nor its QR code", resp.status_code == 404)


async def test_opt_out(w: World):
    print("\n13. A customer who said STOP gets no campaign promotion")
    chat = Chat(w, w.retail, "3090", name="Kala")
    await chat.send("Hi")
    await chat.send("STOP")
    _, new = await chat.send("Hi, I saw your Diwali offer (DIW25)")
    bodies = [m.body for m in new]
    check("no Diwali welcome or offer is sent after STOP", not any("Diwali" in (b or "") or "20%" in (b or "")
                                                                   for b in bodies), bodies)
    t = await chat.touches()
    check("her arrival is still recorded (it happened)", len(t) == 1)
    contact = await chat.contact()
    check("she stays opted out", contact.opted_out_at is not None)
    llm = ScriptLLM(searcher("silk saree"))
    _, new = await chat.send("silk price?", llm=llm)
    check("nothing automatic is sent to her", new == [], [m.body for m in new])
    check("and the AI is not even run (its answer could never be sent)", llm.calls == [], len(llm.calls))
    conv = await chat.conversation()
    check("a person is asked to reply instead (support, not marketing)",
          conv.needs_attention and "opting out" in (conv.attention_reason or ""), conv.attention_reason)
    _, new = await chat.send("START")
    contact = await chat.contact()
    # Phase 5: START lifts the STOP. It is not a yes to promotions for
    # someone who never gave one (consent.on_start).
    check("START lifts her STOP; it is not marketing consent she never gave",
          contact.opted_out_at is None and contact.marketing_opt_in_at is None, contact.marketing_opt_in_source)
    check("and she gets one confirmation", [m.body for m in new] ==
          ["Welcome back! You'll get messages from Kanchi Silks again. Reply STOP any time to stop."],
          [m.body for m in new])


async def test_no_campaign_default(w: World):
    print("\n14. With no campaign, nothing changes")
    chat = Chat(w, w.retail, "3100", name="Latha")
    _, new = await chat.send("Hi")
    check("the business welcome, exactly as in phase 2", [m.body for m in new] ==
          ["Vanakkam, Latha! Welcome to Kanchi Silks."], [m.body for m in new])
    check("no touch", await chat.touches() == [])
    contact = await chat.contact()
    check("the customer is recorded as direct", contact.acquisition_source == "direct")
    conv = await chat.conversation()
    check("the chat is in no campaign", conv.campaign_id is None)
    async with async_session_factory() as db:
        stamped = (await db.execute(select(func.count()).select_from(SalesMessage).where(
            SalesMessage.conversation_id == chat.conversation_id, SalesMessage.campaign_id.is_not(None))))
    check("no message is stamped with a campaign", stamped.scalar_one() == 0)
    prompt = ai_mod.sales_prompt(load_preset("retail_showroom"), customer_name="Latha", extra_instructions=None,
                                 fold_in_welcome=False)
    check("the AI prompt without a campaign mentions no campaign", "campaign" not in prompt.lower())


async def test_human_in_campaign(w: World):
    talk = next(b for b in w.ids["welcome_buttons"] if b["title"] == "Talk to us")
    await w.meena.send(button=(talk["id"], talk["title"]))


async def test_analytics(w: World):
    print("\n15. Analytics: every number matches what happened above")
    async with w.http() as http:
        # Every customer in this suite writes through Test chat (so nothing can
        # reach WhatsApp). Their numbers are therefore under data=test; the
        # default view is real customers only, and must show none of them.
        real = (await http.get(f"/api/v1/agents/{w.retail.id}/sales/campaign-analytics")).json()
        stats = (await http.get(f"/api/v1/agents/{w.retail.id}/sales/campaign-analytics",
                                params={"data": "test"})).json()
    real_diw = next(c for c in real["campaigns"] if c["code"] == "DIW25")
    check("default view is real customers only: Test chat enquiries are left out",
          real["data"] == "real" and real_diw["enquiries"] == 0 and real_diw["leads"] == 0
          and real["not_from_campaigns"]["messages_from_customers"] == 0, real_diw)
    check("the Test chat view says what it is", stats["data"] == "test" and "Test chat" in stats["data_note"])
    by = {c["code"]: c for c in stats["campaigns"]}
    diw, web = by["DIW25"], by["WEB10"]
    # DIW25 enquiries: Priya, Meena (ad), simulator (ad), Ravi (later), Gita, Kala (opted out, still wrote).
    check("Diwali: 6 enquiries (Priya, Meena by ad, the simulator ad, Ravi later, Gita, Kala)",
          diw["enquiries"] == 6, diw)
    check("Diwali: 6 different customers", diw["unique_customers"] == 6, diw["unique_customers"])
    check("Diwali: 4 new (first-ever message), 2 returning (Ravi and Kala wrote before)",
          diw["new_customers"] == 4 and diw["returning_customers"] == 2, (diw["new_customers"],
                                                                          diw["returning_customers"]))
    check("Diwali: the repeated code and redelivered webhook were not counted", diw["enquiries"] == 6)
    check("Diwali: three chats handed to a person (Priya's blocked invented price, Meena tapped 'Talk to us', "
          "Kala wrote in after STOP)", diw["needed_human"] == 3, diw)
    check("Diwali: 4 engaged (Priya, Meena, Gita and Kala wrote again; Ravi and the simulator did not)",
          diw["engaged_conversations"] == 4, diw["engaged_conversations"])
    check("Website: 2 enquiries (Farah new, Priya returning)",
          web["enquiries"] == 2 and web["new_customers"] == 1 and web["returning_customers"] == 1, web)
    check("Expired campaign: 0 enquiries, 2 ignored arrivals (code and old ad)",
          by["OLD24"]["enquiries"] == 0 and by["OLD24"]["ignored_arrivals"] == 2, by["OLD24"])
    check("Paused and not-started campaigns: 1 ignored arrival each",
          by["POS77"]["ignored_arrivals"] == 1 and by["PON26"]["ignored_arrivals"] == 1)
    check("every number has a written definition", set(stats["definitions"]) >= {
        "enquiries", "unique_customers", "new_customers", "returning_customers", "engaged_conversations",
        "messages_from_customers", "replies_sent", "needed_human", "ignored_arrivals"}, list(stats["definitions"]))
    check("it says plainly that enquiries are not sales", "not sales" in stats["note"])
    flat = json.dumps(stats).lower()
    check("no impressions, clicks, spend or ROI are invented",
          not any(w_ in flat for w_ in ('"impressions"', '"clicks"', '"spend"', '"roi"', "cost_per")))
    async with async_session_factory() as db:
        priya_in = (await db.execute(select(func.count()).select_from(SalesMessage).where(
            SalesMessage.agent_id == w.retail.id, SalesMessage.direction == "in",
            SalesMessage.campaign_id == uuid.UUID(w.ids["DIW25"])))).scalar_one()
    check("messages from customers match the stored rows", diw["messages_from_customers"] == priya_in,
          (diw["messages_from_customers"], priya_in))
    check("replies sent are counted from stored replies", diw["replies_sent"] >= diw["enquiries"], diw["replies_sent"])
    since = (await http_get_window(w, NOW + 365 * DAY))["campaigns"]
    check("a date window with nothing in it shows zeros", all(c["enquiries"] == 0 for c in since))


async def http_get_window(w, since):
    async with w.http() as http:
        return (await http.get(f"/api/v1/agents/{w.retail.id}/sales/campaign-analytics",
                               params={"since": since.isoformat(), "data": "test"})).json()


async def test_history_rules(w: World):
    print("\n16. History stays true: no delete or code change after customers used a campaign")
    r = f"/api/v1/agents/{w.retail.id}/sales"
    async with w.http() as http:
        resp = await http.delete(f"{r}/campaigns/{w.ids['DIW25']}")
        check("a used campaign cannot be deleted, only archived", resp.status_code == 409, resp.text)
        resp = await http.patch(f"{r}/campaigns/{w.ids['DIW25']}", json=campaign_body(
            "Diwali", "DIW26", welcome_saved_message_id=w.ids["welcome"], offer_ids=[w.ids["diwali_offer"]]))
        check("a used code cannot be changed", resp.status_code == 409, resp.text)
        resp = await http.delete(f"{r}/saved-messages/{w.ids['welcome']}")
        check("a saved message that greets a campaign cannot be deleted", resp.status_code == 409, resp.text)
        resp = await http.post(f"{r}/campaigns/{w.ids['DIW25']}/archive")
        check("archived", resp.status_code == 200 and resp.json()["state"] == "archived")
        listed = [c["code"] for c in (await http.get(f"{r}/campaigns")).json()]
        check("archived campaigns are hidden from the default list", "DIW25" not in listed, listed)
    chat = Chat(w, w.retail, "3110", name="Mala")
    _, new = await chat.send("Hi (DIW25)")
    check("an archived code falls back to the default welcome", [m.body for m in new] ==
          ["Vanakkam, Mala! Welcome to Kanchi Silks."], [m.body for m in new])
    async with w.http() as http:
        await http.post(f"{r}/campaigns/{w.ids['DIW25']}/restore")
        stats = (await http.get(f"{r}/campaign-analytics", params={"data": "test"})).json()
    diw = next(c for c in stats["campaigns"] if c["code"] == "DIW25")
    check("the history of an archived campaign is kept", diw["enquiries"] == 6, diw["enquiries"])


# ================================================================ 17. industries


INDUSTRY_CASES = [
    # key, offering, campaign, prefilled, question, keywords, expected price text
    ("retail", None, None, None, None, None, None),  # covered above (Diwali)
    ("realty", {"code": "CH-2BHK", "name": "2BHK flat, Velachery", "kind": "property", "category": "apartment",
                "price": "6500000"},
     {"name": "Velachery launch", "code": "VEL24", "objective": "bookings", "source": "facebook_ad",
      "welcome_text": "Thanks for your interest in our Velachery homes{customer_name_comma}! Ask me anything.",
      "ai_instructions": "Invite them for a site visit this Sunday."},
     "Hi, I want details of the Velachery flats", "2BHK price?", "2BHK", "₹6,500,000"),
    ("edu", {"code": "BFA-DS", "name": "Data Science diploma (6 months)", "kind": "course", "category": "diploma",
             "price": "45000"},
     {"name": "June admissions", "code": "ADM26", "objective": "enquiries", "source": "poster",
      "welcome_text": "Admissions are open{customer_name_comma}! Ask about any course.", "discount": "10"},
     "Hi, I'd like admission details", "data science fees?", "data science", "₹40,500"),
    # Free is a catalogue fact (price 0), not a discount: an offer is never
    # allowed to make something free (phase 2 pricing rule).
    ("soft", {"code": "Q-CONSULT", "name": "Free 30-minute consultation", "kind": "service",
              "category": "consulting", "price": "0"},
     {"name": "Free consultation", "code": "FREE30", "objective": "bookings", "source": "website",
      "welcome_text": "Book your free 30-minute consultation{customer_name_comma}!",
      "ai_instructions": "Offer to book a consultation slot this week."},
     "Hi, I want the free consultation", "consultation cost?", "consultation", "₹0"),
    ("salon", {"code": "G-FACIAL", "name": "Gold facial", "kind": "service", "category": "facial", "price": "2000"},
     {"name": "Wedding season", "code": "WED15", "objective": "promote_offer", "source": "instagram_ad",
      "welcome_text": "Wedding season glow{customer_name_comma}! 15% off facials.", "discount": "15"},
     "Hi, saw your wedding offer", "gold facial price?", "facial", "₹1,700"),
    ("gym", {"code": "IG-ANNUAL", "name": "Annual membership", "kind": "plan", "category": "membership",
             "price": "12000"},
     {"name": "New year fitness", "code": "FIT26", "objective": "launch", "source": "social_post",
      "welcome_text": "Start the year strong{customer_name_comma}! Joining fee waived this month.",
      "flat": "2000"},
     "Hi, I want to join", "annual membership price?", "annual", "₹10,000"),
    ("custom", {"code": "MT-100", "name": "Festival tiffin box (100 people)", "category": "catering",
                "price": "15000"},
     {"name": "Deepavali bulk orders", "code": "BULK100", "objective": "festival_orders", "source": "other",
      "welcome_text": "Planning a festival feast{customer_name_comma}? We cater 100+ guests.", "discount": "5"},
     "Hi, need catering for Deepavali", "festival tiffin box price?", "tiffin", "₹14,250"),
]


async def test_industries(w: World):
    print("\n17. Six industries and a custom business on one engine, through the API")
    for key, offering, camp, prefilled, question, keywords, expected in INDUSTRY_CASES:
        if offering is None:
            continue
        agent = w.agents[key]
        r = f"/api/v1/agents/{agent.id}/sales"
        async with w.http() as http:
            resp = await http.post(f"{r}/offerings", json=offering)
            if resp.status_code != 201:
                check(f"{agent.name}: item saved", False, resp.text[:200])
                continue
            oid = resp.json()["id"]
            offer_ids = []
            for kind, field in (("percent", "discount"), ("flat", "flat"), ("fixed_price", "fixed")):
                if field in camp:
                    o = await http.post(f"{r}/offers", json={
                        "name": f"{camp['name']} offer", "discount_type": kind, "value": camp[field],
                        "applies_to": {"offering_ids": [oid]}, "campaign_only": True})
                    offer_ids.append(o.json()["id"])
            body = {k: v for k, v in camp.items() if k not in ("discount", "flat", "fixed")}
            body.update(starts_at=(NOW - DAY).isoformat(), ends_at=(NOW + 20 * DAY).isoformat(),
                        prefilled_message=prefilled, offering_ids=[oid], offer_ids=offer_ids)
            resp = await http.post(f"{r}/campaigns", json=body)
            check(f"{agent.name}: campaign '{camp['name']}' created ({camp['objective']})",
                  resp.status_code == 201, resp.text[:200])
            made = resp.json()
        chat = Chat(w, agent, f"4{abs(hash(key)) % 1000:03d}", name="Nila")
        _, new = await chat.send(made["prefilled_message"])
        welcome = new[0].body if new else ""
        expected_welcome = camp["welcome_text"].replace("{customer_name_comma}", ", Nila")
        check(f"{agent.name}: the campaign welcome", welcome == expected_welcome, welcome)
        llm = ScriptLLM(searcher(keywords))
        _, new = await chat.send(question, llm=llm)
        answer = new[-1].body if new else ""
        check(f"{agent.name}: the campaign price from the pricing engine ({expected})", expected in answer, answer)
        check(f"{agent.name}: the AI is told about the campaign", camp["name"] in llm.calls[0][0]["content"])
        t = await chat.touches()
        check(f"{agent.name}: attributed to its own campaign", len(t) == 1 and str(t[0].campaign_id) == made["id"])
        plain = Chat(w, agent, f"5{abs(hash(key)) % 1000:03d}", name="Oviya")
        await plain.send("Hi")
        _, new = await plain.send(question, llm=ScriptLLM(searcher(keywords)))
        other = new[-1].body if new else ""
        if offer_ids:
            check(f"{agent.name}: without the campaign, no campaign price", expected not in other, other)
        else:
            # No discount in this campaign: the same price for everyone, and
            # what the campaign changes is the welcome and the AI's brief.
            check(f"{agent.name}: no campaign discount, same price for everyone", expected in other, other)
            check(f"{agent.name}: the campaign's own instructions reach the AI",
                  camp["ai_instructions"] in llm.calls[0][0]["content"])
        TRANSCRIPTS.append(f"{agent.name} ({key}) — {camp['code']}, objective {camp['objective']}\n"
                           f"  customer: {made['prefilled_message']}\n  assistant: {welcome}\n"
                           f"  customer: {question}\n  assistant: {answer}\n"
                           f"  (same question, no campaign): {other}")

    import inspect

    from app.services.sales import campaigns as campaigns_mod
    from app.services.sales import processor as processor_mod
    import ast

    def code_only(module) -> str:
        """The module's code without comments or docstrings (examples there are fine)."""
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body \
                    and isinstance(node.body[0], ast.Expr) and isinstance(getattr(node.body[0], "value", None),
                                                                          ast.Constant) \
                    and isinstance(node.body[0].value.value, str):
                node.body = node.body[1:] or [ast.Pass()]
        return ast.unparse(tree)

    source = code_only(campaigns_mod) + code_only(processor_mod)
    banned = ("saree", "flat", "course", "salon", "gym", "property", "real_estate", "retail", "membership",
              "admission", "diwali")
    found = [b for b in banned if re.search(rf"\b{b}\b", source, re.I)]
    check("no industry word in the campaign engine or the processor", not found, found)


# ================================================================


async def main() -> int:
    url = os.environ.get("DATABASE_URL", "") or get_settings().DATABASE_URL
    if "_test" not in url:
        sys.exit("Refusing to run: the database name must end in _test.")
    if ":6380" not in get_settings().REDIS_URL:
        sys.exit("Refusing to run: Redis must be the test Redis on port 6380.")
    w = World()
    await w.setup()
    try:
        await seed_retail(w)
        await test_link_and_qr(w)
        await test_arrival_by_code(w)
        await test_ad_referral(w)
        await test_fallbacks(w)
        await test_campaign_ends_while_thinking(w)
        await test_multiple_and_returning(w)
        await test_duplicates(w)
        await test_cross_tenant(w)
        await test_opt_out(w)
        await test_no_campaign_default(w)
        await test_human_in_campaign(w)
        await test_analytics(w)
        await test_history_rules(w)
        await test_industries(w)
    finally:
        await w.teardown()
    if os.environ.get("SALES_TRANSCRIPTS"):
        with open(os.environ["SALES_TRANSCRIPTS"], "w", encoding="utf-8") as fh:
            fh.write("\n\n".join(TRANSCRIPTS) + "\n")
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
