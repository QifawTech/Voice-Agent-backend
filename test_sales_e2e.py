"""
Sales Assistant, end to end: one customer's whole story, for seven businesses.

    python test_sales_e2e.py                       # checks only
    python test_sales_e2e.py --report out.md       # and write the story down

The problem: every part has its own tests, and every part can pass while the
whole does not work, because the parts were joined by test code. Here nothing
is joined by hand. The owner registers and logs in with a real token. Setup
goes through the same routes the dashboard calls. The customer's messages
arrive as webhook posts signed the way Meta signs them. The real worker class
picks them up from the Redis doorbell.

What is NOT real, and only this:
  - WhatsApp's network    RecordingSender remembers what would have been sent
  - Meta's template list  an httpx MockTransport answers the sync
  - the AI                a script with general rules (StandIn below). It uses
                          the real tools, so prices come from the database
  - email                 RecordingNotifier
  - 26 hours passing      this one customer's timestamps are moved back

So a pass here means "simulator-tested". It says nothing about how the real AI
model answers, or that Meta accepts the messages.

Six businesses use a ready-made preset; the seventh (a caterer) is set up from
nothing, with its own details, stages and rules.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testenv  # noqa: F401  Must precede every app import.

import httpx  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select, update  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.admin_user import AdminUser  # noqa: E402
from app.models.sales import SalesConversation, SalesLead, SalesMessage  # noqa: E402
from app.models.sales_automation import SalesFollowupRule  # noqa: E402
from app.models.whatsapp_template_status import WhatsAppTemplateStatus  # noqa: E402
from app.redis_client import close_redis, get_redis_sync, init_redis  # noqa: E402
from app.sales_worker import SalesWorker  # noqa: E402
from app.services import whatsapp_approvals  # noqa: E402
from app.services.sales import followups, queue  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402
from app.services.sales.notify import RecordingNotifier  # noqa: E402
from app.services.sales.sender import RecordingSender  # noqa: E402

RESULTS: list[tuple[str, bool]] = []
STORY: list[str] = []
APP_SECRET = "test-app-secret-of-this-business"
DAY = timedelta(days=1)
TODAY = datetime.now(timezone.utc).date()


def check(name: str, ok: bool, detail="") -> None:
    RESULTS.append((name, bool(ok)))
    STORY.append(f"- {'✓' if ok else '✗'} {name}")
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + ("" if ok else f"  — {detail}"))


# ================================================================ the seven businesses (test data only)

CATERER = {
    "lead_fields": [
        {"key": "event_date", "label": "Event date", "type": "date", "required_to_qualify": True},
        {"key": "guests", "label": "Guests", "type": "number", "required_to_qualify": True},
        {"key": "menu", "label": "Menu", "type": "choice", "options": ["veg", "non-veg"]},
    ],
    "pipeline_stages": [
        {"key": "enquiry", "label": "Enquiry"}, {"key": "quoted", "label": "Quote wanted"},
        {"key": "needs_human", "label": "Needs a person"},
        {"key": "advance_paid", "label": "Advance paid", "kind": "won"}, {"key": "dropped", "label": "Dropped", "kind": "lost"},
    ],
    "qualification_rules": [{"stage": "quoted", "all": [{"field": "event_date"}, {"field": "guests"}]}],
    "offering_kinds": ["menu package"],
}

ONLY = int(os.environ.get("E2E_ONLY", "0"))  # run a single business while working on this file
BUSINESSES = [
    dict(name="Kanchi Silks", preset="retail_showroom", kind="product", item="Maroon Kanjivaram silk saree", price="4800",
         ask="What is the price of the maroon kanjivaram saree?", date="visit_date",
         said={"product_interest": "silk saree", "budget": "5000", "visit_date": str(TODAY + 4 * DAY)},
         faq=("Exchange", "Exchange within 7 days with the bill."), faq_q="What is your exchange policy?",
         unknown="Can you courier to Madurai by Friday?"),
    dict(name="Chennai Homes", preset="real_estate", kind="property", item="2BHK flat in Velachery", price="6500000",
         ask="What is the price of the 2BHK flat in Velachery?", date="site_visit_date",
         said={"location": "Velachery", "budget": "7000000", "site_visit_date": str(TODAY + 5 * DAY)},
         faq=("Home loans", "We help with papers for home loans from all major banks."), faq_q="Do you help with home loans?",
         unknown="Is the builder registered with RERA?"),
    dict(name="Qode Studio", preset="software_services", kind="service", item="Billing app starter package", price="150000",
         ask="What is the price of the billing app starter package?", date="demo_date",
         said={"requirements": "billing app", "budget": "150000", "demo_date": str(TODAY + 4 * DAY)},
         faq=("Support", "Support is included for three months after launch."), faq_q="Is support included after launch?",
         unknown="Can you sign our NDA first?"),
    dict(name="Bright Future Academy", preset="education", kind="course", item="Data science weekend course", price="24000",
         ask="What is the price of the data science weekend course?", date="demo_class_date",
         said={"course_interest": "data science", "demo_class_date": str(TODAY + 3 * DAY)},
         faq=("Timings", "Weekend batches run on Saturday and Sunday mornings."), faq_q="What are the batch timings?",
         unknown="Is there a scholarship for girls?"),
    dict(name="Glow Salon", preset="appointment_services", kind="service", item="Bridal makeup package", price="18000",
         ask="What is the price of the bridal makeup package?", date=None,
         said={"service_wanted": "bridal makeup", "preferred_slot": "Saturday 10am"},
         faq=("Parking", "Free parking behind the salon."), faq_q="Is parking available there?",
         unknown="Do you come home for the bride?"),
    dict(name="Iron Gym", preset="memberships", kind="plan", item="Annual membership plan", price="9999",
         ask="What is the price of the annual membership plan?", date=None,
         said={"plan_interest": "annual plan", "trial_wanted": "yes"},
         faq=("Lockers", "Lockers are free for members."), faq_q="Are lockers free for members?",
         unknown="Can I freeze my membership for a month?"),
    dict(name="Madurai Tiffin Caterers", preset=None, kind="menu package", item="Wedding lunch menu package", price="350",
         ask="What is the price of the wedding lunch menu package?", date="event_date",
         said={"event_date": str(TODAY + 20 * DAY), "guests": "120", "menu": "veg"},
         faq=("Tasting", "A free tasting for four people before the event."), faq_q="Do you offer a tasting?",
         unknown="Do you bring your own serving staff?"),
]

META_TEMPLATE = {
    "id": "990011", "name": "checking_in", "language": "en", "status": "APPROVED", "category": "UTILITY",
    "parameter_format": "POSITIONAL", "components": [
        {"type": "BODY", "text": "Hi {{1}}, just checking in about your enquiry with {{2}}. Any questions?",
         "example": {"body_text": [["Priya", "Kanchi Silks"]]}},
        {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Yes, interested"},
                                        {"type": "QUICK_REPLY", "text": "Talk to someone"}]}]}


# ================================================================ a stand-in for the AI


class StandIn:
    """General rules. It names no business, product or industry, and it uses the real tools."""

    def __init__(self):
        self.labels: dict[str, str] = {}
        self.yes_no: set[str] = set()
        self.calls = 0
        self.seen: list[list[dict]] = []

    @staticmethod
    def _tool(name, **args):
        return {"content": None, "usage": {}, "tool_calls": [
            {"id": f"c{uuid.uuid4().hex[:6]}", "function_name": name, "arguments": json.dumps(args)}]}

    @staticmethod
    def _say(text):
        return {"content": text, "usage": {}, "tool_calls": []}

    async def chat_completion(self, messages, tools=None, tool_choice="auto", temperature=0.7, max_tokens=1024):
        self.calls += 1
        self.seen.append(messages)
        done: list[tuple[str, dict]] = []  # this turn's tool calls and their answers
        names: dict[str, str] = {}
        for m in messages:
            if m["role"] == "user":
                done, names = [], {}
            for tc in m.get("tool_calls") or []:
                names[tc["id"]] = tc["function"]["name"]
            if m["role"] == "tool":
                done.append((names.get(m["tool_call_id"], ""), json.loads(m["content"])))
        asked = next(m["content"] for m in reversed(messages) if m["role"] == "user").strip()
        last, got = done[-1] if done else ("", {})
        if last == "search_offerings" and got.get("results"):
            return self._tool("get_offering", offering_id=got["results"][0]["id"])
        if last == "get_offering":
            return self._say(f"{got['name']} is ₹{got['final_price']}. Would you like to know more?")
        if last == "get_business_info":
            found = got.get("answers") or []
            if found and got.get("matched", True) is not False:
                return self._say(found[0].get("answer") or found[0].get("body") or found[0]["title"])
            return self._tool("request_human_support", question=asked, reason="No saved answer covers this.")
        if last == "request_human_support":
            return self._say("I've asked the team. They will reply here.")
        if last == "save_customer_details":
            return self._say("Noted, thank you! The team will confirm. Anything else I can help with?")
        low = asked.lower()
        if low.startswith("my details"):
            pairs = re.findall(r"([^:,]+):\s*([^,]+)", asked.split(" - ", 1)[-1])
            details = {self.labels[k.strip().lower()]: v.strip() for k, v in pairs if k.strip().lower() in self.labels}
            return self._tool("save_customer_details", details={
                k: ({"yes": True, "no": False}.get(v.lower(), v) if k in self.yes_no else v) for k, v in details.items()})
        if "price" in low:
            return self._tool("search_offerings", keywords=re.sub(r"(?i)what is the price of (the )?|\?", "", asked))
        if asked.endswith("?"):
            return self._tool("get_business_info", question=asked)
        return self._say("Lovely! We can pick up where we left off. What would you like to know?")


# ================================================================ the customer's phone


class Phone:
    """Sends the customer's messages to our webhook, signed as Meta signs them."""

    def __init__(self, http, *, pid: str, waba: str, wa_id: str, name: str):
        self.http, self.pid, self.waba, self.wa_id, self.name = http, pid, waba, wa_id, name

    async def _post(self, value: dict, *, secret=APP_SECRET, twice=False):
        body = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": self.waba, "changes": [
            {"field": "messages", "value": {"messaging_product": "whatsapp", "metadata": {
                "phone_number_id": self.pid, "display_phone_number": "919876543210"}, **value}}]}]}).encode()
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        for _ in range(2 if twice else 1):
            r = await self.http.post("/api/v1/webhooks/whatsapp", content=body,
                                     headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})
        return r

    async def say(self, text=None, *, tap=None, quick=None, context=None, secret=APP_SECRET, twice=False):
        msg = {"from": self.wa_id, "id": f"wamid.E{uuid.uuid4().hex}", "timestamp": str(int(datetime.now().timestamp()))}
        if tap:
            msg.update(type="interactive", interactive={"type": "button_reply", "button_reply": {
                "id": tap["id"], "title": tap["title"]}})
        elif quick:
            msg.update(type="button", button=quick)
        else:
            msg.update(type="text", text={"body": text})
        if context:
            msg["context"] = {"from": self.pid, "id": context}
        STORY.append(f"\n**{self.name}:** " + (f"*taps* “{(tap or {}).get('title') or (quick or {}).get('text')}”"
                                              if tap or quick else text))
        return await self._post({"contacts": [{"wa_id": self.wa_id, "profile": {"name": self.name}}],
                                 "messages": [msg]}, secret=secret, twice=twice)

    async def receipts(self, wamid: str, *statuses: str):
        for s in statuses:
            await self._post({"statuses": [{"id": wamid, "status": s, "recipient_id": self.wa_id,
                                            "timestamp": str(int(datetime.now().timestamp()))}]})


# ================================================================ one business's story


async def story(http, api, worker, sender, notifier, llm, b: dict, n: int, s: str) -> None:
    print(f"\n{n}. {b['name']}" + ("" if b["preset"] else " (set up from nothing, no preset)"))
    STORY.append(f"\n## {n}. {b['name']}" + ("" if b["preset"] else " (own setup, no preset)") + "\n")
    pid, waba = f"pid-e2e-{n}-{s}", f"waba-e2e-{n}-{s}"

    # ---- the owner sets the business up
    r = await http.post("/api/v1/agents", json={"type": "sales", "name": b["name"], "slug": f"e2e-{n}-{s}"}, headers=api)
    agent_id = r.json()["id"]
    base = f"/api/v1/agents/{agent_id}/sales"

    async def call(method, path, ok=(200, 201), **kw):
        resp = await http.request(method, path if path.startswith("/api") else base + path, headers=api, **kw)
        assert resp.status_code in ok, f"{method} {path}: {resp.status_code} {resp.text[:400]}"
        return resp.json() if resp.content else None

    await call("PUT", f"/api/v1/agents/{agent_id}/channel-settings/whatsapp", json={"is_enabled": True, "values": {
        "phone_number_id": pid, "business_account_id": waba, "display_number": "+91 98765 43210",
        "access_token": "EAA-test-only", "app_secret": APP_SECRET}})
    if b["preset"]:
        await call("POST", "/settings/apply-preset", json={"preset": b["preset"]})
    cfg = (await call("GET", "/settings"))["config"]
    if not b["preset"]:
        cfg = {**load_preset("generic").model_dump(mode="json"), **CATERER}
    cfg["business"] = {**cfg["business"], "name": b["name"], "address": "12 Main Road", "opening_hours": "10am to 8pm"}
    cfg["automation"] = {**cfg.get("automation", {}), "quiet_start": "00:00", "quiet_end": "00:00"}
    cfg.update(notify_on_escalation=True, notify_email="owner@example.test")
    view = await call("PUT", "/settings", json={"config": cfg})
    cfg = view["config"]
    labels = {f["key"]: f["label"] for f in cfg["lead_fields"]}
    stages = {x["key"]: x for x in cfg["pipeline_stages"]}
    llm.labels = {v.lower(): k for k, v in labels.items()}
    llm.yes_no = {f["key"] for f in cfg["lead_fields"] if f["type"] == "boolean"}
    check("The owner creates the assistant, connects its WhatsApp number and saves the business's details",
          view["whatsapp_ready"] and view["config"]["business"]["name"] == b["name"], view.get("whatsapp_reason"))

    item = await call("POST", "/offerings", json={"kind": b["kind"], "name": b["item"], "price": b["price"], "stock_qty": 5})
    await call("POST", "/knowledge", json={"kind": "faq", "title": b["faq"][0], "body": b["faq"][1]})
    hours = await call("POST", "/saved-messages", json={"name": "Opening hours", "body": "We are open 10am to 8pm, every day."})
    welcome = await call("POST", "/saved-messages", json={
        "name": "Welcome", "body": "Vanakkam {customer_name}! Welcome to {business_name}. How can we help?", "buttons": [
            {"title": "Opening hours", "action": {"type": "send_saved_message", "saved_message_id": hours["id"]}},
            {"title": "Ask a question", "action": {"type": "ask_ai"}},
            {"title": "Talk to a person", "action": {"type": "request_human"}}]})
    nudge = await call("POST", "/saved-messages", json={"name": "Gentle nudge", "body": "Any questions? Happy to help."})
    synced = await call("POST", "/templates/sync")
    mapping = (await call("PUT", "/templates/mapping", json={
        "name": "checking_in", "language": "en", "variables": {"body.1": {"source": "customer.name", "fallback": "there"},
                                                               "body.2": {"source": "business.name"}},
        "button_actions": {"0": {"type": "ask_ai"}, "1": {"type": "request_human"}}}))["mapping"]
    camp = await call("POST", "/campaigns", json={
        "name": "Instagram reel", "code": f"REEL{n}", "objective": cfg["campaign_objectives"][0]["key"], "source": "social_post",
        "starts_at": (datetime.now(timezone.utc) - DAY).isoformat(), "ends_at": (datetime.now(timezone.utc) + 30 * DAY).isoformat(),
        "prefilled_message": "Hi! I saw your Instagram reel", "welcome_saved_message_id": welcome["id"],
        "offering_ids": [item["id"]]}, ok=(200, 201))
    link = await call("GET", f"/campaigns/{camp['id']}/link")
    rule = await call("POST", "/followup-rules", json={
        "name": "Silent for a day", "enabled": True, "trigger": "no_reply", "delay_minutes": 60, "purpose": "service",
        "saved_message_id": nudge["id"], "template_id": mapping["id"], "max_attempts": 1,
        "quiet_start": "00:00", "quiet_end": "00:00"})
    first_text = parse_qs(urlparse(link["url"]).query)["text"][0]
    check("Catalogue, saved messages with buttons, a synced Meta template, a campaign link and a follow-up rule are in "
          "place", synced["approved"] == 1 and link["ready"] and link["url"].startswith("https://wa.me/919876543210?text=")
          and rule["enabled"], (synced, link))
    STORY.append(f"\nCampaign link: `{link['url']}`")

    # ---- the customer
    phone = Phone(http, pid=pid, waba=waba, wa_id=f"9198{n}{uuid.uuid4().int % 10**7:07d}", name="Priya")
    cid = None

    async def turn(**kw) -> list[SalesMessage]:
        """The customer writes; the worker hears the doorbell; what we answered."""
        nonlocal cid
        before = {m.id for m in await messages()} if cid else set()
        r = await phone.say(**kw)
        assert r.status_code == 200, r.status_code
        while (rung := await queue.pop(worker.redis, timeout=1)) is not None:
            cid = rung
            await worker.handle(rung)
        new = [m for m in await messages() if m.id not in before and m.direction == "out"]
        for m in new:
            who = {"ai": "AI", "rule": "Fixed message", "human": "Owner", "system": "System"}.get(m.sender, m.sender)
            btn = (m.payload or {}).get("buttons") or []
            STORY.append(f"> *{who}:* {(m.body or '').replace(chr(10), ' ')}"
                         + (f" [{' | '.join(x['title'] for x in btn)}]" if btn else ""))
        return new

    async def messages() -> list[SalesMessage]:
        async with async_session_factory() as db:
            return list((await db.execute(select(SalesMessage).where(SalesMessage.conversation_id == uuid.UUID(cid))
                                          .order_by(SalesMessage.created_at, SalesMessage.id))).scalars().all())

    async def lead() -> dict:
        d = await call("GET", f"/inbox/{cid}")
        return await call("GET", f"/leads/{d['lead']['id']}")

    r = await phone.say(first_text, secret="not-the-secret")
    check("A message with a wrong signature is refused and nothing is stored", r.status_code == 403
          and await worker.redis.llen(queue.QUEUE_KEY) == 0, r.status_code)
    STORY.pop(-2)
    out = await turn(text=first_text, twice=True)
    check("Priya taps the campaign link and sends its text (Meta delivers it twice): one welcome, with buttons",
          len(out) == 1 and "Vanakkam Priya!" in out[0].body and len(out[0].payload["buttons"]) == 3,
          [(m.sender, m.body) for m in out])
    d = await lead()
    check("A lead opens at the business's own first stage, credited to the campaign",
          d["stage"] == cfg["pipeline_stages"][0]["key"] and "Instagram reel" in json.dumps(d), (d["stage"]))
    calls = llm.calls
    out = await turn(tap=out[0].payload["buttons"][0], context=out[0].wa_message_id)
    check("She taps “Opening hours”: the saved message answers, with no AI", len(out) == 1
          and "10am to 8pm" in out[0].body and llm.calls == calls, [m.body for m in out])
    out = await turn(text=b["ask"])
    price = f"{float(b['price']):.2f}".rstrip("0").rstrip(".")
    said_price = re.sub(r"[,\s]", "", out[-1].body if out else "")
    check(f"She asks a price: the AI looks it up and quotes the database's ₹{price}", bool(out) and out[-1].sender == "ai"
          and f"₹{price}" in said_price, [m.body for m in out])
    out = await turn(text=b["faq_q"])
    check("She asks a question the business has answered before: the saved answer is used", bool(out)
          and b["faq"][1] in out[-1].body, [m.body for m in out])
    out = await turn(text="My details - " + ", ".join(f"{labels[k]}: {v}" for k, v in b["said"].items()))
    d = await lead()
    known = {f["key"]: f for f in d["fields"] if f["value"] is not None}
    check(f"Her requirements are captured and the business's own rules move the lead to “{stages[d['stage']]['label']}”",
          set(b["said"]) <= set(known) and d["stage"] != cfg["pipeline_stages"][0]["key"], (d["stage"], known))
    if d["qualified"] is not None:
        check("The lead is qualified", d["qualified"] is True, d["qualified"])
    if b["date"]:
        check("The date she asked for is recorded as what she said, not as confirmed",
              known[b["date"]]["source"] == "customer", known[b["date"]])
    mails = len(notifier.sent)
    out = await turn(text=b["unknown"])
    d2 = await call("GET", f"/inbox/{cid}")
    opened = [e for e in d2["escalations"] if e["status"] == "open"]
    check("She asks something nobody has answered: it goes to the owner once, with one email", len(opened) == 1
          and len(notifier.sent) == mails + 1 and b["unknown"] in notifier.sent[-1]["body"], (len(opened), notifier.sent[mails:]))
    last = out[-1]
    await phone.receipts(last.wa_message_id, "sent", "delivered", "read")
    check("WhatsApp's delivery and read receipts are recorded", next(m for m in await messages() if m.id == last.id).status == "read")
    check("Every reply left through this business's own number", {x["phone_number_id"] for x in sender.sent[-len(out):]} == {pid})

    # ---- silence
    await silence(cid, 26)
    STORY.append("\n*26 hours pass. Priya does not write.*")
    before = {m.id for m in await messages()}
    ran = await followups.run(async_session_factory, now=datetime.now(timezone.utc), redis=worker.redis)
    while (rung := await queue.pop(worker.redis, timeout=1)) is not None:
        await worker.handle(rung)
    tpl = [m for m in await messages() if m.id not in before]
    sent_wire = (tpl[0].payload["wire"] if tpl else {})
    check("The scheduler sends one follow-up. Her 24-hour window has closed, so it is the approved template",
          len(tpl) == 1 and tpl[0].status == "sent" and sent_wire.get("type") == "template"
          and sent_wire["template"]["name"] == "checking_in", (ran, [(m.status, m.error, m.body) for m in tpl]))
    STORY.append(f"> *Follow-up template:* {tpl[0].body}")
    quick = next(x for x in sent_wire["template"]["components"] if x.get("sub_type") == "quick_reply"
                 and str(x["index"]) == "0")["parameters"][0]["payload"]
    out = await turn(quick={"payload": quick, "text": "Yes, interested"}, context=tpl[0].wa_message_id)
    context = json.dumps(llm.seen[-1], ensure_ascii=False)
    fu = (await call("GET", "/followups", params={"status": "sent"}))["followups"]
    check("She taps “Yes, interested”: the AI carries on, and it can see the earlier chat, her details and the template",
          bool(out) and out[-1].sender == "ai" and "Sent the approved template" in context and b["ask"] in context
          and all(str(v) in context for k, v in b["said"].items() if k in ("product_interest", "location", "guests")),
          [m.body for m in out])
    check("The follow-up is credited with her reply, as exact (WhatsApp named the message)",
          len(fu) == 1 and fu[0]["reply_match"] == "exact", fu)

    # ---- the owner
    await call("POST", f"/inbox/{cid}/takeover")
    sent = await call("POST", f"/inbox/{cid}/messages", json={
        "kind": "text", "text": "Hi Priya, this is Lakshmi. Yes, we can do that for you.", "client_id": uuid.uuid4().hex})
    while (rung := await queue.pop(worker.redis, timeout=1)) is not None:
        await worker.handle(rung)
    await worker.handle(cid)
    mine = next(m for m in await messages() if str(m.id) == sent["message"]["id"])
    STORY.append(f"\n*The owner takes the chat over.*\n> *Owner:* {mine.body}")
    check("The owner takes over and replies by hand, from the business's number", mine.status == "sent"
          and mine.sender == "human", (mine.status, mine.error))
    calls = llm.calls
    out = await turn(text="Thank you! That works for me.")
    check("She answers while the owner has the chat: the assistant stays quiet", not out and llm.calls == calls,
          [m.body for m in out])
    await call("POST", f"/escalations/{opened[0]['id']}/resolve", json={"note": "Answered by hand"})
    lead_id = (await call("GET", f"/inbox/{cid}"))["lead"]["id"]
    if b["date"]:
        done = await call("PATCH", f"/leads/{lead_id}", json={"confirm": [b["date"]]})
        check("The owner confirms her date; only now is it a confirmed one",
              next(f for f in done["fields"] if f["key"] == b["date"])["source"] == "owner")
    await call("POST", f"/inbox/{cid}/resume")
    won = next(x for x in cfg["pipeline_stages"] if x["kind"] == "won")
    done = await call("POST", f"/leads/{lead_id}/stage", json={"stage": won["key"], "won_value": b["price"]})
    STORY.append(f"\n*The owner marks the lead “{won['label']}”.*")
    check(f"The owner marks the sale (“{won['label']}”). Nothing else could", done["stage_kind"] == "won")

    # ---- the numbers
    until = (datetime.now(timezone.utc) + DAY).isoformat()
    since = (datetime.now(timezone.utc) - 7 * DAY).isoformat()
    ov = await call("GET", "/overview", params={"since": since, "until": until})
    test = await call("GET", "/overview", params={"since": since, "until": until, "data": "test"})
    c = next(x for x in ov["campaigns"] if x["name"] == "Instagram reel")
    check("The Overview tells the same story: 1 enquiry from the campaign, 1 lead, 1 won, 1 follow-up sent and answered",
          (ov["leads"]["total_leads"], ov["leads"]["won"], c["enquiries"], c["leads"], c["confirmed_conversions"],
           ov["followups"]["sent"], ov["followups"]["replied_exact"]) == (1, 1, 1, 1, 1, 1, 1) and ov["attention_total"] == 0,
          (ov["leads"], c, ov["followups"], ov["attention_total"]))
    check("The Test chat numbers stay at zero: she is a real customer here", test["leads"]["total_leads"] == 0
          and test["followups"]["sent"] == 0)


async def silence(cid: str, hours: float) -> None:
    """Move this chat's own clock back, and its business's rule with it, as if `hours` had passed."""
    d = timedelta(hours=hours)
    async with async_session_factory() as db:
        c = await db.get(SalesConversation, uuid.UUID(cid))
        for f in ("last_inbound_at", "last_outbound_at", "last_processed_inbound_at"):
            if getattr(c, f):
                setattr(c, f, getattr(c, f) - d)
        lead = await db.get(SalesLead, c.lead_id)
        lead.stage_changed_at -= d
        lead.created_at -= d
        await db.execute(update(SalesMessage).where(SalesMessage.conversation_id == c.id).values(
            created_at=SalesMessage.created_at - d, sent_at=SalesMessage.sent_at - d,
            received_at=SalesMessage.received_at - d))
        await db.execute(update(SalesFollowupRule).where(SalesFollowupRule.agent_id == c.agent_id).values(
            active_since=SalesFollowupRule.active_since - d))
        await db.commit()


# ================================================================ main


def meta_list(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET" and "message_templates" in str(request.url), "a sync only reads"
    return httpx.Response(200, json={"data": [META_TEMPLATE]})


async def main() -> int:
    from app.main import app

    s = uuid.uuid4().hex[:8]
    await init_redis()
    redis = get_redis_sync()
    await redis.delete(queue.QUEUE_KEY)
    sender, notifier, llm = RecordingSender(), RecordingNotifier(), StandIn()
    worker = SalesWorker(redis=redis, sender=sender, llm=llm, notifier=notifier, name=f"e2e-{s}")
    real_client = whatsapp_approvals.httpx.AsyncClient

    class MetaStandIn(real_client):
        def __init__(self, **kw):
            super().__init__(transport=httpx.MockTransport(meta_list), **kw)

    email, account_id = f"owner-e2e-{s}@example.com", None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://e2e") as http:
            print("\n0. The owner signs up")
            r1 = await http.post("/api/v1/auth/register", json={"email": email, "password": "Lakshmi-test-2026!",
                                                               "full_name": "Lakshmi"})
            r2 = await http.post("/api/v1/auth/login", json={"email": email, "password": "Lakshmi-test-2026!"})
            api = {"Authorization": f"Bearer {r2.json()['access_token']}"}
            r3 = await http.post("/api/v1/accounts", json={"name": f"E2E {s}", "slug": f"e2e-{s}"}, headers=api)
            account_id = r3.json().get("id")
            # This story runs seven sales agents on one account. New accounts
            # start on Starter (one agent), so put this one on Pro.
            if account_id:
                async with async_session_factory() as db:
                    await db.execute(update(Account).where(Account.id == uuid.UUID(account_id)).values(plan="pro"))
                    await db.commit()
            STORY.append("\n## 0. The owner signs up\n")
            check("The owner registers, logs in and creates an account", (r1.status_code, r2.status_code, r3.status_code)
                  == (201, 200, 201), (r1.text[:200], r2.status_code, r3.text[:300]))
            r = await http.get("/api/v1/agents")
            check("Without the login token, nothing is shown", r.status_code in (401, 403), r.status_code)
            whatsapp_approvals.httpx.AsyncClient = MetaStandIn
            for n, b in enumerate(BUSINESSES[:ONLY or None], 1):
                try:
                    await story(http, api, worker, sender, notifier, llm, b, n, s)
                except Exception as exc:  # noqa: BLE001
                    import traceback

                    traceback.print_exc()
                    check(f"{b['name']}: the story ran to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        whatsapp_approvals.httpx.AsyncClient = real_client
        async with async_session_factory() as db:
            if account_id:
                await db.execute(delete(Account).where(Account.id == uuid.UUID(account_id)))
            await db.execute(delete(AdminUser).where(AdminUser.email == email))
            await db.execute(delete(WhatsAppTemplateStatus).where(
                WhatsAppTemplateStatus.business_account_id.like(f"waba-e2e-%-{s}")))
            await db.commit()
        await close_redis()
    passed = sum(ok for _, ok in RESULTS)
    failed = len(RESULTS) - passed
    if "--report" in sys.argv:
        path = sys.argv[sys.argv.index("--report") + 1]
        with open(path, "w", encoding="utf-8") as f:
            f.write(REPORT_HEAD.format(when=f"{datetime.now(timezone.utc):%d %b %Y %H:%M}", passed=passed, failed=failed,
                                       sent=len(sender.sent), calls=llm.calls, mails=len(notifier.sent)))
            f.write("\n".join(STORY) + "\n")
        print(f"\nWrote {path}")
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


REPORT_HEAD = """# Sales Assistant: end-to-end dry run, seven businesses

Run {when} UTC by `python test_sales_e2e.py --report <file>`, against the throwaway test database.

**Result: {passed} checks passed, {failed} failed.**

## What this run is, and is not

A real shop's day has many joints: a link, a webhook, a worker, a scheduler, an owner. Each can be fine alone and still
not fit the next. This run follows one customer, Priya, through all of them, seven times, for seven kinds of business.

| Part | In this run |
|---|---|
| Sign-up, login, every setup screen's route | Real |
| Customer messages | Real webhook route, signed as Meta signs them |
| Worker, scheduler steps, database, Redis | Real code, test database |
| Sending to WhatsApp | **Recorded, not sent** ({sent} messages) |
| Meta's template list | **Stand-in** |
| The AI | **Stand-in** with general rules ({calls} calls). It uses the real tools, so prices come from the database |
| Owner emails | **Recorded, not sent** ({mails}) |
| 26 hours of silence | This one chat's timestamps moved back |

So this proves the parts fit together ("simulator-tested"). It does **not** show how the real AI model answers, or that
Meta accepts these messages. Those are in the live validation plan.
"""


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
