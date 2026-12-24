"""
Follow-ups and broadcasts, for six different businesses, through the real code.

The problem: the phase 5 tests prove each rule on its own (a reply cancels, a
takeover pauses, STOP blocks). Nobody had watched a whole follow-up or
broadcast play out, day by day, for businesses that sell completely
different things. This script does that and writes down what happened, step
by step, so a person can read it.

    Kanchi Silks        a product-offer follow-up: quiet customer, template the next day, she taps a button, the AI carries on
    Chennai Homes       a site-visit reminder: the visit moves, the reminder moves with it
    Qode Studio         a quotation follow-up: the owner takes over, the follow-up stands down
    Bright Future       an admission follow-up that is a promotion: nothing without consent, STOP ends it
    Glow Salon          a broadcast about appointment slots: confirm, someone withdraws, delivery numbers
    Iron Gym            a membership follow-up that falls in quiet hours and waits until morning

Every business is configured, not coded: the same engine, with each
business's own stages, details, saved messages and templates.

Run against the throwaway test database only:

    APP_ENV_FILE=.env.test python scripts/sales_automation_dry_run.py [output.md]

Nothing reaches WhatsApp (Test chat customers only ever reach a recorder;
testenv.py blocks every network connection off this machine). The AI is a
scripted stand-in. Time is moved forward by passing a later clock to the
scheduler, never by waiting. The exit code is non-zero if any step did not
behave as stated.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import testenv  # noqa: E402,F401  Must precede every app import.

from sqlalchemy import select  # noqa: E402

import test_sales_automation as T  # noqa: E402  The same world the tests use.
from app.database import async_session_factory  # noqa: E402
from app.models.sales import SalesMessage  # noqa: E402
from app.services.sales import automation, templates  # noqa: E402
from app.services.sales.config import load_preset  # noqa: E402

HOUR, DAY = timedelta(hours=1), timedelta(days=1)


class Story:
    def __init__(self, title: str, lines: list[str], failures: list[str]):
        self.title, self.lines, self.failures = title, lines, failures
        self.n = 0
        lines += ["", f"## {title}", ""]

    def step(self, text: str):
        self.n += 1
        self.lines.append(f"{self.n}. {text}")

    def say(self, who: str, text: str):
        for i, part in enumerate((text or "").strip().splitlines() or [""]):
            self.lines.append(f"   > **{who}:** {part}" if i == 0 else f"   > {part}")

    def ok(self, cond: bool, text: str):
        self.lines.append(f"   - {'✅' if cond else '❌'} {text}")
        if not cond:
            self.failures.append(f"{self.title}: {text}")


async def last_out(chat: T.Chat, prefix: str) -> SalesMessage | None:
    msgs = [m for m in await chat.out() if (m.dedupe_key or "").startswith(prefix)]
    return msgs[-1] if msgs else None


async def mapping(w: T.World, key: str, name: str, variables: dict, actions: dict | None = None) -> str:
    resp = await T.mapping_for(w, key, name, {"variables": variables, "button_actions": actions or {}})
    assert resp.status_code == 200, resp.text
    return resp.json()["mapping"]["id"]


async def saved(w: T.World, key: str, name: str, body: str) -> str:
    async with w.http() as http:
        return (await http.post(f"{w.r(key)}/saved-messages", json={"name": name, "body": body})).json()["id"]


CHECKING_IN = {"body.1": {"source": "customer.name", "fallback": "there"},
               "body.2": {"source": "lead.title", "fallback": "your enquiry"},
               "body.3": {"source": "business.name"}}
CHECKING_IN_BUTTONS = {"0": {"type": "ask_ai"}, "1": {"type": "request_human"}, "2": {"type": "stop_promotions"}}


async def retail(w: T.World, s: Story):
    tpl = await mapping(w, "retail", "checking_in", CHECKING_IN, CHECKING_IN_BUTTONS)
    sv = await saved(w, "retail", "Gentle nudge", "Hi {customer_name}, any questions about the saree? Happy to help.")
    r = await T.make_rule(w, "retail", name="Product offer follow-up", delay_minutes=24 * 60, saved_message_id=sv,
                          template_id=tpl, max_attempts=2)
    s.step("The owner writes one rule: if a customer hasn't replied for a day, send the gentle nudge while the "
           "24-hour window is open, or the approved template `checking_in` once it has closed. At most twice.")
    s.ok(r.status_code == 201, "the rule saves, built only from this shop's own saved message and template")
    priya = T.Chat(w, "retail", "d5001", name="Priya")
    await priya.send("Do you have Kanchipuram silk sarees under 5000?",
                     llm=T.ScriptLLM(T.plain("Yes! We have maroon and peacock blue ones from 4,200.")))
    s.step("Priya asks about silk sarees, gets an answer, and goes quiet.")
    s.say("Priya", "Do you have Kanchipuram silk sarees under 5000?")
    t0 = T.now()
    await T._plan_once(t0)
    fu = (await priya.followups())[0]
    s.ok(fu.status == "scheduled" and abs((fu.due_at - (t0 + DAY)).total_seconds()) < 120,
         f"a follow-up is written down at once, due one day after our last message ({fu.status})")
    await T.run_clock(w, at=t0 + 25 * HOUR, chats=[priya])
    fu = (await priya.followups())[0]
    msg = await last_out(priya, "followup:")
    s.step("A day later the scheduler's minute comes round. Her 24-hour window closed an hour ago, so plain text "
           "is no longer allowed. It sends the approved template, filled in for her.")
    s.say("Kanchi Silks (template)", msg.body if msg else "(nothing)")
    s.ok(fu.status == "sent" and fu.kind == "template", "sent as the approved template, not as free text")
    seen: list = []

    def ai(messages, tools):
        seen.append(T.json.dumps(messages))
        return T.say("Lovely! Would you like to see the maroon one in the showroom this weekend?")

    await priya.send(quick=(templates.button_payload(tpl, 0), "Yes, interested"), llm=T.ScriptLLM(ai),
                     context_id=msg.wa_message_id if msg else None)
    s.step("Priya taps “Yes, interested”. The owner set that button to “let the assistant answer”.")
    s.say("Priya", "[taps] Yes, interested")
    reply = [m for m in await priya.out() if m.sender == "ai"][-1]
    s.say("Assistant", reply.body or "")
    s.ok(bool(seen) and "Sent the approved template" in seen[-1],
         "the AI sees, in its history, that a template was sent and by which rule, so it carries on in context")
    fu = (await priya.followups())[0]
    s.ok(fu.replied_at is not None, "the follow-up is credited with her reply (it counts in the Overview)")
    await T._plan_once(t0 + 26 * HOUR)
    pending = [f for f in await priya.followups() if f.status == "scheduled" and f.attempt > 1]
    s.ok(not pending, "no second attempt: she answered, so the next follow-up starts only if she goes quiet again")


async def realty(w: T.World, s: Story):
    cfg = load_preset("real_estate")
    tpl = await mapping(w, "realty", "visit_reminder", {
        "header.1": {"source": "customer.name", "fallback": "you"},
        "body.1": {"source": "fixed", "value": "site visit"},
        "body.2": {"source": "lead.site_visit_date"}})
    r = await T.make_rule(w, "realty", name="Site visit reminder", trigger="date_approaching",
                          date_field="site_visit_date", delay_minutes=24 * 60, at_time="10:00", template_id=tpl)
    s.step("The builder's rule: one day before the site visit, at 10:00 their time, send the `visit_reminder` "
           "template. The visit date is one of this business's own lead details.")
    s.ok(r.status_code == 201 and r.json()["cancel_on_reply"] is False,
         "the rule saves; a reply does not cancel a visit reminder (“see you then” is not a reason to forget it)")
    tz = automation.zone(cfg)
    visit = (T.now() + 3 * DAY).astimezone(tz).date()
    k = T.Chat(w, "realty", "d5002", name="Karthik")
    await k.send(f"Can I see the 2BHK on {visit.isoformat()}?",
                 llm=T.ScriptLLM(T.saver({"site_visit_date": visit.isoformat()}, "Booked! See you then.")))
    s.step(f"Karthik asks to visit on {visit.isoformat()}. The assistant records the date.")
    s.say("Karthik", f"Can I see the 2BHK on {visit.isoformat()}?")
    await T._plan_once()
    dated = [f for f in await k.followups() if f.anchor.startswith("date:")]
    want = automation.at_local(visit, "10:00", tz) - DAY
    s.ok(len(dated) == 1 and dated[0].due_at == want, f"a reminder is due {want.astimezone(tz):%d %b %H:%M} their time")
    later = visit + timedelta(days=1)
    await asyncio.sleep(1.1)
    await k.send(f"Sorry, can we make it {later.isoformat()}?",
                 llm=T.ScriptLLM(T.saver({"site_visit_date": later.isoformat()}, "No problem, moved.")))
    s.step(f"He moves the visit to {later.isoformat()}.")
    s.say("Karthik", f"Sorry, can we make it {later.isoformat()}?")
    await T.run_clock(w, at=want + timedelta(minutes=1), chats=[k])
    dated = [f for f in await k.followups() if f.anchor.startswith("date:")]
    s.ok(dated[0].status == "cancelled" and dated[0].reason_code == "superseded",
         f"the old reminder does not go: “{dated[0].reason}”")
    s.ok(len(dated) == 2 and dated[1].status == "scheduled", "a new one is planned for the new date")
    await T.run_clock(w, at=dated[1].due_at + timedelta(minutes=1), chats=[k])
    dated = [f for f in await k.followups() if f.anchor.startswith("date:")]
    msg = await last_out(k, "followup:")
    s.step("The day before the new date, at 10:00, the reminder goes out.")
    s.say("Chennai Homes (template)", msg.body if msg else "(nothing)")
    s.ok(dated[1].status == "sent" and later.isoformat() in (msg.body or ""), "it names the new date")


async def software(w: T.World, s: Story):
    tpl = await mapping(w, "soft", "checking_in", CHECKING_IN, CHECKING_IN_BUTTONS)
    r = await T.make_rule(w, "soft", name="Quotation follow-up", trigger="stage_stuck", stages=["proposal_sent"],
                          delay_minutes=48 * 60, template_id=tpl)
    s.step("The software firm's rule: if a lead has sat in “Proposal sent” for two days, check in with the "
           "`checking_in` template.")
    s.ok(r.status_code == 201, "the rule saves, using this firm's own stage")
    lk = T.Chat(w, "soft", "d5003", name="Lakshmi")
    await lk.send("Can you quote for a billing app?")
    lead = await lk.lead()
    async with w.http() as http:
        mv = await http.post(f"{w.r('soft')}/leads/{lead.id}/stage", json={"stage": "proposal_sent"})
    s.step("Lakshmi asks for a quote. The owner sends one and moves the lead to “Proposal sent”.")
    s.ok(mv.status_code == 200, "the lead is in “Proposal sent”")
    await T._plan_once()
    fu = (await lk.followups())[0]
    s.ok(fu.status == "scheduled", f"a follow-up is due two days later ({fu.due_at:%d %b %H:%M} UTC)")
    async with w.http() as http:
        await http.post(f"{w.r('soft')}/inbox/{lk.conversation_id}/takeover")
    s.step("Next morning the owner decides to call her, and takes the chat over.")
    fu = (await lk.followups())[0]
    conv = await lk.conv()
    s.ok(fu.status == "cancelled" and fu.reason_code == "owner_took_over", f"the follow-up stands down: “{fu.reason}”")
    s.ok(conv.promotions_paused_at is not None, "promotions to her are paused too, until a person turns them back on")
    await T.run_clock(w, at=T.now() + 3 * DAY, chats=[lk])
    s.ok(await last_out(lk, "followup:") is None, "two days later, nothing automatic was sent while the owner had the chat")


async def education(w: T.World, s: Story):
    sv = await saved(w, "edu", "Admissions open", "Admissions for the 2027 batch are open. Want the brochure?")
    r = await T.make_rule(w, "edu", name="Admission follow-up", purpose="marketing", delay_minutes=24 * 60,
                          saved_message_id=sv)
    s.step("The academy's rule is a promotion: “Admissions are open”. Promotions go only to people who agreed to them.")
    s.ok(r.status_code == 201, "the rule saves, marked as a promotion")
    a = T.Chat(w, "edu", "d5004", name="Anitha")
    await a.send("What are the fees for Class 11 science?")
    s.step("Anitha asks about fees.")
    await T._plan_once()
    s.ok(not await a.followups(), "nothing is planned: asking a question is not agreeing to promotions")
    c = await a.contact()
    async with w.http() as http:
        g = await http.post(f"{w.r('edu')}/contacts/{c.id}/consent", json={
            "action": "grant", "evidence": "Ticked 'send me updates' on the enquiry form at the open day (demo)"})
    s.step("At the open day she ticks “send me updates” on the form. The owner records it, saying where it came from.")
    s.ok(g.status_code == 200 and g.json()["marketing"], "consent is recorded with the evidence and who recorded it")
    await asyncio.sleep(1.1)
    await a.send("Thanks, will check with my parents")
    await T._plan_once()
    fu = [f for f in await a.followups() if f.status == "scheduled"]
    s.ok(len(fu) == 1, "now the promotion is planned")
    await asyncio.sleep(1.1)
    await a.send("STOP")
    s.step("She replies STOP.")
    s.say("Anitha", "STOP")
    fus = await a.followups()
    c = await a.contact()
    s.ok(all(f.status == "cancelled" for f in fus) and fus[-1].reason_code == "opted_out",
         f"the waiting promotion is cancelled: “{fus[-1].reason}”")
    s.ok(c.opted_out_at is not None and c.marketing_opt_in_at is None, "her consent is withdrawn, and recorded")
    await T.run_clock(w, at=T.now() + 2 * DAY, chats=[a])
    s.ok(await last_out(a, "followup:") is None, "nothing is sent to her afterwards")


async def salon(w: T.World, s: Story):
    tpl = await mapping(w, "salon", "checking_in", CHECKING_IN, CHECKING_IN_BUTTONS)
    people = {}
    for n, (cust, name, yes) in enumerate([("d5101", "Revathi", True), ("d5102", "Gayathri", True),
                                           ("d5103", "Mala", False)]):
        ch = T.Chat(w, "salon", cust, name=name)
        await ch.send("Do you have bridal makeup slots in January?")
        if yes:
            await ch.set_consent(True)
        people[name] = ch
    s.step("Three people asked the salon about bridal slots. Two agreed to hear about offers; Mala did not.")
    async with w.http() as http:
        b = (await http.post(f"{w.r('salon')}/broadcasts", json={
            "name": "January bridal slots", "template_id": tpl, "audience": {"data": "test"}, "per_minute": 30})).json()
        pv = (await http.post(f"{w.r('salon')}/broadcasts/{b['id']}/preview")).json()
    s.step("The owner plans a broadcast with the `checking_in` template and looks at who gets it.")
    s.ok(pv["eligible"] == 2 and any(e["code"] == "no_marketing_consent" for e in pv["excluded"]),
         f"{pv['eligible']} will get it; left out: " + "; ".join(f"{e['count']} × {e['reason']}" for e in pv["excluded"]))
    s.say("Revathi will read", next(p["text"] for p in pv["recipients"] if p["customer"] == "Revathi"))
    async with w.http() as http:
        sc = await http.post(f"{w.r('salon')}/broadcasts/{b['id']}/schedule",
                             json={"confirm": True, "expected_recipients": pv["eligible"]})
    s.step("She ticks “I confirm sending this template to these 2 customers” and presses Start.")
    s.ok(sc.status_code == 200 and sc.json()["confirmed_recipients"] == 2, "scheduled, with who confirmed and for how many")
    await people["Gayathri"].set_consent(False)
    s.step("Before the scheduler's next minute, Gayathri withdraws her consent.")
    for i in range(3):
        await T.run_clock(w, at=T.now() + timedelta(minutes=i), chats=list(people.values()))
    msg = await last_out(people["Revathi"], "broadcast:")
    await people["Revathi"].send("Yes! 14 Jan please", context_id=msg.wa_message_id if msg else None,
                                 llm=T.ScriptLLM(T.plain("Noted, the team will confirm 14 Jan with you.")))
    async with w.http() as http:
        d = (await http.get(f"{w.r('salon')}/broadcasts/{b['id']}")).json()
    recs = {r["customer"]: r for r in d["recipients"]}
    s.step("The scheduler sends it, checking each person again just before.")
    s.say("Glow Salon (template, to Revathi)", msg.body if msg else "(nothing)")
    s.ok(recs["Revathi"]["status"] == "sent", "Revathi gets it")
    s.ok(recs["Gayathri"]["status"] == "skipped", f"Gayathri is skipped at send time: “{recs['Gayathri']['reason']}”")
    s.ok("Mala" not in recs, "Mala was never on the list")
    st = d["stats"]
    s.step("Revathi replies. The broadcast's numbers:")
    s.ok(d["status"] == "completed" and st["sent"] == 1 and st["replied"] == 1 and st["skipped"] == 1,
         f"sent {st['sent']}, replied {st['replied']}, skipped {st['skipped']}, unsubscribed {st['unsubscribed']}")


async def gym(w: T.World, s: Story):
    tpl = await mapping(w, "gym", "checking_in", CHECKING_IN, CHECKING_IN_BUTTONS)
    await w.cfg_patch("gym", quiet_start="21:00", quiet_end="09:00")
    r = await T.make_rule(w, "gym", name="Membership enquiry follow-up", delay_minutes=24 * 60, template_id=tpl,
                          quiet_start="", quiet_end="")
    s.step("The gym's rule: a day of silence, then the `checking_in` template. The business's quiet hours are "
           "21:00 to 09:00, and the rule uses them.")
    s.ok(r.status_code == 201, "the rule saves")
    h = T.Chat(w, "gym", "d5005", name="Hari")
    await h.send("What does a 3-month membership cost?", llm=T.ScriptLLM(T.plain("It's 2,999 for 3 months.")))
    await T._plan_once()
    fu = (await h.followups())[0]
    tz = automation.zone(load_preset("memberships"))
    local_due = fu.due_at.astimezone(tz)
    late = datetime.combine(local_due.date(), datetime.min.time(), tz).replace(hour=23)
    if late < local_due:
        late += DAY
    late = late.astimezone(timezone.utc)
    await T.run_clock(w, at=late, chats=[h])
    fu = (await h.followups())[0]
    s.step(f"The follow-up comes due, but the scheduler looks at it at 23:00 gym time.")
    s.ok(fu.status == "scheduled" and fu.reason_code == "quiet_hours" and fu.due_at.astimezone(tz).hour == 9,
         f"it waits: “{fu.reason}” (now due {fu.due_at.astimezone(tz):%d %b %H:%M} gym time)")
    await T.run_clock(w, at=fu.due_at + timedelta(minutes=1), chats=[h])
    fu = (await h.followups())[0]
    msg = await last_out(h, "followup:")
    s.step("At 09:00 it goes.")
    s.say("Iron Gym (template)", msg.body if msg else "(nothing)")
    s.ok(fu.status == "sent", "sent in the morning, not at night")
    await w.cfg_patch("gym", quiet_start="00:00", quiet_end="00:00")


STORIES = (("Kanchi Silks · product-offer follow-up", retail), ("Chennai Homes · site-visit reminder", realty),
           ("Qode Studio · quotation follow-up", software), ("Bright Future Academy · admission follow-up", education),
           ("Glow Salon · appointment-slot broadcast", salon), ("Iron Gym · membership enquiry follow-up", gym))


async def run(out: Path) -> int:
    w = T.World()
    await w.setup()
    lines = ["# Follow-up and broadcast dry runs", "",
             f"Generated by `scripts/sales_automation_dry_run.py` on {T.now():%d %b %Y %H:%M} UTC, against the "
             "throwaway test database. Test chat customers only: nothing reached WhatsApp. The AI is a scripted "
             "stand-in. Time was moved forward by giving the scheduler a later clock.", "",
             "Every business below runs on the same engine. What differs is configuration: each one's stages, lead "
             "details, saved messages, templates and rules. No business or industry is named in the engine's code."]
    failures: list[str] = []
    try:
        for title, fn in STORIES:
            s = Story(title, lines, failures)
            try:
                await fn(w, s)
            except Exception as exc:  # noqa: BLE001
                s.ok(False, f"the story stopped with {type(exc).__name__}: {exc}")
    finally:
        await w.teardown()
    lines += ["", "## Result", "", "Every check passed." if not failures else
              "Some checks failed:\n\n" + "\n".join(f"- {f}" for f in failures)]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {out}. {'All checks passed.' if not failures else f'{len(failures)} failed.'}")
    for f in failures:
        print("  FAIL", f)
    return 1 if failures else 0


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT.parent / "Product_SD" / "22_sales_followup_broadcast_dry_runs.md"
    sys.exit(asyncio.run(run(target)))
