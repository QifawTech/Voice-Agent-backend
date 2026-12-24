"""
One customer's whole journey, for seven different businesses, through the real API.

The problem: each piece (leads, takeover, manual replies, stages) has its own
tests, but nobody had watched one customer go from "Hi" to a confirmed sale,
with the owner stepping in halfway, for businesses that sell completely
different things. This script does exactly that and writes down what
happened, step by step, so a person can read it.

For each business, the same story:

  1. The customer says hello.
  2. The customer gives their details in their own words. The business's own
     rules move the lead forward (different stages for each business).
  3. The customer asks something the assistant has no answer for. It goes to
     the owner, once.
  4. The owner takes the chat over and replies by hand.
  5. The customer writes again while the owner has the chat: the assistant
     stays quiet.
  6. The owner marks the question answered and hands the chat back.
  7. The customer writes again: the assistant answers, and it can see what
     the owner said.
  8. The owner marks the lead won, with an amount. Only a person can.
  9. The Leads numbers (Test chat view) show exactly one won lead.

Run it against the throwaway test database only:

    APP_ENV_FILE=.env.test python scripts/sales_lifecycle_dry_run.py [output.md]

Nothing is sent to WhatsApp (Test chat customers only ever reach a recorder).
The AI is a scripted stand-in with generic rules (no business or industry is
named in it). The exit code is non-zero if any step did not behave as stated.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import testenv  # noqa: E402,F401  Must precede every app import.

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.middleware.auth import get_current_user  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.admin_user import AdminUser  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.sales import SalesSettings  # noqa: E402
from app.services.sales import ai as ai_mod  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402

TODAY = datetime.now(timezone.utc).date()

# Test data only: what each business's customer says. The engine never sees
# these words as rules; they arrive as ordinary customer messages.
CUSTOM_CATERER = {
    "business": {"name": "Madurai Tiffin Caterers", "category": "catering"},
    "lead_fields": [
        {"key": "event_date", "label": "Event date", "type": "date", "required_to_qualify": True},
        {"key": "guests", "label": "Guests", "type": "number", "required_to_qualify": True},
        {"key": "menu", "label": "Menu", "type": "choice", "options": ["veg", "non-veg"]},
    ],
    "pipeline_stages": [
        {"key": "enquiry", "label": "Enquiry"},
        {"key": "tasting", "label": "Tasting offered"},
        {"key": "quoted", "label": "Quote sent"},
        {"key": "advance_paid", "label": "Advance paid", "kind": "won"},
        {"key": "dropped", "label": "Dropped", "kind": "lost"},
    ],
    "qualification_rules": [{"stage": "quoted", "all": [{"field": "event_date"}, {"field": "guests"}]}],
}

BUSINESSES = [
    # name, preset (or custom config), what the customer says, the question nobody saved an answer for
    ("Kanchi Silks", "retail_showroom",
     {"product_interest": "silk saree", "budget": "5000", "visit_date": str(TODAY + timedelta(days=3))},
     "Can you courier to Madurai by Friday?"),
    ("Chennai Homes", "real_estate",
     {"location": "Velachery", "budget": "6500000", "site_visit_date": str(TODAY + timedelta(days=5))},
     "Is the builder RERA registered?"),
    ("Qode Studio", "software_services",
     {"requirements": "billing app", "budget": "150000", "demo_date": str(TODAY + timedelta(days=4))},
     "Can you sign our NDA first?"),
    ("Bright Future Academy", "education",
     {"course_interest": "data science", "demo_class_date": str(TODAY + timedelta(days=2))},
     "Is there a scholarship for girls?"),
    ("Glow Salon", "appointment_services",
     {"service_wanted": "bridal makeup", "preferred_slot": "Saturday 10am"},
     "Do you come home for the bride?"),
    ("Iron Gym", "memberships",
     {"plan_interest": "annual plan", "trial_wanted": "yes"},
     "Can I freeze my membership for a month?"),
    ("Madurai Tiffin Caterers (own setup, no preset)", CUSTOM_CATERER,
     {"event_date": str(TODAY + timedelta(days=20)), "guests": "120", "menu": "veg"},
     "Do you bring your own serving staff?"),
]

OWNER_REPLY = "Yes, we can do that. I'll share the details here today. – Owner"


# ---------------------------------------------------------------- a generic stand-in for the AI


def _tool(name: str, **args) -> dict:
    return {"content": None, "usage": {"total_tokens": 1},
            "tool_calls": [{"id": f"c{uuid.uuid4().hex[:6]}", "function_name": name, "arguments": json.dumps(args)}]}


def _say(text: str) -> dict:
    return {"content": text, "usage": {"total_tokens": 1}, "tool_calls": []}


class LifecycleLLM:
    """Generic rules: no business, product or industry is named here.

    - "My details: Label: value, ..." -> save those details (by the business's own labels).
    - a question ending in "?" -> pass it to the owner (nothing saved answers it).
    - after the owner has replied in the chat -> say so, quoting the owner.
    """

    def __init__(self):
        self.labels: dict[str, str] = {}  # label (lower) -> key, set per business
        self.calls = 0
        self.last_call = None
        self.yes_no: set[str] = set()

    async def chat_completion(self, messages, tools=None, tool_choice="auto", temperature=0.7, max_tokens=1024):
        self.calls += 1
        last_tool = None
        for m in reversed(messages):
            if m.get("role") == "tool":
                last_tool = json.loads(m["content"])
                break
            if m.get("role") == "user":
                break
        customer = next(m["content"] for m in reversed(messages) if m.get("role") == "user")
        if last_tool is not None:
            if self.last_call == "request_human_support":
                return _say("I've asked the team. They'll reply here soon.")
            return _say("Noted, thank you! Anything else I can help with?")
        if customer.lower().startswith("my details"):
            pairs = re.findall(r"([^:,]+):\s*([^,]+)", customer.split(" - ", 1)[-1])
            details = {self.labels[k.strip().lower()]: v.strip() for k, v in pairs if k.strip().lower() in self.labels}
            # A model sends yes/no answers as JSON true/false, not as text.
            details = {k: ({"yes": True, "no": False}.get(v.lower(), v) if k in self.yes_no else v)
                       for k, v in details.items()}
            self.last_call = "save_customer_details"
            return _tool("save_customer_details", details=details)
        if customer.strip().endswith("?") and "next" not in customer.lower():
            self.last_call = "request_human_support"
            return _tool("request_human_support", question=customer.strip(), reason="No saved answer covers this.")
        owner = [m["content"] for m in messages if m.get("role") == "assistant"
                 and "[The owner replied]" in (m.get("content") or "")]
        if owner:
            said = owner[-1].split("[The owner replied]", 1)[1].strip()
            return _say(f"As the team said here: “{said}” Is there anything else you'd like to know meanwhile?")
        return _say("Happy to help! What are you looking for?")


# ---------------------------------------------------------------- the run


async def _setup():
    s = uuid.uuid4().hex[:8]
    agents = []
    async with async_session_factory() as db:
        acc = Account(name=f"Lifecycle {s}", slug=f"lifecycle-{s}", platform="standalone")
        db.add(acc)
        await db.flush()
        owner = AdminUser(email=f"lifecycle-{s}@example.test", hashed_password="x", full_name="Lakshmi (owner)",
                          account_id=acc.id, role="tenant_admin", is_active=True)
        db.add(owner)
        for n, (name, preset, said, question) in enumerate(BUSINESSES):
            agent = Agent(account_id=acc.id, type="sales", name=name, slug=f"lc{n}-{s}", is_active=True)
            db.add(agent)
            await db.flush()
            if isinstance(preset, dict):
                cfg = {**load_preset("generic").model_dump(mode="json"), **preset}
            else:
                cfg = load_preset(preset).model_dump(mode="json")
                cfg["business"] = {"name": name, "category": preset.replace("_", " ")}
            cfg["welcome_message"] = "Vanakkam{customer_name_comma}! Welcome to {business_name}."
            db.add(SalesSettings(agent_id=agent.id, config=cfg))
            agents.append((agent, cfg, name, preset, said, question))
        await db.commit()
    return acc, owner, agents


def _bubble(m) -> str:
    who = {"ai": "AI", "human": "Owner", "rule": "rule", "system": "system"}.get(m["sender"], m["sender"])
    if m.get("saved_message_name"):
        who = f"saved “{m['saved_message_name']}”"
    return f"> *{who}:* {(m.get('body') or '').replace(chr(10), '<br>')}"


async def run(out_path: Path) -> int:
    from app.main import app

    acc, owner, agents = await _setup()
    llm = LifecycleLLM()
    ai_mod.set_llm(llm)
    who = SimpleNamespace(id=owner.id, role="tenant_admin", account_id=acc.id, email=owner.email,
                          full_name=owner.full_name)
    app.dependency_overrides[get_current_user] = lambda: who
    lines = [
        "# Sales Assistant lifecycle dry runs: seven businesses, one engine",
        "",
        f"Run {datetime.now(timezone.utc):%d %b %Y %H:%M} UTC by `python scripts/sales_lifecycle_dry_run.py`, against "
        "the throwaway test database. Every step goes through the real API and the real pipeline. Nothing was sent "
        "to WhatsApp. The AI is a scripted stand-in with generic rules (see the script): it saves details when the "
        "customer lists them, passes unanswered questions to the owner, and quotes the owner after a hand-back. "
        "Each ✓ is a check the script made; a ✗ would mean the engine did not behave as described.",
        "",
        "| Business | Pipeline (from its own settings) | Lead moved to | Won as |",
        "|---|---|---|---|",
    ]
    body: list[str] = []
    problems = 0

    def ok(cond: bool, text: str) -> None:
        nonlocal problems
        body.append(f"- {'✓' if cond else '✗'} {text}")
        problems += 0 if cond else 1

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://dry") as http:
            for n, (agent, cfg, name, preset, said, question) in enumerate(agents):
                base = f"/api/v1/agents/{agent.id}/sales"
                fields = {f["key"]: f for f in cfg["lead_fields"]}
                llm.labels = {f["label"].lower(): f["key"] for f in cfg["lead_fields"]}
                llm.yes_no = {f["key"] for f in cfg["lead_fields"] if f["type"] == "boolean"}
                stages = {s["key"]: s for s in cfg["pipeline_stages"]}
                won = next(s for s in cfg["pipeline_stages"] if s.get("kind") == "won")
                customer, cname = f"{n + 1}{uuid.uuid4().int % 10**8:08d}", "Priya"
                body += ["", f"## {name}", "",
                         f"Stages: {' → '.join(s['label'] for s in cfg['pipeline_stages'])}.", ""]

                async def say(text: str):
                    body.append(f"**Customer:** {text}")
                    r = (await http.post(f"{base}/simulate", json={"text": text, "customer": customer,
                                                                    "customer_name": cname})).json()
                    for m in r.get("replies", []):
                        body.append(_bubble(m))
                    return r

                r = await say("Hi")
                cid = r["conversation_id"]
                detail = (await http.get(f"{base}/inbox/{cid}")).json()
                ok(detail["lead"] is not None and detail["lead"]["stage"] == cfg["pipeline_stages"][0]["key"],
                   f"A lead opened at “{cfg['pipeline_stages'][0]['label']}”.")

                text = "My details - " + ", ".join(f"{fields[k]['label']}: {v}" for k, v in said.items())
                await say(text)
                lead = (await http.get(f"{base}/inbox/{cid}")).json()["lead"]
                sources = {f["key"]: f["source"] for f in lead["fields"] if f["value"] is not None}
                moved_to = lead["stage"]
                ok(moved_to != cfg["pipeline_stages"][0]["key"],
                   f"The business's own rules moved the lead to “{stages[moved_to]['label']}”.")
                yes_no = {k for k in said if fields[k]["type"] == "boolean"}
                ok(set(sources) >= set(said) and all(v == "customer" for k, v in sources.items()
                                                     if k in said and k not in yes_no),
                   "Each detail is recorded as “Customer said” (it is in their own words), not as an AI guess."
                   + (" Yes/no answers are the AI's reading; this business lets that one count." if yes_no else ""))
                if lead["qualified"] is not None:
                    ok(lead["qualified"], "Every detail needed to qualify is known, so the lead is qualified.")

                await say(question)
                detail = (await http.get(f"{base}/inbox/{cid}")).json()
                esc = [e for e in detail["escalations"] if e["status"] == "open"]
                ok(len(esc) == 1, "The unanswered question went to the owner, once.")

                body.append("")
                body.append("*Owner presses **Take over** and replies by hand.*")
                await http.post(f"{base}/inbox/{cid}/takeover")
                rep = (await http.post(f"{base}/inbox/{cid}/messages", json={
                    "kind": "text", "text": OWNER_REPLY, "client_id": uuid.uuid4().hex})).json()
                body.append(_bubble(rep["message"]))
                ok(rep["message"]["sender"] == "human", "The reply is stored as the owner's, from the business's number "
                   "(Test chat: recorded, not sent).")

                calls = llm.calls
                r = await say("Thank you!")
                ok(not r["replies"] and llm.calls == calls,
                   "While the owner has the chat, the assistant stays quiet (no reply, no AI call).")

                if esc:
                    await http.post(f"{base}/escalations/{esc[0]['id']}/resolve", json={"note": "Answered by hand"})
                await http.post(f"{base}/inbox/{cid}/resume")
                body.append("")
                body.append("*Owner marks the question answered and presses **Resume**.*")
                r = await say("Okay. What happens next?")
                ai = [m for m in r["replies"] if m["sender"] == "ai"]
                ok(ai and OWNER_REPLY in ai[0]["body"],
                   "After the hand-back the assistant answers again, and it can see what the owner said.")

                resp = await http.post(f"{base}/leads/{lead['id']}/stage", json={"stage": won["key"],
                                                                                 "won_value": "4800"})
                after = resp.json()
                body.append("")
                body.append(f"*Owner marks the lead “{won['label']}” with ₹4,800.*")
                ok(after.get("stage_kind") == "won" and after.get("won_value") == "4800.00",
                   f"Only a person marked it “{won['label']}”, with the amount recorded.")
                stats = (await http.get(f"{base}/lead-analytics", params={"data": "test"})).json()
                real = (await http.get(f"{base}/lead-analytics")).json()
                ok(stats["total_leads"] == 1 and stats["won"] == 1 and stats["conversion_rate"] == 1.0,
                   "The Leads numbers (Test chat view): 1 lead, 1 won, 100%.")
                ok(real["total_leads"] == 0, "The real-customer numbers stay at 0: Test chat is never counted there.")
                lines.append(f"| {name} | {' → '.join(s['label'] for s in cfg['pipeline_stages'] if s.get('kind', 'open') == 'open')} "
                             f"| {stages[moved_to]['label']} | {won['label']} |")
    finally:
        ai_mod.set_llm(None)
        app.dependency_overrides.clear()
        async with async_session_factory() as db:
            await db.execute(delete(Account).where(Account.id == acc.id))
            await db.execute(delete(AdminUser).where(AdminUser.id == owner.id))
            await db.commit()
    lines += ["", f"**Result:** {'every check passed' if not problems else f'{problems} check(s) failed'}.", *body]
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {out_path}: " + ("every check passed" if not problems else f"{problems} check(s) failed"))
    return 1 if problems else 0


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT.parent / "Product_SD" / "20_sales_lifecycle_dry_runs.md"
    sys.exit(asyncio.run(run(target)))
