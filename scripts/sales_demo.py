"""
Sales Assistant demo: three pretend businesses, an offline stand-in for the
AI, and scripted dry runs.

The problem it solves
---------------------
To see the Sales Assistant work for a saree shop, a builder and a software
firm, someone needs three businesses with real-looking catalogues, offers,
answers, photos and a welcome with buttons. Typing that in by hand every time
is slow, and doing it in the development database would mix demo rows into
real data. Calling the real AI for every check also costs money and is never
the same twice.

So this script only ever works on the throwaway test database (it imports
testenv.py, which points at `.env.test`, refuses any database whose name does
not end in `_test`, and blocks every network connection off this machine).
Nothing here can reach WhatsApp, DeepSeek or a real customer.

Commands
--------
    python scripts/sales_demo.py seed       # (re)create the three demo businesses and a login
    python scripts/sales_demo.py serve      # the API on :8001 with the offline AI, for the dashboard
    python scripts/sales_demo.py dry-run    # scripted chats for all three; writes a transcript

Demo login, for the local test database only (test values, not secrets):
    email:    sales-demo@example.com
    password: sales-demo-only-1

The offline AI ("DemoLLM") is a small rule-based stand-in for DeepSeek. It
does what a well-behaved model does with the same tools: search the catalogue
with the customer's words and budget, look up the business's saved answers,
and pass to the owner what it cannot find. Every fact still comes from the
real tools, prices still come from the real pricing code, and the real
guard still checks every figure. It is not a measure of how good DeepSeek's
wording is; a live run needs ALLOW_LIVE_CALLS=1 and is a separate step.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import struct
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import testenv  # noqa: E402,F401  Must precede every app import.

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.middleware.auth import get_current_user  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.admin_user import AdminUser  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.sales import SalesSettings  # noqa: E402
from app.services.sales import ai as ai_mod  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402
from app.services.security import hash_password  # noqa: E402

DEMO_SLUG = "sales-demo"
DEMO_EMAIL = "sales-demo@example.com"
DEMO_PASSWORD = "sales-demo-only-1"  # test value for the local test database only


# ================================================================ an offline stand-in for the AI


def _num(text: str) -> float | None:
    """'5000', '5,000', '80 lakh', '1.2 cr', '45k' -> a number of rupees."""
    m = re.search(r"(?:under|below|within|upto|up to|less than|max|budget)\s*(?:rs\.?|₹|inr)?\s*([\d,.]+)\s*(lakhs?|l|crores?|cr|k)?\b",
                  text, re.I)
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    unit = (m.group(2) or "").lower()
    return value * (100000 if unit.startswith("l") else 10000000 if unit.startswith("c") else 1000 if unit == "k" else 1)


def _rupees(value) -> str:
    if value in (None, "", "on request"):
        return "price on request"
    v = float(value)
    if v >= 100000:
        return f"₹{v / 100000:g} lakh"
    return f"₹{v:,.0f}" if v == int(v) else f"₹{v:,.2f}"


# What a model does when it "uses English keywords": the few everyday words
# customers here use for common questions. Generic, not about any industry.
REWORD = {"timings": "hours open", "timing": "hours open", "time": "hours open", "evlo": "price",
          "courier": "delivery", "ship": "delivery", "shipping": "delivery", "loans": "loan", "loan": "loan",
          "technologies": "technologies", "tech": "technologies", "stack": "technologies"}


def _english(text: str) -> str:
    words = re.findall(r"[\w₹,.]+", text.lower())
    return " ".join(REWORD.get(w, w) for w in words)


INFO_WORDS = ("open", "time", "timing", "hours", "address", "where", "location", "deliver", "delivery",
              "return", "exchange", "refund", "pay", "payment", "upi", "emi", "loan", "technolog", "stack",
              "support", "warranty", "maintenance", "visit", "parking")
ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "last": -1}


class DemoLLM:
    """Generic rules only: no industry, product or business is named here."""

    def __init__(self):
        self.calls = 0

    async def chat_completion(self, messages, tools=None, tool_choice="auto", temperature=0.7, max_tokens=1024):
        self.calls += 1
        tool_msgs = []
        for m in reversed(messages):
            if m.get("role") == "user":
                break
            if m.get("role") == "tool":
                tool_msgs.insert(0, json.loads(m["content"]))
        customer = next(m["content"] for m in reversed(messages) if m.get("role") == "user")
        text = customer.lower()
        names = {t["function"]["name"] for t in tools or []}
        if not tool_msgs:
            return self._first_step(messages, text, _english(customer), names)
        return self._answer(tool_msgs[-1], text)

    def _first_step(self, messages, text, customer, names):
        tapped = re.match(r"\[customer tapped button “(.+)”\]", text)
        if tapped:
            return _say("Happy to help! What are you looking for, and roughly what budget?")
        notes = [m["content"] for m in messages if m.get("role") == "system"
                 and "Items behind your previous reply" in (m.get("content") or "")]
        recent = json.loads(notes[-1][notes[-1].index("["):]) if notes else []
        idx = next((i for w, i in ORDINALS.items() if re.search(rf"\b{w}\b", text)), 0)
        pick = recent[idx if idx < len(recent) else -1]["id"] if recent else None
        if pick and any(w in text for w in ("photo", "picture", "pic", "image", "brochure")) \
                and "send_offering_photos" in names:
            return _tool("send_offering_photos", offering_id=pick)
        if pick and (any(re.search(rf"\b{w}\b", text) for w in ORDINALS) or re.search(r"\b(it|that one|this one)\b", text)):
            return _tool("get_offering", offering_id=pick)
        asks_price = any(w in text for w in ("cost", "price", "rate", "how much", "evlo", "quote", "budget"))
        if re.search(r"\b(book|booking|appointment|schedule|call me|call back|come for|visit on)\b", text):
            return _tool("request_human_support", question=f"Wants to arrange: {customer[:160]}",
                         reason="Bookings are confirmed by the team.")
        if any(w in text for w in INFO_WORDS) and not _num(text) and not asks_price:
            return _tool("get_business_info", question=customer[:200])
        args = {"keywords": re.sub(r"(under|below|within|upto|up to|budget)\s.*", "", customer, flags=re.I)[:120]}
        budget = _num(text)
        if budget:
            args["max_budget"] = budget
        return _tool("search_offerings", **args)

    def _answer(self, result, text):
        if "results" in result:
            items = result["results"]
            if not items:
                return _tool("request_human_support", question=f"Customer asked: {text[:160]}",
                             reason="Nothing in the catalogue matched.")
            asks_price = any(w in text for w in ("cost", "price", "rate", "how much", "evlo", "quote"))
            if asks_price and items[0].get("price") == "on request":
                return _tool("request_human_support", question=f"Price for: {items[0]['name']} ({text[:120]})",
                             reason="The price is on request; the owner quotes it.")
            lines = []
            for i, it in enumerate(items[:5], 1):
                price = _rupees(it.get("final_price") or it.get("price"))
                offer = f" ({it['offer']})" if it.get("offer") else ""
                unit = f" {it['price_unit']}" if it.get("price_unit") else ""
                lines.append(f"{i}. {it['name']} – {price}{unit}{offer}")
            lead = ("Not exactly that, but these come close:\n" if result.get("note", "").startswith("Nothing matches every")
                    else "Here is what we have:\n")
            return _say(lead + "\n".join(lines) + "\nWould you like details or photos of any?")
        if "answers" in result:
            answers = result["answers"]
            if answers and result.get("matched") is False:
                # A real model reads them all and judges; the stand-in only
                # accepts one that shares a word with its English rewording.
                want = set(_english(text).split())
                answers = [a for a in answers if want & set(re.findall(r"\w+", (a["title"] + " " + a["answer"]).lower()))]
            if not answers:
                return _tool("request_human_support", question=f"Customer asked: {text[:160]}",
                             reason="No saved answer covers this.")
            return _say(answers[0]["answer"])
        if "name" in result and "availability" in result:
            price = _rupees(result.get("final_price") or result.get("price"))
            offer = f" with the {result['offer']}" if result.get("offer") else ""
            return _say(f"{result['name']} is {price}{offer}. {str(result['availability']).capitalize()}.")
        if "sent" in result:
            return _say("Sending the photos now." if result["sent"] else "Sorry, there are no photos of this one yet.")
        if result.get("ok"):
            return _say("I've passed this to the team. They'll confirm with you here shortly.")
        if "error" in result:
            return _tool("request_human_support", question=f"Customer asked: {text[:160]}", reason=result["error"])
        return _say("I've asked the team about this. They'll reply here shortly.")


def _tool(name: str, **args) -> dict:
    return {"content": None, "usage": {"total_tokens": 0},
            "tool_calls": [{"id": f"demo-{name}", "function_name": name, "arguments": json.dumps(args)}]}


def _say(text: str) -> dict:
    return {"content": text, "usage": {"total_tokens": 0}, "tool_calls": []}


# ================================================================ small valid files, made here


def _png(rgb: tuple[int, int, int], w=240, h=180) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _pdf(title: str) -> bytes:
    body = f"BT /F1 18 Tf 40 760 Td ({title}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


# ================================================================ the three businesses

NOW = datetime.now(timezone.utc)

BUSINESSES = [
    {
        "slug": "kanchi-silks-demo", "name": "Kanchi Silks", "preset": "retail_showroom",
        "items": [
            {"code": "KS-101", "name": "Kanchipuram silk saree, maroon", "category": "silk saree", "price": "4800",
             "stock_qty": 4, "attributes": {"colour": "maroon", "material": "silk"}, "photo": (128, 0, 32)},
            {"code": "KS-102", "name": "Soft silk saree, peacock blue", "category": "silk saree", "price": "3900",
             "stock_qty": 2, "attributes": {"colour": "blue", "material": "soft silk"}, "photo": (0, 90, 140)},
            {"code": "KS-103", "name": "Bridal Kanchipuram silk saree, red and gold", "category": "silk saree",
             "price": "18500", "stock_qty": 1, "attributes": {"colour": "red", "material": "silk"}},
            {"code": "KS-201", "name": "Chettinad cotton saree, mustard", "category": "cotton saree", "price": "1200",
             "stock_qty": 0, "attributes": {"colour": "mustard", "material": "cotton"}},
            {"code": "KS-202", "name": "Chettinad cotton saree, green", "category": "cotton saree", "price": "1350",
             "stock_qty": 6, "attributes": {"colour": "green", "material": "cotton"}},
        ],
        "offers": [{"name": "Deepavali 15% off silk", "discount_type": "percent", "value": "15",
                    "applies_to": {"categories": ["silk saree"]}, "ends_at": (NOW + timedelta(days=10)).isoformat()}],
        "answers": [("Store hours and address", "Open 10am to 9pm, all days. 42 Usman Road, T. Nagar, Chennai."),
                    ("Returns and exchange", "Exchange within 7 days with the bill. No cash refunds."),
                    ("Payment", "UPI, cards and cash accepted. No EMI.")],
        "pdf": "Kanchi Silks price list",
        "welcome": "Vanakkam{customer_name_comma}! Welcome to {business_name}. How can we help you today?",
        "buttons": ["Price list", "Visit us", "Help me choose"],
        "visit": ("Visit us", "We are at 42 Usman Road, T. Nagar. Open 10am–9pm, all days.",
                  "https://maps.example.test/kanchi-silks"),
        "ai_instructions": "Ask the occasion and budget, then suggest two or three sarees.",
    },
    {
        "slug": "chennai-homes-demo", "name": "Chennai Homes", "preset": "real_estate",
        "items": [
            {"code": "CH-1", "name": "2BHK apartment, Velachery", "price": "7800000",
             "attributes": {"location": "Velachery", "property_type": "Apartment", "bedrooms": 2, "area_sqft": 1050},
             "photo": (180, 160, 120)},
            {"code": "CH-2", "name": "3BHK apartment, Velachery", "price": "11500000",
             "attributes": {"location": "Velachery", "property_type": "Apartment", "bedrooms": 3, "area_sqft": 1450}},
            {"code": "CH-3", "name": "2BHK apartment, Tambaram", "price": "5200000",
             "attributes": {"location": "Tambaram", "property_type": "Apartment", "bedrooms": 2, "area_sqft": 980}},
            {"code": "CH-4", "name": "Villa plot, OMR", "price": None,
             "attributes": {"location": "OMR", "property_type": "Plot"}},
        ],
        "offers": [],
        "answers": [("Home loans", "We help with home loans from SBI and HDFC. Approval is decided by the bank."),
                    ("Site visits", "Site visits run every day, 10am to 6pm. Our team will confirm a time with you.")],
        "pdf": "Chennai Homes brochure",
        "welcome": "Hello{customer_name_comma}! Thanks for contacting {business_name}.",
        "buttons": ["Brochure", "Book a visit", "Find a home"],
        "visit": ("Book a visit", "Tell us a day that suits you and our team will confirm the site visit.", ""),
        "ai_instructions": "Ask the preferred location, number of bedrooms and budget.",
    },
    {
        "slug": "qode-studio-demo", "name": "Qode Studio", "preset": "software_services",
        "items": [
            {"code": "Q-WEB", "kind": "package", "name": "Business website (up to 8 pages)", "price": "45000",
             "attributes": {"delivery_weeks": 3, "engagement": "Fixed price"}},
            {"code": "Q-APP", "kind": "service", "name": "Mobile app development (Android and iOS)", "price": None,
             "description": "Custom apps. Priced after a requirements call.", "attributes": {"engagement": "Fixed price"}},
            {"code": "Q-AMC", "kind": "package", "name": "Website maintenance", "price": "4000",
             "price_unit": "per month", "attributes": {"engagement": "Monthly retainer"}},
        ],
        "offers": [{"name": "Startup offer ₹5,000 off", "discount_type": "flat", "value": "5000",
                    "applies_to": {"all": True}, "ends_at": (NOW + timedelta(days=30)).isoformat()}],
        "answers": [("Technologies", "We build with React, Flutter, Python and AWS."),
                    ("Support", "Every project includes 30 days of free bug fixes after launch.")],
        "pdf": "Qode Studio services",
        "welcome": "Hi{customer_name_comma}! This is {business_name}. What are you planning to build?",
        "buttons": ["Our services", "Talk to us", "Get a quote"],
        "visit": ("Talk to us", "Our team will call you back within one working day.", ""),
        "ai_instructions": "Ask what they want built, the timeline and budget.",
    },
]


def _owner(account_id):
    return SimpleNamespace(id=account_id, role="tenant_admin", account_id=account_id, email=DEMO_EMAIL)


async def seed() -> dict:
    from app.main import app

    async with async_session_factory() as db:
        old = (await db.execute(select(Account).where(Account.slug == DEMO_SLUG))).scalar_one_or_none()
        if old:
            await db.execute(delete(AdminUser).where(AdminUser.email == DEMO_EMAIL))
            await db.execute(delete(Account).where(Account.id == old.id))
            await db.commit()
        acc = Account(name="Sales demo", slug=DEMO_SLUG, platform="standalone")
        db.add(acc)
        await db.flush()
        db.add(AdminUser(email=DEMO_EMAIL, hashed_password=hash_password(DEMO_PASSWORD), full_name="Sales demo owner",
                         account_id=acc.id, role="tenant_admin", is_active=True))
        agents = {}
        for b in BUSINESSES:
            agent = Agent(account_id=acc.id, type="sales", name=b["name"], slug=b["slug"], is_active=True)
            db.add(agent)
            await db.flush()
            cfg = load_preset(b["preset"]).model_dump(mode="json")
            cfg["business"] = {"name": b["name"], "category": b["preset"].replace("_", " ")}
            db.add(SalesSettings(agent_id=agent.id, config=cfg))
            agents[b["slug"]] = agent.id
            if b["slug"] == "kanchi-silks-demo":
                # A pretend number, so campaign links and QR codes can be shown.
                # Test values only: nothing here can reach Meta (testenv blocks
                # the network, and the simulator records instead of sending).
                from app.models.channel_setting import ChannelSetting
                from app.services.channel_settings import apply_update

                row = ChannelSetting(agent_id=agent.id, channel="whatsapp", config={}, is_enabled=True)
                apply_update(row, is_enabled=True, values={"phone_number_id": "demo-kanchi-silks",
                                                           "display_number": "+91 90000 00001",
                                                           "access_token": "demo-only-not-a-token"})
                db.add(row)
        await db.commit()
        account_id = acc.id

    app.dependency_overrides[get_current_user] = lambda: _owner(account_id)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://demo") as http:
            for b in BUSINESSES:
                base = f"/api/v1/agents/{agents[b['slug']]}/sales"

                async def ok(resp):
                    if resp.status_code >= 400:
                        raise SystemExit(f"{b['name']}: {resp.request.method} {resp.request.url.path} -> "
                                         f"{resp.status_code} {resp.text[:300]}")
                    return resp.json() if resp.content else None

                for item in b["items"]:
                    photo = item.pop("photo", None)
                    saved = await ok(await http.post(f"{base}/offerings", json=item))
                    if photo:
                        await ok(await http.post(f"{base}/media", data={"offering_id": saved["id"]},
                                                 files={"file": (f"{item['code']}.png", _png(photo), "image/png")}))
                for offer in b["offers"]:
                    await ok(await http.post(f"{base}/offers", json=offer))
                for title, body in b["answers"]:
                    await ok(await http.post(f"{base}/knowledge", json={"title": title, "body": body}))
                pdf = await ok(await http.post(f"{base}/media", files={
                    "file": (f"{b['pdf'].lower().replace(' ', '-')}.pdf", _pdf(b["pdf"]), "application/pdf")}))
                first = await ok(await http.post(f"{base}/saved-messages", json={
                    "name": b["buttons"][0], "body": f"Here is our {b['pdf'].split(' ', 2)[-1]}, {{customer_name}}.",
                    "media_id": pdf["id"]}))
                second_name, second_body, link = b["visit"]
                second = await ok(await http.post(f"{base}/saved-messages", json={
                    "name": second_name, "body": second_body, "link_url": link}))
                welcome = await ok(await http.post(f"{base}/saved-messages", json={
                    "name": "Welcome", "body": b["welcome"], "buttons": [
                        {"title": b["buttons"][0], "action": {"type": "send_saved_message", "saved_message_id": first["id"]}},
                        {"title": b["buttons"][1], "action": {"type": "send_saved_message", "saved_message_id": second["id"]}},
                        {"title": b["buttons"][2], "action": {"type": "ask_ai", "instructions": b["ai_instructions"]}},
                    ]}))
                settings = (await http.get(f"{base}/settings")).json()["config"]
                settings["welcome_saved_message_id"] = welcome["id"]
                await ok(await http.put(f"{base}/settings", json={"config": settings}))
    finally:
        app.dependency_overrides.clear()
    print(f"Seeded {len(BUSINESSES)} businesses in the test database. Log in as {DEMO_EMAIL}.")
    return {"account_id": account_id, "agents": agents}


# ================================================================ dry runs

SCRIPTS = {
    "kanchi-silks-demo": [
        ("text", "Hi"),
        ("button", "Price list"),
        ("button", "Help me choose"),
        ("text", "Silk saree under 5000 irukka?"),
        ("text", "Second one evlo? Stock irukka?"),
        ("text", "Can I see photos of it?"),
        ("text", "Shop timings enna?"),
        ("text", "Madurai ku courier delivery panuveengala?"),
    ],
    "chennai-homes-demo": [
        ("text", "2BHK in Velachery under 80 lakh?"),
        ("text", "First one details?"),
        ("text", "Do you help with home loans?"),
        ("text", "What is the price of the OMR villa plot?"),
        ("text", "Can I come for a site visit on Saturday?"),
    ],
    "qode-studio-demo": [
        ("text", "Hi"),
        ("button", "Our services"),
        ("text", "Business website cost?"),
        ("text", "Which technologies do you use?"),
        ("text", "Need a food delivery app in 3 months, cost?"),
        ("text", "Do you do blockchain audits?"),
    ],
}


async def dry_run(out_path: Path) -> int:
    from app.main import app

    seeded = await seed()
    ai_mod.set_llm(DemoLLM())
    app.dependency_overrides[get_current_user] = lambda: _owner(seeded["account_id"])
    lines = [
        "# Sales Assistant dry runs: three industries, one engine",
        "",
        f"Run {datetime.now(timezone.utc):%d %b %Y %H:%M} UTC by `python scripts/sales_demo.py dry-run`, against the "
        "throwaway test database. Nothing was sent to WhatsApp. The AI is the offline DemoLLM (see the script), "
        "so tool use, prices, offers, the price guard and escalation are real; only the wording is rule-built.",
        "",
    ]
    problems = 0
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://demo") as http:
            for b in BUSINESSES:
                base = f"/api/v1/agents/{seeded['agents'][b['slug']]}/sales/simulate"
                lines += [f"## {b['name']} ({b['preset'].replace('_', ' ')})", ""]
                buttons: dict[str, str] = {}
                last_reason = None
                customer = str(abs(hash(b["slug"])) % 9000 + 1000)
                for kind, value in SCRIPTS[b["slug"]]:
                    if kind == "button":
                        if value not in buttons:
                            lines.append(f"- ⚠ No button “{value}” was on screen.")
                            problems += 1
                            continue
                        body = {"button_id": buttons[value], "button_title": value}
                        lines.append(f"**Customer taps** [{value}]")
                    else:
                        body = {"text": value}
                        lines.append(f"**Customer:** {value}")
                    resp = await http.post(base, json={**body, "customer": customer, "customer_name": "Priya"})
                    if resp.status_code != 200:
                        lines.append(f"- ⚠ HTTP {resp.status_code}: {resp.text[:200]}")
                        problems += 1
                        continue
                    r = resp.json()
                    for m in r["replies"]:
                        who = "AI" if m["sender"] == "ai" else (f"saved “{m['saved_message_name']}”"
                                                               if m["saved_message_name"] else "rule")
                        extra = ""
                        if m["media"]:
                            extra += f" 📎 {m['media']['filename']}"
                        if m["buttons"]:
                            extra += " " + " ".join(f"[{x['title']}]" for x in m["buttons"])
                            buttons.update({x["title"]: x["id"] for x in m["buttons"]})
                        text = (m["body"] or "").replace("\n", "<br>")
                        lines.append(f"> *{who}:* {text}{extra}")
                    notes = []
                    if r["escalated"] or (r["needs_attention"] and r["attention_reason"] != last_reason):
                        notes.append(f"passed to owner: {r['attention_reason']}")
                    last_reason = r["attention_reason"] if r["needs_attention"] else None
                    if r["captured_details"]:
                        notes.append("details noted: " + json.dumps(r["captured_details"], ensure_ascii=False))
                    if notes:
                        lines.append("> _" + "; ".join(notes) + "_")
                    lines.append("")
    finally:
        ai_mod.set_llm(None)
        app.dependency_overrides.clear()
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {out_path}" + (f" with {problems} problems" if problems else ""))
    return 1 if problems else 0


def serve() -> None:
    import uvicorn

    ai_mod.set_llm(DemoLLM())
    from app.main import app

    print(f"Demo API on http://localhost:8001 (test database, offline AI). Log in as {DEMO_EMAIL}.")
    uvicorn.run(app, host="127.0.0.1", port=8001, log_level="warning")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "seed":
        asyncio.run(seed())
    elif command == "dry-run":
        target = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT.parent / "Product_SD" / "15_sales_dry_runs.md"
        sys.exit(asyncio.run(dry_run(target)))
    elif command == "serve":
        serve()
    else:
        sys.exit(__doc__)
