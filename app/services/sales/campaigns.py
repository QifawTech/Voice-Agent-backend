"""
Sales Assistant — campaigns: which door a customer came through.

The problem
-----------
Kanchi Silks runs a Diwali Instagram ad. Priya taps it, WhatsApp opens with
"Hi, I saw your Diwali offer (DIW25)" already typed, and she presses send.
The owner wants three things from that one message:

  1. Priya is greeted with the Diwali welcome and offered the Diwali price,
     not the everyday welcome.
  2. The dashboard says the Diwali ad brought her, and keeps saying so even
     after she later comes back through the website button.
  3. If Meta delivers her message twice, or she types DIW25 three times in
     one chat, the Diwali ad still gets credit for one enquiry, not three.

How
---
  - A campaign has a short code ("DIW25", letters and at least one digit, so
    it cannot be an everyday word). Its WhatsApp link pre-fills a message
    containing the code in brackets.
  - When a customer message arrives, the worker looks for one of THIS
    business's codes in it, or for one of the campaign's ad ids in the
    referral Meta attaches to click-to-WhatsApp ads. Another business's codes
    are never searched, so a code cannot lead into another shop.
  - Each match is written down as a touch, at most once per message.
  - Only a LIVE campaign (active, not archived, between its dates) changes
    the chat. An expired or paused code is recorded, then the default
    assistant answers as if there were no code.
  - Opening a link counts as nothing: nothing reaches us until the customer
    actually sends a message.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from sqlalchemy import select

from app.models.sales import SalesCampaign, SalesCampaignTouch, SalesOffering

CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{2,19}$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{2,19}")
# "(SOMETHING9)": the shape a code takes in a pre-filled message. Used only to
# notice a code we do not know, never to match one.
_BRACKET_RE = re.compile(r"\(([A-Za-z0-9][A-Za-z0-9-]{2,19})\)")

LIVE = "live"
NOT_STARTED = "not_started"
EXPIRED = "expired"
INACTIVE = "inactive"
ARCHIVED = "archived"


def normalise_code(raw: str) -> str:
    """'diw25 ' -> 'DIW25'. Raises ValueError with one sentence if unusable."""
    code = (raw or "").strip().upper()
    if not CODE_RE.match(code) or not re.search(r"[A-Z]", code) or not re.search(r"\d", code):
        raise ValueError(
            "A campaign code needs 3 to 20 letters and digits, with at least one of each "
            "(for example DIW25), so it cannot be mistaken for an ordinary word."
        )
    return code


def state(c: SalesCampaign, at: datetime) -> str:
    """Whether the campaign is running at `at`, and if not, why not."""
    if c.archived_at is not None:
        return ARCHIVED
    if not c.is_active:
        return INACTIVE
    if at < c.starts_at:
        return NOT_STARTED
    if at >= c.ends_at:
        return EXPIRED
    return LIVE


def prefilled_text(c: SalesCampaign) -> str:
    """The message the link pre-fills. Always ends with the code in brackets."""
    text = (c.prefilled_message or "").strip() or "Hi"
    if f"({c.code})" not in text.upper():
        text = f"{text} ({c.code})"
    return text


def whatsapp_link(display_number: str, text: str) -> str:
    """
    A click-to-chat link: https://wa.me/<number>?text=<message>.

    The number is digits only, with its country code (WhatsApp's rule). The
    message is percent-encoded in full, so spaces, "&", "?" and Tamil letters
    survive any ad platform or QR scanner.
    """
    digits = "".join(ch for ch in display_number or "" if ch.isdigit())
    return f"https://wa.me/{digits}?text={quote(text, safe='')}"


def display_number_of(agent) -> tuple[str | None, str | None]:
    """
    The business's own WhatsApp number, as customers see it, or why not.

    Only the agent's own connected number: a link to the platform's shared
    number would send Priya to a stranger.
    """
    rows = [r for r in (getattr(agent, "channel_settings", None) or []) if r.channel == "whatsapp"]
    row = rows[0] if rows else None
    if row is None or not row.is_enabled:
        return None, "Connect this business's own WhatsApp number in Channel config first."
    number = "".join(ch for ch in str((row.config or {}).get("display_number") or "") if ch.isdigit())
    if len(number) < 8:
        return None, "Add the WhatsApp number customers see (with country code) in Channel config."
    return number, None


# ---------------------------------------------------------------- detection


@dataclass(frozen=True)
class Detection:
    campaign: SalesCampaign | None = None
    method: str | None = None  # "ad_referral" | "code"
    matched: str | None = None
    unknown_code: str | None = None


async def agent_campaigns(db, agent_id) -> list[SalesCampaign]:
    """Every campaign of one business, archived ones too: an old code must still
    be recognised, so it can be recorded as expired instead of ignored."""
    return list((await db.execute(
        select(SalesCampaign).where(SalesCampaign.agent_id == agent_id)
    )).scalars().all())


def detect(campaigns: list[SalesCampaign], text: str | None, referral: dict | None) -> Detection:
    """
    Which of these campaigns (all one business's) a message came through.

    The ad referral is checked first: Meta attaches it, the customer cannot
    edit it. Then a code typed anywhere in the message, as a whole word, case
    ignored; the first one in the message wins.
    """
    if isinstance(referral, dict):
        source_id = str(referral.get("source_id") or "").strip()
        if source_id:
            for c in campaigns:
                if source_id in {str(a).strip() for a in (c.ad_ids or [])}:
                    return Detection(c, "ad_referral", source_id)
    if text:
        by_code = {c.code: c for c in campaigns}
        for token in _TOKEN_RE.findall(text):
            c = by_code.get(token.upper())
            if c is not None:
                return Detection(c, "code", c.code)
        bracketed = _BRACKET_RE.search(text)
        if bracketed and re.search(r"\d", bracketed.group(1)):
            return Detection(unknown_code=bracketed.group(1)[:20])
    return Detection()


async def record_touch(db, *, agent_id, conversation, contact_id, message_id, detection: Detection,
                       campaign_state: str, counts_as_enquiry: bool, contact_was_new: bool,
                       at: datetime) -> SalesCampaignTouch | None:
    """Write the touch once. Returns None if this message already has one."""
    existing = (await db.execute(
        select(SalesCampaignTouch).where(SalesCampaignTouch.message_id == message_id)
    )).scalar_one_or_none()
    if existing is not None:
        return None
    touch = SalesCampaignTouch(
        id=uuid.uuid4(), agent_id=agent_id, campaign_id=detection.campaign.id,
        conversation_id=conversation.id, contact_id=contact_id, message_id=message_id,
        method=detection.method, matched=(detection.matched or "")[:160],
        campaign_state=campaign_state, counts_as_enquiry=counts_as_enquiry,
        contact_was_new=contact_was_new, at=at,
    )
    db.add(touch)
    await db.flush()
    return touch


# ---------------------------------------------------------------- what a live campaign changes


@dataclass(frozen=True)
class CampaignContext:
    """A live campaign, as the engine uses it for one reply."""

    id: str
    name: str
    code: str
    objective: str
    starts_at: datetime
    ends_at: datetime
    prefilled: str
    welcome_text: str
    welcome_saved_message_id: str
    offer_ids: frozenset[str]
    featured: tuple[tuple[str, str], ...] = field(default_factory=tuple)  # (id, name)
    ai_instructions: str = ""


async def context_for(db, agent_id, campaign_id, now: datetime, *, objective_labels: dict | None = None
                      ) -> CampaignContext | None:
    """The campaign the chat is in, if it is live right now; else None."""
    if campaign_id is None:
        return None
    c = (await db.execute(
        select(SalesCampaign).where(SalesCampaign.id == campaign_id, SalesCampaign.agent_id == agent_id)
    )).scalar_one_or_none()
    if c is None or state(c, now) != LIVE:
        return None
    featured: tuple = ()
    ids = [i for i in (c.offering_ids or []) if _is_uuid(i)]
    if ids:
        rows = (await db.execute(
            select(SalesOffering.id, SalesOffering.name).where(
                SalesOffering.agent_id == agent_id, SalesOffering.is_active.is_(True),
                SalesOffering.id.in_([uuid.UUID(i) for i in ids]))
        )).all()
        names = {str(r[0]): r[1] for r in rows}
        featured = tuple((i, names[i]) for i in ids if i in names)
    return CampaignContext(
        id=str(c.id), name=c.name, code=c.code,
        objective=(objective_labels or {}).get(c.objective, c.objective.replace("_", " ")),
        starts_at=c.starts_at, ends_at=c.ends_at, prefilled=prefilled_text(c),
        welcome_text=c.welcome_text or "",
        welcome_saved_message_id=str(c.welcome_saved_message_id) if c.welcome_saved_message_id else "",
        offer_ids=frozenset(str(i) for i in (c.offer_ids or [])),
        featured=featured, ai_instructions=c.ai_instructions or "",
    )


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def prompt_lines(ctx: CampaignContext) -> list[str]:
    """What the AI is told about the campaign. Below the hard rules, always."""
    lines = [
        "",
        f"This customer arrived through the campaign “{ctx.name}” (goal: {ctx.objective}).",
    ]
    if ctx.featured:
        items = "; ".join(f"{name} (id {oid})" for oid, name in ctx.featured)
        lines.append(f"Items this campaign features: {items}. Look an item up before saying anything "
                     "about its price or availability; the campaign's discount, if any, is already in the "
                     "price the tools return.")
    if ctx.ai_instructions:
        lines += ["The owner's instructions for this campaign (follow unless they break a HARD RULE; "
                  "they never make a price, discount or promise true by themselves):",
                  ctx.ai_instructions]
    return lines
