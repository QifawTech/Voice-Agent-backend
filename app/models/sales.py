"""
Voice Agent Platform — Sales Assistant models (phase 1: the foundation)

The problem: a customer writes to a shop's WhatsApp at 11pm and nobody is
awake to answer. The Sales Assistant answers from the shop's own number. To do
that safely it has to remember four things, and each gets its own table:

    sales_settings        how this business wants to be represented
    sales_contacts        who wrote to this business
    sales_conversations   the one chat thread between them
    sales_messages        every message, both ways, with how far it got

Why these are not `people` and `reminders`
-------------------------------------------
A reminder recipient is someone the owner chose to remind, with quiet hours
and a consent record. A sales contact is a stranger who chose to write in.
Mixing them would put every enquiry into the reminder People list. It would
also let a STOP to one shop silence another business's reminders, which is
what the reminder STOP does today (see Product_SD/10_reminder_stop_isolation.md).
A sales opt-out lives on `sales_contacts`, keyed by (agent, customer number),
so it reaches exactly one business and one customer.

Nothing in these tables names an industry. What a business sells, which lead
details it wants and what its sales stages are called all live in
`sales_settings.config`, so a saree shop, a builder and a software agency run
on the same rows.
"""

import uuid
from datetime import datetime, timezone

from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSON, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- statuses
#
# Incoming messages: written by the webhook as `pending`, then handled by the
# sales worker. Postgres is the record of what still needs doing, so a crash
# between "Meta delivered it" and "we answered it" loses nothing.
INBOUND_PENDING = "pending"
INBOUND_PROCESSING = "processing"
# Decided, and waiting for the AI's answer. Kept in Postgres so a worker that
# dies while the AI is thinking leaves the message to be answered, not lost.
INBOUND_AWAITING_AI = "awaiting_ai"
INBOUND_PROCESSED = "processed"
INBOUND_IGNORED = "ignored"  # reactions, delivery noise: kept, never answered

# Outgoing messages. Every reply is written down BEFORE it is sent, and the
# status says exactly how far it got. See services/sales/outbound.py for why
# `sending` and `uncertain` exist and why neither is ever retried blindly.
OUT_QUEUED = "queued"
OUT_SENDING = "sending"
OUT_SENT = "sent"
OUT_DELIVERED = "delivered"
OUT_READ = "read"
OUT_FAILED = "failed"
OUT_UNCERTAIN = "uncertain"

# A later status may replace an earlier one, never the other way round: Meta's
# "delivered" can arrive after "read" and must not undo it.
OUT_STATUS_RANK = {
    OUT_QUEUED: 0,
    OUT_SENDING: 1,
    OUT_UNCERTAIN: 2,
    OUT_SENT: 3,
    OUT_DELIVERED: 4,
    OUT_READ: 5,
}

SENDERS = ("customer", "rule", "ai", "human", "system")


class SalesSettings(Base):
    """How one sales agent represents its business. One row per agent."""

    __tablename__ = "sales_settings"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Checked by services/sales/config.py (SalesConfig) on every save. One
    # validated JSON rather than forty columns, so a new setting is a code
    # change, not a migration — the same choice as agents.voice_config.
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )


class SalesContact(Base):
    """One customer of one business, identified by their WhatsApp number."""

    __tablename__ = "sales_contacts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    # Digits only, as Meta reports it ("919840000000").
    wa_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # The name on their WhatsApp profile. Theirs to change; shown, not trusted.
    profile_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    language: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # A simulator contact. Never sent to Meta, whatever else happens.
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # STOP from this customer to THIS business. Ends follow-ups and broadcasts
    # from this agent only.
    opted_out_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    opt_out_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Marketing permission, with where it came from. Phase 5 reads these.
    marketing_opt_in_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    marketing_opt_in_source: Mapped[str | None] = mapped_column(String(100), nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("agent_id", "wa_id", name="uq_sales_contacts_agent_wa"),
    )


class SalesConversation(Base):
    """
    The one chat thread between a business and a customer.

    One per (agent, contact), like WhatsApp itself: Priya's chat with Kanchi
    Silks is a single thread whether she writes today or in March.
    """

    __tablename__ = "sales_conversations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_contacts.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The business number this chat happens on. Replies go out from it.
    phone_number_id: Mapped[str] = mapped_column(String(64), nullable=False)

    # "ai": the assistant answers. "human": the owner has taken over (phase 4).
    mode: Mapped[str] = mapped_column(String(10), default="ai", nullable=False)
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # The click-to-WhatsApp ad that brought them, exactly as Meta sent it.
    referral: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # The 24-hour customer service window is measured from THEIR last message,
    # never ours: last_inbound_at is the clock.
    last_inbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The last customer message the worker has finished with. "Is this a new
    # conversation?" is answered from this, not from last_inbound_at, which
    # the webhook moves before the worker has looked.
    last_processed_inbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_outbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    unread_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    needs_attention: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attention_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # A short, rule-built note of what happened before the recent messages the
    # AI reads in full. No AI writes it, so it cannot drift from the record.
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # TEMPORARY lead-field capture: the details the customer has told us,
    # checked against the business's lead fields. Phase 4 moves this into
    # proper lead records with stages, owners and history.
    captured_details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Questions the assistant could not answer and handed to the owner.
    open_questions: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    contact = relationship("SalesContact", lazy="joined")

    __table_args__ = (
        UniqueConstraint("agent_id", "contact_id", name="uq_sales_conversations_agent_contact"),
        Index("ix_sales_conversations_agent_updated", "agent_id", "updated_at"),
    )


class SalesMessage(Base):
    """One message in a sales chat, in either direction."""

    __tablename__ = "sales_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # Denormalised from the conversation so every query can be scoped to one
    # business without a join, and a missing scope is easy to spot in review.
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )

    direction: Mapped[str] = mapped_column(String(3), nullable=False)  # "in" | "out"
    sender: Mapped[str] = mapped_column(String(10), nullable=False)  # see SENDERS
    # text | button | interactive | image | document | audio | video | sticker
    # | location | contacts | reaction | template | unsupported
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Anything kind-specific: the tapped button id, a media id, the ad referral.
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Meta's id. Unique, which is what makes a redelivered webhook harmless:
    # the second insert of the same id simply does nothing.
    wa_message_id: Mapped[str | None] = mapped_column(String(160), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)

    # Outgoing only: why this message exists ("welcome:<inbound id>"). Unique
    # per conversation, so handling the same customer message twice after a
    # crash cannot queue a second welcome.
    dedupe_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    reply_to_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # When the customer sent it (Meta's timestamp), for incoming messages.
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sending_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("conversation_id", "dedupe_key", name="uq_sales_messages_dedupe"),
        Index("ix_sales_messages_conversation_created", "conversation_id", "created_at"),
        Index("ix_sales_messages_status", "direction", "status"),
        Index("ix_sales_messages_agent", "agent_id"),
    )


# ================================================================ phase 2


def _search_column():
    return mapped_column(TSVECTOR, Computed("to_tsvector('simple', search_text)", persisted=True))


class SalesOffering(Base):
    """
    Anything a business sells: a saree, a 2BHK flat, a website project, a
    course seat, a gym membership. `kind` is the business's own word for it.
    What makes one different from another (colour, location, duration) lives
    in `attributes`, under keys the business defined in its settings.
    """

    __tablename__ = "sales_offerings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    # None means "price on request": the assistant must not quote one.
    price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    price_unit: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    # None means stock is not tracked for this item.
    stock_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    attributes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    link: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    search = _search_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (UniqueConstraint("agent_id", "code", name="uq_sales_offerings_agent_code"),)


class SalesKnowledge(Base):
    """One thing the business wants answered its way: an FAQ, a policy, its hours."""

    __tablename__ = "sales_knowledge"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False, default="faq")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    search = _search_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )


class SalesOffer(Base):
    """
    A discount. `applies_to` says to what: {"all": true}, or lists of
    offering ids, categories or kinds. Prices under it are always worked out
    by services/sales/pricing.py, never by the AI.
    """

    __tablename__ = "sales_offers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    discount_type: Mapped[str] = mapped_column(String(20), nullable=False)  # percent | flat | fixed_price
    value: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    applies_to: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )


class SalesMedia(Base):
    """
    An uploaded image or PDF. The bytes live in storage (local folder in
    development, S3 in production); this row says where, and caches the id
    Meta gave the file the last time it was uploaded for sending.
    """

    __tablename__ = "sales_media"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    offering_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_offerings.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # image | document
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(400), nullable=False)
    meta_media_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    meta_phone_number_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meta_media_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)


class SalesSavedMessage(Base):
    """
    A message the owner wrote once and the assistant sends word for word,
    with no AI: a welcome, a price list, a "visit us" note.

    `buttons` is a list of {"id", "title", "action"}. The id is made once and
    never changes, even when the owner renames the button, so a customer who
    taps a button in yesterday's message still gets the right answer.
    """

    __tablename__ = "sales_saved_messages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    media_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_media.id", ondelete="SET NULL"), nullable=True
    )
    link_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    buttons: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (UniqueConstraint("agent_id", "name", name="uq_sales_saved_messages_agent_name"),)
