"""
Sales Assistant — leads: who is close to buying, and how they got there.

The problem
-----------
Priya asks Kanchi Silks about a maroon silk saree "under 5000" and says she
will come on Saturday. Ravi asks the same shop about cotton sarees and goes
quiet. Without leads, both are just chats. The owner cannot see that Priya is
nearly a sale and Ravi needs a nudge, cannot move Priya to "Visit planned",
and cannot tell later who changed what.

A lead is one sales opportunity with one customer. It holds the details the
customer gave (the business's own lead fields), the business's own stage,
who is handling it, the campaign that brought it, the questions waiting for a
person, and a history of every change.

The rules this file keeps
-------------------------
One open lead per opportunity.
    The first customer message opens a lead. Every later message joins it,
    however many there are, and whichever worker handles them: the database
    refuses a second automatically opened, still-open lead for the same
    customer (a unique index). When the lead is closed (won or lost), the
    customer's next message opens a NEW lead, marked as returning and linked
    to the old one. Interest in several items stays one lead with several
    items. A genuinely separate opportunity is opened by the owner by hand.

Where a detail came from, and what may overwrite it.
    customer  the value appears, as written, in the customer's own message
    ai        the assistant's reading of it ("flat" -> Apartment)
    owner     set or confirmed by a person; the assistant never changes it
    A weaker source never replaces a stronger one. It is kept as a
    suggestion for the owner instead. The customer changing their own mind
    ("actually my budget is 6000") does replace their earlier answer.

Stages move forward by themselves only within limits.
    The business's qualification rules move a lead forward, never back, only
    into open stages the assistant is allowed to set, and never out of a
    stage only the owner may set. Won and lost are a person's decision:
    "I'll take it" in a chat is not a sale.

Nothing here calls the AI. Summaries are built from the record, by rules.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.logger import get_logger
from app.models.sales import (
    INBOUND_IGNORED,
    SalesContact,
    SalesConversation,
    SalesEscalation,
    SalesLead,
    SalesLeadActivity,
    SalesMessage,
    SalesSettings,
)
from app.services.sales.config import FieldDef, SalesConfig, quoted, read_config

logger = get_logger(__name__)

RANK = {"ai": 0, "customer": 1, "owner": 2}
MAX_OFFERINGS = 20


class LeadError(ValueError):
    """A change a person asked for that the rules do not allow. The message says why."""


# ---------------------------------------------------------------- values

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def coerce_value(d: FieldDef, value):
    """
    A lead field value in its proper type, or ValueError saying why not.

    The same check for the assistant's tool, the owner's edits and the
    backfill, so a "budget" is always a number and a "date" a real date.
    """
    if value is None or value == "" or value == []:
        raise ValueError("empty")
    t = d.type
    if t in ("number", "money"):
        if isinstance(value, bool):
            raise ValueError("not a number")
        try:
            num = Decimal(str(value).replace(",", "").replace("₹", "").strip())
        except InvalidOperation:
            raise ValueError("not a number") from None
        if num < 0:
            raise ValueError("cannot be negative")
        return int(num) if num == num.to_integral_value() else float(num)
    if t == "boolean":
        if isinstance(value, bool):
            return value
        raise ValueError("must be true or false")
    if t == "choice":
        match = next((o for o in d.options if o.casefold() == str(value).strip().casefold()), None)
        if match is None:
            raise ValueError("must be one of: " + ", ".join(d.options))
        return match
    if t == "multi_choice":
        items = value if isinstance(value, list) else [value]
        out = []
        for item in items:
            match = next((o for o in d.options if o.casefold() == str(item).strip().casefold()), None)
            if match is None:
                raise ValueError("must be from: " + ", ".join(d.options))
            if match not in out:
                out.append(match)
        return out
    if t == "date":
        try:
            return date.fromisoformat(str(value).strip()[:10]).isoformat()
        except ValueError:
            raise ValueError("must be a date written as YYYY-MM-DD") from None
    if t == "email":
        v = str(value).strip()
        if not _EMAIL_RE.match(v):
            raise ValueError("not an email address")
        return v
    if t == "phone":
        digits = "".join(ch for ch in str(value) if ch.isdigit())
        if not 8 <= len(digits) <= 15:
            raise ValueError("not a phone number")
        return digits
    v = str(value).strip()
    if not v:
        raise ValueError("empty")
    return v[:300]


def _fold(s) -> str:
    return re.sub(r"\s+", " ", str(s)).strip().casefold()


def _digits_groups(text: str) -> set[str]:
    return {g.replace(",", "") for g in re.findall(r"\d[\d,]*", text or "")}


def stated_by_customer(d: FieldDef, value, customer_texts: list[str]) -> bool:
    """
    Whether the value appears, as written, in the customer's own words.

    "under 5000" -> budget 5000: yes, customer. "50 lakhs" -> 5000000: no,
    that is the assistant's reading, so it is marked "ai". The point is not
    to doubt the assistant; it is to show the owner which values to glance at.
    """
    joined = " ".join(t for t in customer_texts if t)
    if not joined:
        return False
    if d.type in ("number", "money"):
        n = Decimal(str(value))
        whole = f"{n:f}".rstrip("0").rstrip(".") if "." in f"{n:f}" else f"{n:f}"
        return whole in _digits_groups(joined)
    if d.type == "phone":
        return str(value) in "".join(ch for ch in joined if ch.isdigit() or ch == " ").replace(" ", "")
    if d.type == "boolean":
        return False  # "yes" is too short to find reliably: the assistant's reading
    if d.type == "date":
        return str(value) in joined
    if d.type == "multi_choice":
        return all(_fold(v) in _fold(joined) for v in value)
    if _fold(value) in _fold(joined):
        return True
    if d.type == "text":
        # The assistant tidies free text: "a silk saree for my sister's
        # wedding" is saved as "silk saree for sister's wedding". Those are
        # still her words. Every word saved must be one she wrote, so a word
        # she never used ("Kanchipuram") still marks it the assistant's.
        said = set(_words(joined))
        saved = _words(value)
        return bool(saved) and all(w in said for w in saved)
    return False


# Splits on spaces and punctuation only, so Tamil words, whose vowel signs
# are not letters to Python, stay whole.
_WORD_SPLIT = re.compile(r"[\s.,!?;:\"“”()\[\]{}/\\|*_~-]+")


def _words(text) -> list[str]:
    return [w.strip("'‘’") for w in _WORD_SPLIT.split(_fold(text)) if w.strip("'‘’")]


def _present(v) -> bool:
    return v is not None and v != "" and v != []


def _value(lead: SalesLead, key: str):
    entry = (lead.fields or {}).get(key)
    return entry.get("value") if isinstance(entry, dict) else None


def _trusted_value(lead: SalesLead, key: str, min_source: str):
    """The value, but only if it came from a source at least this sure.

    The problem: the assistant reads "around 5k?" as Budget 5,000. If that
    reading alone could qualify the lead, a guess would look like a fact the
    customer gave. So an AI reading counts only where the business allows it.
    """
    entry = (lead.fields or {}).get(key)
    if not isinstance(entry, dict):
        return None
    if RANK.get(entry.get("source"), 0) < RANK[min_source]:
        return None
    return entry.get("value")


def _field_trust(cfg: SalesConfig | None, key: str) -> str:
    if cfg is None:
        return "customer"
    d = next((f for f in cfg.lead_fields if f.key == key), None)
    return d.trust if d is not None else "customer"


def condition_holds(cond, lead: SalesLead, cfg: SalesConfig | None = None) -> bool:
    v = _trusted_value(lead, cond.field, cond.min_source or _field_trust(cfg, cond.field))
    if cond.op == "present":
        return _present(v)
    if not _present(v):
        return False
    if cond.op == "equals":
        if isinstance(v, str) and isinstance(cond.value, str):
            return _fold(v) == _fold(cond.value)
        return v == cond.value
    if cond.op == "in":
        options = cond.value if isinstance(cond.value, list) else [cond.value]
        values = v if isinstance(v, list) else [v]
        return any(_fold(x) == _fold(o) for x in values for o in options)
    try:
        a, b = Decimal(str(v)), Decimal(str(cond.value))
    except InvalidOperation:
        a, b = str(v), str(cond.value)  # dates compare as YYYY-MM-DD text
    return a >= b if cond.op == "gte" else a <= b


def is_qualified(cfg: SalesConfig, lead: SalesLead) -> bool | None:
    """
    Every lead field marked "required to qualify" has a value. None when the
    business marked no field as required: then "qualified" is not defined
    for it, and analytics says so instead of showing zero.
    """
    required = [f for f in cfg.lead_fields if f.required_to_qualify]
    if not required:
        return None
    return all(_present(_trusted_value(lead, f.key, f.trust)) for f in required)


# ---------------------------------------------------------------- history


@dataclass
class Actor:
    kind: str  # ai | rule | owner | customer | system
    user_id: object = None
    name: str = ""


AI = Actor("ai", None, "Assistant")
RULE = Actor("rule", None, "Qualification rule")
SYSTEM = Actor("system", None, "System")
CUSTOMER = Actor("customer", None, "Customer")


def activity(db, lead: SalesLead, kind: str, actor: Actor, now: datetime, data: dict | None = None,
             message_id=None) -> None:
    db.add(SalesLeadActivity(agent_id=lead.agent_id, lead_id=lead.id, at=now, actor=actor.kind,
                             actor_user_id=actor.user_id, actor_name=actor.name[:255], kind=kind,
                             data=data or {}, message_id=message_id))


# ---------------------------------------------------------------- opening a lead


async def _open_auto_lead(db, agent_id, contact_id):
    return (
        await db.execute(
            select(SalesLead).where(SalesLead.agent_id == agent_id, SalesLead.contact_id == contact_id,
                                    SalesLead.closed_at.is_(None))
            .order_by(SalesLead.created_at.desc()).limit(1)
        )
    ).scalar_one_or_none()


async def current_lead(db, conversation: SalesConversation) -> SalesLead | None:
    """The chat's lead if it is still open, else None. Never creates one."""
    if conversation.lead_id is None:
        return None
    lead = await db.get(SalesLead, conversation.lead_id)
    if lead is None or lead.agent_id != conversation.agent_id or lead.closed_at is not None:
        return None
    return lead


async def ensure_lead(db, conversation: SalesConversation, contact: SalesContact, cfg: SalesConfig,
                      now: datetime, *, message_id=None, created_by: str = "auto") -> SalesLead:
    """
    The open lead this chat's messages belong to, opening one if needed.

    Called under the chat lock. The unique index is the second guard: if a
    backfill or another process opened one a moment ago, this finds it
    instead of making a second.
    """
    lead = await current_lead(db, conversation)
    if lead is not None:
        return lead
    lead = await _open_auto_lead(db, conversation.agent_id, contact.id)
    if lead is not None:
        conversation.lead_id = lead.id
        return lead

    previous = (
        await db.execute(
            select(SalesLead).where(SalesLead.agent_id == conversation.agent_id,
                                    SalesLead.contact_id == contact.id, SalesLead.closed_at.is_not(None))
            .order_by(SalesLead.closed_at.desc()).limit(1)
        )
    ).scalar_one_or_none()
    first = cfg.first_stage()
    first_def = cfg.stage(first)
    values = dict(
        agent_id=conversation.agent_id, contact_id=contact.id, conversation_id=conversation.id,
        title="", stage=first, stage_kind=first_def.kind if first_def else "open", stage_changed_at=now,
        fields={}, suggestions={}, offering_ids=[],
        source="campaign" if conversation.campaign_id else "direct",
        first_campaign_id=conversation.campaign_id, current_campaign_id=conversation.campaign_id,
        created_by=created_by, previous_lead_id=previous.id if previous else None,
        is_returning=previous is not None, last_interaction_at=now, created_at=now, updated_at=now,
    )
    import uuid as _uuid

    new_id = (
        await db.execute(
            pg_insert(SalesLead).values(id=_uuid.uuid4(), won_note="", lost_reason="", **values)
            .on_conflict_do_nothing(
                index_elements=["agent_id", "contact_id"],
                index_where=text("closed_at IS NULL AND created_by IN ('auto', 'backfill')"),
            )
            .returning(SalesLead.id)
        )
    ).scalar_one_or_none()
    if new_id is None:
        lead = await _open_auto_lead(db, conversation.agent_id, contact.id)
        conversation.lead_id = lead.id
        return lead
    lead = await db.get(SalesLead, new_id)
    conversation.lead_id = lead.id
    activity(db, lead, "created", SYSTEM if created_by != "owner" else SYSTEM, now, {
        "stage": first, "source": values["source"],
        "campaign_id": str(conversation.campaign_id) if conversation.campaign_id else None,
        "returning": previous is not None,
        "previous_lead_id": str(previous.id) if previous else None,
    }, message_id=message_id)
    return lead


def note_interaction(lead: SalesLead, at: datetime) -> None:
    if lead.last_interaction_at is None or at > lead.last_interaction_at:
        lead.last_interaction_at = at


def note_campaign(db, lead: SalesLead, campaign_id, now: datetime, message_id=None) -> None:
    """The latest live campaign the customer came through while this lead was open."""
    if campaign_id is None or campaign_id == lead.current_campaign_id:
        return
    old = lead.current_campaign_id
    lead.current_campaign_id = campaign_id
    if lead.first_campaign_id is None and lead.source == "direct" and not lead.fields and not lead.offering_ids:
        # Opened a moment ago by the same message, before the campaign was known.
        lead.first_campaign_id = campaign_id
        lead.source = "campaign"
    activity(db, lead, "campaign", SYSTEM, now, {"from": str(old) if old else None, "to": str(campaign_id)},
             message_id=message_id)


def note_interest(db, lead: SalesLead, offering_ids: list, names: dict, now: datetime, message_id=None) -> None:
    """Items the customer asked about by name (looked up one by one, or photos sent)."""
    new = [str(i) for i in offering_ids if str(i) not in (lead.offering_ids or [])]
    if not new:
        return
    lead.offering_ids = [*(lead.offering_ids or []), *new][-MAX_OFFERINGS:]
    if not lead.title:
        lead.title = (names.get(new[0]) or "")[:200]
    activity(db, lead, "interest", AI, now, {"offerings": [{"id": i, "name": names.get(i, "")} for i in new]},
             message_id=message_id)


# ---------------------------------------------------------------- details


def apply_details(db, lead: SalesLead, cfg: SalesConfig, details: dict, *, source: dict | str,
                  actor: Actor, now: datetime, message_id=None) -> dict:
    """
    Write checked values into the lead. `details` maps key -> value (already
    coerced); `source` is one source for all, or key -> source.

    Returns {"set": [...], "suggested": [...], "unchanged": [...]}.
    """
    defs = {f.key: f for f in cfg.lead_fields}
    fields = dict(lead.fields or {})
    suggestions = dict(lead.suggestions or {})
    out = {"set": [], "suggested": [], "unchanged": []}
    for key, value in details.items():
        if key not in defs:
            continue
        src = source if isinstance(source, str) else source.get(key, "ai")
        entry = {"value": value, "source": src, "at": now.isoformat(),
                 "message_id": str(message_id) if message_id else None,
                 "by": actor.name if actor.kind == "owner" else None}
        cur = fields.get(key)
        if not isinstance(cur, dict) or not _present(cur.get("value")):
            fields[key] = entry
            suggestions.pop(key, None)
            out["set"].append(key)
            activity(db, lead, "detail", actor, now, {"field": key, "old": None, "new": value, "source": src},
                     message_id)
            continue
        same = (_fold(cur["value"]) == _fold(value)) if isinstance(value, str) else cur["value"] == value
        if same:
            if RANK[src] > RANK.get(cur.get("source"), 0):
                fields[key] = {**cur, "source": src, "at": now.isoformat(), "by": entry["by"]}
                activity(db, lead, "detail", actor, now,
                         {"field": key, "old": cur["value"], "new": value, "source": src, "confirmed": True},
                         message_id)
                out["set"].append(key)
            else:
                out["unchanged"].append(key)
            suggestions.pop(key, None)
            continue
        weaker = (src != "owner" and cur.get("source") == "owner") or (src == "ai" and cur.get("source") == "customer")
        if weaker:
            # Something stronger already says otherwise. Keep it, and keep
            # this reading for the owner to look at.
            suggestions[key] = entry
            out["suggested"].append(key)
            activity(db, lead, "suggestion", actor, now,
                     {"field": key, "current": cur["value"], "suggested": value, "source": src}, message_id)
            continue
        fields[key] = entry
        suggestions.pop(key, None)
        out["set"].append(key)
        activity(db, lead, "detail", actor, now, {"field": key, "old": cur["value"], "new": value, "source": src},
                 message_id)
    lead.fields = fields
    lead.suggestions = suggestions
    if out["set"]:
        evaluate(db, lead, cfg, now)
    return out


def evaluate(db, lead: SalesLead, cfg: SalesConfig, now: datetime) -> str | None:
    """
    Re-check qualification and the business's rules after a detail changed.
    Returns the stage the lead moved to, if it moved.
    """
    if is_qualified(cfg, lead) and lead.qualified_at is None:
        lead.qualified_at = now
        activity(db, lead, "qualified", RULE, now, {
            "fields": [f.key for f in cfg.lead_fields if f.required_to_qualify]})
    if lead.closed_at is not None:
        return None
    current = cfg.stage(lead.stage)
    if current is not None and not current.ai_may_set:
        return None  # an owner-only stage: only a person moves it on
    here = cfg.stage_index(lead.stage)
    best, best_index = None, here
    for n, rule in enumerate(cfg.qualification_rules):
        target = cfg.stage(rule.stage)
        if target is None or target.kind != "open" or not target.ai_may_set:
            continue
        idx = cfg.stage_index(rule.stage)
        if idx > best_index and all(condition_holds(c, lead, cfg) for c in rule.all):
            best, best_index = (rule.stage, n), idx
    if best is None:
        return None
    old = lead.stage
    lead.stage, lead.stage_kind, lead.stage_changed_at = best[0], "open", now
    activity(db, lead, "stage", RULE, now, {"from": old, "to": best[0], "rule": best[1] + 1})
    return best[0]


# ---------------------------------------------------------------- what a person does


def move_stage(db, lead: SalesLead, cfg: SalesConfig, to: str, *, actor: Actor, now: datetime,
               note: str = "", won_value=None) -> None:
    """A person moves a lead. Raises LeadError with a plain reason if not allowed."""
    target = cfg.stage(to)
    if target is None:
        raise LeadError(f"'{to}' is not one of this business's stages.")
    if actor.kind != "owner":
        raise LeadError("Only a person can move a lead by hand.")
    if to == lead.stage and (lead.closed_at is None) == (target.kind == "open"):
        raise LeadError("The lead is already at that stage.")
    old_stage, old_kind = lead.stage, lead.stage_kind
    if target.kind == "won":
        if won_value is not None:
            try:
                won_value = Decimal(str(won_value))
            except InvalidOperation:
                raise LeadError("The sale amount must be a number.") from None
            if won_value < 0 or not won_value.is_finite():
                raise LeadError("The sale amount cannot be negative.")
            if won_value >= Decimal("10000000000"):
                raise LeadError("The sale amount is too large.")
            won_value = won_value.quantize(Decimal("0.01"))
        lead.won_at, lead.won_by, lead.won_value, lead.won_note = now, actor.user_id, won_value, note[:2000]
        lead.lost_at, lead.lost_reason = None, ""
        lead.closed_at = now
        kind = "won"
    elif target.kind == "lost":
        lead.lost_at, lead.lost_reason = now, note[:2000]
        lead.won_at, lead.won_by, lead.won_value, lead.won_note = None, None, None, ""
        lead.closed_at = now
        kind = "lost"
    else:
        kind = "reopened" if lead.closed_at is not None else "stage"
        lead.closed_at = None
        lead.won_at, lead.won_by, lead.won_value, lead.won_note = None, None, None, ""
        lead.lost_at, lead.lost_reason = None, ""
    lead.stage, lead.stage_kind, lead.stage_changed_at = to, target.kind, now
    activity(db, lead, kind, actor, now, {
        "from": old_stage, "from_kind": old_kind, "to": to, "note": note[:2000] or None,
        "value": f"{won_value:f}" if isinstance(won_value, Decimal) else None,
    })


# ---------------------------------------------------------------- escalations


def _dedupe_key(reason_code: str, question: str) -> str:
    q = re.sub(r"[^\w]+", " ", (question or "").casefold()).strip()
    return hashlib.sha1(f"{reason_code}|{q}".encode()).hexdigest()[:40]


async def escalate(db, conversation: SalesConversation, *, question: str, reason_code: str, reason: str,
                   now: datetime, message_id=None) -> tuple[SalesEscalation, bool]:
    """
    Record a question for a person. Returns (escalation, is it new).

    The same unresolved question in the same chat is the same escalation:
    its count and time go up, and it is not new, so the owner is not told
    again. Once resolved, asking again opens a new one.
    """
    import uuid as _uuid

    lead = await current_lead(db, conversation)
    key = _dedupe_key(reason_code, question)
    row = (
        await db.execute(
            pg_insert(SalesEscalation)
            .values(id=_uuid.uuid4(), agent_id=conversation.agent_id, conversation_id=conversation.id,
                    lead_id=lead.id if lead else None, question=(question or "")[:2000] or "(no text)",
                    reason_code=reason_code, reason=(reason or "")[:1000], dedupe_key=key, status="open",
                    times_raised=1, message_id=message_id, first_raised_at=now, last_raised_at=now,
                    notify_status="pending", notify_error="", resolved_by_name="", resolution_note="")
            .on_conflict_do_update(
                index_elements=["conversation_id", "dedupe_key"], index_where=text("status = 'open'"),
                set_={"times_raised": SalesEscalation.times_raised + 1, "last_raised_at": now},
            )
            .returning(SalesEscalation.id, text("xmax = 0"))
        )
    ).one()
    esc = await db.get(SalesEscalation, row[0])
    is_new = bool(row[1])
    if is_new and lead is not None:
        activity(db, lead, "escalated", SYSTEM, now,
                 {"escalation_id": str(esc.id), "question": esc.question, "reason": reason_code},
                 message_id=message_id)
    return esc, is_new


async def open_escalations(db, agent_id, conversation_id) -> list[SalesEscalation]:
    return list((
        await db.execute(
            select(SalesEscalation).where(SalesEscalation.agent_id == agent_id,
                                          SalesEscalation.conversation_id == conversation_id,
                                          SalesEscalation.status == "open")
            .order_by(SalesEscalation.first_raised_at)
        )
    ).scalars().all())


async def resolve(db, esc: SalesEscalation, conversation: SalesConversation, *, actor: Actor, note: str,
                  now: datetime) -> None:
    if esc.status != "open":
        raise LeadError("This question is already resolved.")
    esc.status, esc.resolved_at = "resolved", now
    esc.resolved_by, esc.resolved_by_name, esc.resolution_note = actor.user_id, actor.name[:255], note[:2000]
    if esc.lead_id:
        lead = await db.get(SalesLead, esc.lead_id)
        if lead is not None:
            activity(db, lead, "resolved", actor, now,
                     {"escalation_id": str(esc.id), "question": esc.question, "note": note[:2000] or None})
    await db.flush()
    if not await open_escalations(db, conversation.agent_id, conversation.id):
        conversation.needs_attention = False
        conversation.attention_reason = None


# ---------------------------------------------------------------- summaries (rules, not AI)


def _fmt(d: FieldDef, v) -> str:
    if d.type == "money" and isinstance(v, (int, float)):
        return f"₹{v:,}"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, list):
        return ", ".join(map(str, v))
    return str(v)


def date_confirmed(cfg: SalesConfig, lead: SalesLead | None) -> bool:
    """Whether a person has confirmed any date of this lead (a visit, a class, an appointment)."""
    return lead is not None and any(
        f.type == "date" and ((lead.fields or {}).get(f.key) or {}).get("source") == "owner" for f in cfg.lead_fields)


def detail_lines(cfg: SalesConfig, lead: SalesLead, sources: tuple[str, ...] | None = None,
                 mark_ai: bool = False, for_ai: bool = False) -> list[str]:
    """
    `for_ai`: these lines go into the assistant's instructions. Text values are
    quoted, and a date nobody confirmed says that it is only a request.
    """
    out = []
    for f in cfg.lead_fields:
        entry = (lead.fields or {}).get(f.key)
        if not isinstance(entry, dict) or not _present(entry.get("value")):
            continue
        if sources is not None and entry.get("source") not in sources:
            continue
        note = " (AI reading, not confirmed)" if mark_ai and entry.get("source") == "ai" else ""
        value = _fmt(f, entry["value"])
        if for_ai:
            if f.type not in ("money", "number", "date", "boolean"):
                value = quoted(value)
            if f.type == "date" and entry.get("source") != "owner":
                note = " (REQUESTED only; the business has not confirmed it)"
        out.append(f"{f.label}: {value}{note}")
    return out


def summary(cfg: SalesConfig, lead: SalesLead, *, offering_names: list[str], open_questions: list[str]) -> str:
    """One short paragraph from the record. Written by rules, so it cannot drift from the facts."""
    stage = cfg.stage(lead.stage)
    parts = [f"Stage: {stage.label if stage else lead.stage}."]
    if offering_names:
        parts.append("Asked about: " + ", ".join(offering_names[:5]) + ("…" if len(offering_names) > 5 else "") + ".")
    details = detail_lines(cfg, lead, mark_ai=True)
    if details:
        parts.append("; ".join(details) + ".")
    missing = [f.label for f in cfg.lead_fields
               if f.required_to_qualify and not _present(_trusted_value(lead, f.key, f.trust))]
    if missing:
        parts.append("Still needed to qualify: " + ", ".join(missing) + ".")
    if open_questions:
        parts.append(f"Waiting for you: {len(open_questions)} question" + ("s" if len(open_questions) > 1 else "") + ".")
    if lead.is_returning:
        parts.append("Returning customer.")
    return " ".join(parts)


def memory_lines(cfg: SalesConfig, lead: SalesLead | None, open_questions: list[str]) -> list[str]:
    """What the assistant is reminded of about this customer, each turn."""
    lines = []
    if lead is not None:
        # Kept apart so the assistant never treats its own guess as something
        # the customer said, or something said as something confirmed.
        confirmed = detail_lines(cfg, lead, ("owner",), for_ai=True)
        said = detail_lines(cfg, lead, ("customer",), for_ai=True)
        guessed = detail_lines(cfg, lead, ("ai",), for_ai=True)
        if confirmed:
            lines.append("Confirmed by the business: " + "; ".join(confirmed))
        if said:
            lines.append("The customer said: " + "; ".join(said))
        if guessed:
            lines.append("Your own earlier reading, NOT confirmed by the customer (check before relying on it): "
                         + "; ".join(guessed))
    if open_questions:
        lines.append("Questions already passed to the owner: " + "; ".join(quoted(q, 300) for q in open_questions[-5:]))
    return lines


# ---------------------------------------------------------------- phase 2 -> phase 4


async def backfill_conversation(db, conversation: SalesConversation, cfg: SalesConfig, now: datetime) -> dict:
    """
    Give one older chat its lead, copied from the phase 2 fields.

    Nothing is lost: every captured value that fits its field is copied as
    an "ai" detail (that is what it was); one that no longer fits (the field
    was removed, or its type changed) is kept as a suggestion with the reason,
    and the original blob is written into the lead's history verbatim. Old
    open questions become open escalations. Running it again does nothing.
    """
    result = {"lead": False, "details": 0, "kept_as_suggestion": 0, "questions": 0}
    if conversation.lead_id is not None:
        return result
    contact = await db.get(SalesContact, conversation.contact_id)
    has_inbound = (
        await db.execute(
            select(func.count()).select_from(SalesMessage).where(
                SalesMessage.conversation_id == conversation.id, SalesMessage.direction == "in",
                SalesMessage.status != INBOUND_IGNORED)
        )
    ).scalar_one()
    if not has_inbound or contact is None:
        return result
    last_in = conversation.last_inbound_at or conversation.created_at
    lead = await ensure_lead(db, conversation, contact, cfg, now, created_by="backfill")
    result["lead"] = True
    if lead.created_by == "backfill" and lead.last_interaction_at == now:
        lead.last_interaction_at = last_in
        lead.created_at = conversation.created_at
    legacy = dict(conversation.captured_details or {})
    defs = {f.key: f for f in cfg.lead_fields}
    good, kept = {}, {}
    for key, value in legacy.items():
        d = defs.get(key)
        try:
            if d is None:
                raise ValueError("no longer one of this business's lead fields")
            good[key] = coerce_value(d, value)
        except ValueError as exc:
            kept[key] = {"value": value, "source": "ai", "at": now.isoformat(), "message_id": None,
                         "by": None, "note": f"Copied from the old chat record; {exc}."}
    activity(db, lead, "migrated", SYSTEM, now, {
        "captured_details": legacy, "open_questions": list(conversation.open_questions or [])})
    if good:
        apply_details(db, lead, cfg, good, source="ai", actor=SYSTEM, now=now)
        result["details"] = len(good)
    if kept:
        lead.suggestions = {**(lead.suggestions or {}), **kept}
        result["kept_as_suggestion"] = len(kept)
    evaluate(db, lead, cfg, now)
    for q in conversation.open_questions or []:
        at = q.get("at")
        try:
            at = datetime.fromisoformat(at) if at else now
        except ValueError:
            at = now
        await escalate(db, conversation, question=q.get("question") or "", reason_code="other",
                       reason=q.get("reason") or "", now=at)
        result["questions"] += 1
    return result


async def backfill(session_factory, *, agent_id=None, now: datetime) -> dict:
    """Every older chat without a lead. Safe to run again: each chat is done once."""
    totals = {"conversations": 0, "leads": 0, "details": 0, "kept_as_suggestion": 0, "questions": 0}
    async with session_factory() as db:
        q = select(SalesConversation.id).where(SalesConversation.lead_id.is_(None))
        if agent_id is not None:
            q = q.where(SalesConversation.agent_id == agent_id)
        ids = (await db.execute(q)).scalars().all()
    for cid in ids:
        async with session_factory() as db:
            conversation = (
                await db.execute(select(SalesConversation).where(SalesConversation.id == cid)
                                 .with_for_update(of=SalesConversation))
            ).scalar_one()
            settings_row = await db.get(SalesSettings, conversation.agent_id)
            cfg = read_config(settings_row.config if settings_row else None)
            r = await backfill_conversation(db, conversation, cfg, now)
            await db.commit()
        totals["conversations"] += 1
        totals["leads"] += int(r["lead"])
        for k in ("details", "kept_as_suggestion", "questions"):
            totals[k] += r[k]
    return totals


__all__ = [
    "LeadError", "Actor", "AI", "RULE", "SYSTEM", "CUSTOMER", "coerce_value", "stated_by_customer",
    "ensure_lead", "current_lead", "apply_details", "evaluate", "move_stage", "escalate", "resolve",
    "open_escalations", "summary", "memory_lines", "backfill", "backfill_conversation",
]
