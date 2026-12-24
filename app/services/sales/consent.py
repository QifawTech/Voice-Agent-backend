"""
Sales Assistant, phase 5: marketing consent, explicit and on the record.

The problem: Karthik messaged Chennai Homes once to ask the price of a 2BHK.
That is not a "yes, send me offers". If the builder starts sending him
promotions, he blocks the number, reports it, and WhatsApp lowers the
business's quality rating. Meta's policy: a business may message a person
only after that person opted in, and must honour every opt-out.

So a promotion goes only to someone with a recorded yes, and every yes and
no is written down for good (sales_consent_events): what they agreed to,
how, when, and who recorded it. Nothing is ever edited or deleted.

Three different things, kept apart:

  - STOP (contacts.opted_out_at): no automated messages at all from this
    business. The customer can still write in, and a person can still
    answer their own questions. Recorded here too, as a marketing "no".
  - Marketing consent (contacts.marketing_opt_in_at): promotions allowed.
    Only an explicit yes sets it: the customer tapping an opt-in button,
    or the owner recording consent given elsewhere, with evidence.
  - An enquiry: neither. Writing in about a product never counts as consent.

The contact's two columns are only a quick copy of the latest events, so the
inbox and the audience filter need no history scan. Each business is
separate: Karthik saying STOP to the builder changes nothing for his gym.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from app.models.sales import SalesContact
from app.models.sales_automation import SalesConsentEvent


@dataclass(frozen=True)
class ConsentState:
    marketing: bool  # promotions may be sent
    opted_out: bool  # sent STOP: nothing automated at all
    since: datetime | None
    source: str | None

    @property
    def label(self) -> str:
        if self.opted_out:
            return "Sent STOP"
        return "Agreed to offers" if self.marketing else "No marketing consent"


def state_of(contact: SalesContact) -> ConsentState:
    return ConsentState(
        marketing=contact.opted_out_at is None and contact.marketing_opt_in_at is not None,
        opted_out=contact.opted_out_at is not None,
        since=contact.marketing_opt_in_at if contact.marketing_opt_in_at else contact.opted_out_at,
        source=contact.marketing_opt_in_source,
    )


def can_promote(contact: SalesContact) -> bool:
    return state_of(contact).marketing


def _event(db, contact: SalesContact, *, status: str, source: str, scope: str = "", evidence: str = "",
           reason: str = "", message_id=None, by_user_id=None, by_name: str = "", now: datetime) -> SalesConsentEvent:
    ev = SalesConsentEvent(agent_id=contact.agent_id, contact_id=contact.id, purpose="marketing", status=status,
                           source=source, scope=scope[:300], evidence=evidence[:2000], reason=reason[:1000],
                           message_id=message_id, by_user_id=by_user_id, by_name=by_name[:255], at=now)
    db.add(ev)
    return ev


def grant(db, contact: SalesContact, *, source: str, scope: str, evidence: str, now: datetime,
          message_id=None, by_user_id=None, by_name: str = "") -> SalesConsentEvent:
    """
    Record an explicit yes to promotions.

    Refused for someone who sent STOP and has not sent START since: their
    STOP is the newer, stronger answer, and only they can undo it.
    """
    if contact.opted_out_at is not None:
        raise ValueError("This customer sent STOP. Only they can undo that, by sending START.")
    contact.marketing_opt_in_at = now
    contact.marketing_opt_in_source = {"customer_button": "customer tapped an opt-in button",
                                       "owner_recorded": f"recorded by {by_name or 'the owner'}",
                                       "customer_start": "customer sent START"}.get(source, source)[:100]
    return _event(db, contact, status="granted", source=source, scope=scope, evidence=evidence,
                  message_id=message_id, by_user_id=by_user_id, by_name=by_name, now=now)


def revoke(db, contact: SalesContact, *, source: str, reason: str, now: datetime, message_id=None,
           by_user_id=None, by_name: str = "", evidence: str = "") -> SalesConsentEvent:
    """Record a no to promotions. Always allowed, always recorded, even if already off."""
    contact.marketing_opt_in_at = None
    return _event(db, contact, status="revoked", source=source, reason=reason, evidence=evidence,
                  message_id=message_id, by_user_id=by_user_id, by_name=by_name, now=now)


async def history(db, contact_id) -> list[SalesConsentEvent]:
    return list((await db.execute(select(SalesConsentEvent).where(SalesConsentEvent.contact_id == contact_id)
                                  .order_by(SalesConsentEvent.at, SalesConsentEvent.id))).scalars().all())


async def on_stop(db, contact: SalesContact, *, reason: str, now: datetime, message_id=None,
                  source: str = "customer_stop") -> None:
    """The customer sent STOP (or tapped a STOP button). The opt-out columns are set by the caller."""
    revoke(db, contact, source=source, reason=reason, now=now, message_id=message_id)


async def on_start(db, contact: SalesContact, *, now: datetime, message_id=None, text: str = "") -> bool:
    """
    The customer sent START after a STOP. Returns whether promotions resume.

    START lifts the STOP: answers and follow-ups about their own enquiry may
    go again. It gives back marketing consent only if they had it before the
    STOP: that is a resubscription. Someone who never agreed to promotions
    has not agreed now either: "START" means "talk to me again", not "send
    me offers". They can still tap an opt-in button later.
    """
    events = await history(db, contact.id)
    stops = [i for i, ev in enumerate(events) if ev.source == "customer_stop"]
    previous_grant = None
    if stops:
        before = events[:stops[-1]]
        if before and before[-1].status == "granted":
            previous_grant = before[-1]
    if previous_grant is not None:
        contact.marketing_opt_in_at = now
        contact.marketing_opt_in_source = "resubscribed with START"
        _event(db, contact, status="granted", source="customer_start", scope=previous_grant.scope,
               evidence=f"Customer sent “{text[:100]}” after STOP; they had agreed to offers before "
                        f"({previous_grant.at:%d %b %Y}).", message_id=message_id, now=now)
        return True
    contact.marketing_opt_in_at = None
    return False
