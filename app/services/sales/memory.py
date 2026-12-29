"""
Sales Assistant — what the AI remembers about one chat.

The problem: "the second one, in red?"
--------------------------------------
Priya asked about silk sarees, got three suggestions, then wrote "second one
red la irukka?". Without memory the AI cannot know what "second one" is. And
if memory lives only in Redis, a Redis restart in the middle of her chat makes
the assistant forget her completely.

The approach: Postgres is the memory, Redis is only a shortcut
--------------------------------------------------------------
Every message, both ways, is already in sales_messages, including the
owner's saved messages, the buttons she tapped, and the facts (items, final
prices) behind each AI reply. The AI's context is built from those rows:

    the last 20 messages in full, written as short readable lines, e.g.
        [Sent saved message "Welcome" with buttons: Price list | Visit us]
        [Customer tapped button "Price list"]
    plus a rule-built summary of anything older (details she gave, items
    discussed, questions waiting for the owner). No AI writes the summary,
    so it cannot drift from what really happened.

The rendered context is cached in Redis. When a new message arrives, only the
messages newer than the cache are read from Postgres and added; a count check
makes sure nothing was missed, and anything that does not add up triggers a
full rebuild. If Redis is empty, wiped or down, the context is rebuilt from
Postgres. Nothing is lost.

Each cache key holds the business's id and the chat's id, and every query is
filtered by both, so one customer's memory can never appear in another's.
"""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import func, select

from app.logger import get_logger
from app.models.sales import OUT_CANCELLED, OUT_FAILED, SalesConversation, SalesMessage, SalesSettings

logger = get_logger(__name__)

RECENT_MESSAGES = 20
CACHE_TTL_SECONDS = 24 * 3600
# "ctx2": the owner's messages became the owner's own lines (see render_one);
# a context cached in the old shape would still show them as the AI's.
_KEY = "sales:ctx2:{agent}:{conversation}"


def cache_key(agent_id, conversation_id) -> str:
    return _KEY.format(agent=agent_id, conversation=conversation_id)


async def forget(redis, agent_id, conversation_id) -> None:
    """Drop the cached context, so the next read rebuilds it from Postgres."""
    if redis is None:
        return
    try:
        await redis.delete(cache_key(agent_id, conversation_id))
    except Exception as exc:  # noqa: BLE001 — the cache is only a shortcut
        logger.warning("sales_context_cache_forget_failed", error=str(exc))


OWNER_WROTE = ("The owner (a person at the business, not you) wrote to the customer. It is the business's "
               "own word and it stands: ")


def _customer_line(m: SalesMessage) -> str:
    p = m.payload or {}
    if m.kind in ("interactive", "button"):
        return f"[Customer tapped button “{m.body or p.get('button_id') or ''}”]"
    if m.kind == "text":
        return m.body or ""
    words = {"image": "a photo", "document": "a document", "audio": "a voice note",
             "video": "a video", "location": "a location", "sticker": "a sticker"}
    line = f"[Customer sent {words.get(m.kind, 'a ' + m.kind + ' message')}]"
    return f"{line} {m.body}" if m.body else line


def _business_line(m: SalesMessage) -> str:
    p = m.payload or {}
    parts = []
    auto = p.get("automation") or {}
    if p.get("template"):
        why = (f" by the follow-up rule “{auto.get('rule')}”" if auto.get("kind") == "followup" else
               f" in the broadcast “{auto.get('broadcast')}”" if auto.get("kind") == "broadcast" else "")
        parts.append(f"[Sent the approved template “{p['template'].get('name')}”{why}]")
    elif auto.get("kind") == "followup":
        parts.append(f"[Automatic follow-up, rule “{auto.get('rule')}”]")
    if auto.get("date") == "requested":
        parts.append("[Its date is only what the customer asked for; the business has not confirmed it]")
    if p.get("saved_message_name"):
        parts.append(f"[Sent saved message “{p['saved_message_name']}”]")
    if p.get("media"):
        parts.append(f"[Sent {p['media'].get('kind', 'file')}: {p['media'].get('filename', '')}]")
    if m.body:
        parts.append(m.body)
    if p.get("buttons"):
        parts.append("[Buttons: " + " | ".join(b.get("title", "") for b in p["buttons"]) + "]")
    return " ".join(parts) or "[message]"


def _facts_note(m: SalesMessage) -> str | None:
    facts = (m.payload or {}).get("facts") or {}
    items = facts.get("offerings") or []
    if not items:
        return None
    brief = [
        {k: i.get(k) for k in ("id", "name", "final_price", "price", "availability") if i.get(k) is not None}
        for i in items[:10]
    ]
    return ("Items behind your previous reply, in the order you listed them. Prices here may be "
            "OUT OF DATE: call get_offering again before stating any price. "
            + json.dumps(brief, ensure_ascii=False))


def render_one(m: SalesMessage) -> list[dict]:
    """One stored message as the AI reads it (none, one or two lines)."""
    if m.direction == "in":
        if m.kind == "reaction":
            return []
        return [{"role": "user", "content": _customer_line(m)}]
    if m.status in (OUT_FAILED, OUT_CANCELLED):
        return []  # never reached the customer
    if m.sender == "human":
        # The problem: shown as the assistant's own line, the owner's "10% off
        # for two" read to the AI as something IT had said without a lookup,
        # and its rules made it "correct my last message" to the customer.
        # So the owner speaks as the owner: a note the AI cannot take for
        # its own words.
        return [{"role": "system", "content": OWNER_WROTE + _business_line(m)}]
    out = [{"role": "assistant", "content": m.body if m.sender == "ai" else _business_line(m)}]
    note = _facts_note(m) if m.sender == "ai" else None
    if note:
        out.append({"role": "system", "content": note})
    return out


def _entry(m: SalesMessage) -> dict:
    names = [i.get("name") for i in ((m.payload or {}).get("facts") or {}).get("offerings") or [] if i.get("name")]
    entry = {"at": m.created_at.isoformat(), "lines": render_one(m), "items": names}
    if m.direction == "out" and m.sender == "human" and m.body and m.status not in (OUT_FAILED, OUT_CANCELLED):
        entry["owner_text"] = m.body
    return entry


def render_history(rows: list[SalesMessage]) -> list[dict]:
    return [line for m in rows for line in render_one(m)]


def _summary(older_count: int, older_items: list[str], lead_lines: list[str]) -> str | None:
    """
    What the AI is reminded of beyond the recent messages. The customer's
    details and open questions come from the lead and its escalations (phase
    4), the same record the owner sees, so the two cannot disagree.
    """
    lines = []
    if older_count > 0:
        lines.append(f"{older_count} earlier messages are not shown in full.")
    if older_items:
        lines.append("Items discussed earlier: " + ", ".join(older_items[-15:]) + ".")
    lines.extend(lead_lines)
    return " ".join(lines) or None


async def _count(db, agent_id, conversation_id) -> int:
    return (
        await db.execute(
            select(func.count()).select_from(SalesMessage).where(
                SalesMessage.agent_id == agent_id, SalesMessage.conversation_id == conversation_id)
        )
    ).scalar_one()


def _scoped(agent_id, conversation_id):
    return select(SalesMessage).where(SalesMessage.agent_id == agent_id,
                                      SalesMessage.conversation_id == conversation_id)


async def _full(db, agent_id, conversation_id, total: int) -> dict:
    recent = list(reversed((
        await db.execute(_scoped(agent_id, conversation_id)
                         .order_by(SalesMessage.created_at.desc(), SalesMessage.id.desc())
                         .limit(RECENT_MESSAGES))
    ).scalars().all()))
    older_count = max(total - len(recent), 0)
    older_items: list[str] = []
    if older_count and recent:
        older = (
            await db.execute(_scoped(agent_id, conversation_id)
                             .where(SalesMessage.direction == "out", SalesMessage.sender == "ai",
                                    SalesMessage.created_at < recent[0].created_at)
                             .order_by(SalesMessage.created_at).limit(200))
        ).scalars().all()
        for m in older:
            for name in _entry(m)["items"]:
                if name not in older_items:
                    older_items.append(name)
    return {"count": total, "older_count": older_count, "older_items": older_items,
            "entries": [_entry(m) for m in recent]}


async def _extend(db, agent_id, conversation_id, cached: dict, total: int) -> dict | None:
    """
    Add only the messages that arrived since the cache was written.

    Returns None when the cache cannot be trusted to extend: if the number of
    new rows found does not explain the new total (a message was stored with
    an earlier timestamp than the cache's newest), it is rebuilt in full.
    """
    newest = cached["entries"][-1]["at"] if cached.get("entries") else None
    if newest is None:
        return None
    rows = (
        await db.execute(_scoped(agent_id, conversation_id)
                         .where(SalesMessage.created_at > datetime.fromisoformat(newest))
                         .order_by(SalesMessage.created_at, SalesMessage.id))
    ).scalars().all()
    if cached["count"] + len(rows) != total:
        return None
    entries = cached["entries"] + [_entry(m) for m in rows]
    older_count, older_items = cached["older_count"], list(cached["older_items"])
    while len(entries) > RECENT_MESSAGES:
        dropped = entries.pop(0)
        older_count += 1
        for name in dropped["items"]:
            if name not in older_items:
                older_items.append(name)
    return {"count": total, "older_count": older_count, "older_items": older_items, "entries": entries}


async def load_context(db, redis, agent_id, conversation_id) -> tuple[dict, str]:
    """
    The chat's context, and where it came from:

        "cache"     Redis had it (extended with any newer messages)
        "postgres"  rebuilt from Postgres (first time, or Redis lost it)
    """
    total = await _count(db, agent_id, conversation_id)
    key = cache_key(agent_id, conversation_id)
    state, source = None, "postgres"
    if redis is not None:
        try:
            raw = await redis.get(key)
            if raw:
                cached = json.loads(raw)
                state = cached if cached.get("count") == total else await _extend(
                    db, agent_id, conversation_id, cached, total)
                source = "cache" if state is not None else "postgres"
        except Exception as exc:  # noqa: BLE001 — Redis is only a shortcut
            logger.warning("sales_context_cache_read_failed", error=str(exc))
            state = None
    if state is None:
        state = await _full(db, agent_id, conversation_id, total)
        source = "postgres"
    if redis is not None:
        try:
            await redis.set(key, json.dumps(state, ensure_ascii=False), ex=CACHE_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sales_context_cache_write_failed", error=str(exc))
    conversation = (
        await db.execute(select(SalesConversation).where(SalesConversation.id == conversation_id,
                                                         SalesConversation.agent_id == agent_id))
    ).scalar_one()
    from app.services.sales import leads
    from app.services.sales.config import read_config

    lead = await leads.current_lead(db, conversation)
    open_qs = [e.question for e in await leads.open_escalations(db, agent_id, conversation_id)]
    settings_row = await db.get(SalesSettings, agent_id)
    cfg = read_config(settings_row.config if settings_row else None)
    lead_lines = leads.memory_lines(cfg, lead, open_qs)
    context = {
        "summary": _summary(state["older_count"], state["older_items"], lead_lines),
        "messages": [line for e in state["entries"] for line in e["lines"]],
        # What the owner wrote in the recent chat: the guard lets the AI repeat
        # an offer the owner made ("10% off, as Lakshmi said").
        "owner_texts": [e["owner_text"] for e in state["entries"] if e.get("owner_text")],
        "date_confirmed": leads.date_confirmed(cfg, lead),
    }
    return context, source
