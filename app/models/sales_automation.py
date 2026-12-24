"""
Sales Assistant, phase 5: Meta templates, marketing consent, follow-ups, broadcasts.

The problem: until now the assistant only ever answered. If Priya asked about
a saree and went quiet, nothing reminded her. If the shop wanted to tell its
customers about Pongal, there was no safe way to do it. And after 24 hours of
silence WhatsApp only allows a message Meta approved in advance.

These tables let a business follow up and announce, without ever messaging
someone who did not agree to it:

    sales_templates              how THIS business fills a Meta-approved
                                 template: which customer or lead value goes
                                 into each {{variable}}, and what each button does
    sales_consent_events         every marketing yes and no, append-only
    sales_followup_rules         "if X, wait Y, then send Z", set up by the owner
    sales_followups              each planned follow-up, from scheduled to sent
                                 or cancelled, with why
    sales_broadcasts             one announcement to many customers
    sales_broadcast_recipients   one row per customer per broadcast

They are separate from the reminder engine's occurrences on purpose: a
missed sales follow-up must never be able to touch Amma's 9pm tablet.

The template wording and approval itself stay in whatsapp_template_statuses,
copied from Meta (services/whatsapp_approvals.py). Nothing here can make a
template "approved": only Meta's answer can.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _agent_fk():
    return mapped_column(UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)


# ---------------------------------------------------------------- templates


class SalesTemplate(Base):
    """How one business fills one Meta template (name + language)."""

    __tablename__ = "sales_templates"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = _agent_fk()
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    language: Mapped[str] = mapped_column(String(15), nullable=False)
    # "body.1" / "header.1" / "button.0" -> {"source": "customer.name", "fallback": "there"}
    # or {"source": "fixed", "value": "..."} or, for a media header,
    # {"source": "media", "media_id": "<SalesMedia id>"}.
    variables: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Quick-reply index -> the same action shape saved-message buttons use:
    # {"type": "ask_ai"} | {"type": "send_saved_message", ...} | {"type": "request_human"} | {"type": "opt_out"}
    button_actions: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)

    __table_args__ = (UniqueConstraint("agent_id", "name", "language", name="uq_sales_templates_agent_name_lang"),)


# ---------------------------------------------------------------- consent


CONSENT_PURPOSES = ("marketing",)
CONSENT_SOURCES = (
    "customer_start",     # the customer sent START (or a resubscribe word) on WhatsApp
    "customer_button",    # the customer tapped an opt-in button
    "owner_recorded",     # the owner recorded consent given elsewhere, with evidence
    "customer_stop",      # the customer sent STOP
    "template_button",    # the customer tapped a "stop promotions" template button
    "owner_revoked",      # the owner withdrew it (the customer asked by phone, say)
)


class SalesConsentEvent(Base):
    """One yes or no to marketing, never edited or deleted."""

    __tablename__ = "sales_consent_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = _agent_fk()
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False)
    purpose: Mapped[str] = mapped_column(String(20), nullable=False, default="marketing")
    status: Mapped[str] = mapped_column(String(10), nullable=False)  # granted | revoked
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    # What was agreed to, in words ("Offers and new arrivals from Kanchi Silks").
    scope: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Where it came from: the customer's message, or the owner's note.
    evidence: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    by_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    __table_args__ = (Index("ix_sales_consent_events_contact", "contact_id", "at"),)


# ---------------------------------------------------------------- follow-ups


FOLLOWUP_TRIGGERS = ("no_reply", "stage_stuck", "callback_due", "date_approaching", "offer_expiring")
FOLLOWUP_STATES = ("scheduled", "claimed", "sent", "cancelled", "skipped", "failed", "uncertain")


class SalesFollowupRule(Base):
    """'If this happens, wait this long, then send this.' Set up by the owner."""

    __tablename__ = "sales_followup_rules"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = _agent_fk()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    delay_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=1440)
    # callback_due / date_approaching: which lead detail holds the date, and
    # what time of day (business time) that date means.
    date_field: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    at_time: Mapped[str] = mapped_column(String(5), nullable=False, default="10:00")
    stages: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # empty: any open stage
    campaign_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # empty: any
    # service: about something the customer asked for. marketing: a promotion;
    # needs the customer's marketing consent.
    purpose: Mapped[str] = mapped_column(String(10), nullable=False, default="service")
    saved_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_saved_messages.id", ondelete="SET NULL"), nullable=True)
    template_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_templates.id", ondelete="SET NULL"), nullable=True)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # A reply from the customer cancels this rule's waiting follow-ups. Off
    # for a visit reminder, say, where "ok, see you" must not cancel it.
    cancel_on_reply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    quiet_start: Mapped[str] = mapped_column(String(5), nullable=False, default="21:00")
    quiet_end: Mapped[str] = mapped_column(String(5), nullable=False, default="09:00")
    # When this rule was last switched on, or its timing last changed. Silence
    # that was already overdue at that moment is left alone: switching a rule
    # on must not message everyone who went quiet months ago.
    active_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # date_approaching: only remind about a date a person confirmed. A date the
    # customer asked for is a request, not an appointment.
    confirmed_date_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)


class SalesFollowup(Base):
    """One planned follow-up for one lead. Its status says exactly what happened."""

    __tablename__ = "sales_followups"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = _agent_fk()
    rule_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_followup_rules.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_conversations.id", ondelete="CASCADE"), nullable=False)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=True)
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # What this follow-up is about ("last customer message at 10:02", "visit on
    # 2026-12-21"). Part of the idempotency key: the same thing is planned once.
    anchor: Mapped[str] = mapped_column(String(80), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="scheduled")
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # saved | template: what was (or would have been) sent.
    kind: Mapped[str | None] = mapped_column(String(10), nullable=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_messages.id", ondelete="SET NULL"), nullable=True)
    reason_code: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # exact: the customer's message names this one (WhatsApp's reply arrow or
    # a button on it). inferred: it was simply the last thing we had sent.
    reply_match: Mapped[str | None] = mapped_column(String(10), nullable=True)
    reply_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_messages.id", ondelete="SET NULL"), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_sales_followups_key"),
        Index("ix_sales_followups_due", "status", "due_at"),
        Index("ix_sales_followups_conversation", "conversation_id", "status"),
    )


# ---------------------------------------------------------------- broadcasts


BROADCAST_STATES = ("draft", "scheduled", "sending", "completed", "cancelled")
RECIPIENT_STATES = ("pending", "claimed", "sent", "failed", "skipped", "cancelled", "uncertain")


class SalesBroadcast(Base):
    """One announcement, sent with an approved template to customers who agreed to promotions."""

    __tablename__ = "sales_broadcasts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = _agent_fk()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    template_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_templates.id", ondelete="SET NULL"), nullable=True)
    # {"data": "real"|"test", "stages": [...], "campaign_ids": [...], "offering_ids": [...],
    #  "fields": [{"field": "...", "op": "equals", "value": ...}]}
    audience: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Values for this broadcast only, over the template's own mapping
    # ({"body.2": {"source": "fixed", "value": "20% off"}}).
    variables: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="draft")
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    per_minute: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    confirmed_by_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_recipients: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # What the owner was last shown (phase 6): the exact people, and a
    # fingerprint of the template, its blanks and the settings. The
    # confirmation names this preview, so it can only mean these people and
    # this content. Large, so loaded only when asked for.
    preview: Mapped[dict | None] = mapped_column(JSON, nullable=True, deferred=True)
    # The fingerprint of the content confirmed. Anything else is not sent.
    confirmed_content: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)

    __table_args__ = (Index("ix_sales_broadcasts_due", "status", "scheduled_at"),)


class SalesBroadcastRecipient(Base):
    """One customer in one broadcast. A customer is in a broadcast at most once."""

    __tablename__ = "sales_broadcast_recipients"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    broadcast_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_broadcasts.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[uuid.UUID] = _agent_fk()
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_conversations.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending")
    reason_code: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_messages.id", ondelete="SET NULL"), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reply_match: Mapped[str | None] = mapped_column(String(10), nullable=True)  # exact | inferred
    reply_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_messages.id", ondelete="SET NULL"), nullable=True)
    # The customer answered this broadcast with STOP, or stopped promotions.
    unsubscribed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("broadcast_id", "contact_id", name="uq_sales_broadcast_recipient"),
        Index("ix_sales_broadcast_recipients_status", "broadcast_id", "status"),
    )
