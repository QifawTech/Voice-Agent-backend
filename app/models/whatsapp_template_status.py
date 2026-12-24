"""
Voice Agent Platform — What Meta has approved, per WhatsApp account

The problem: we only find out a template is not approved when the send fails.

Every failed send counts against the sending number's quality score, and on
the shared number one account's failures can get every account blocked. So
before sending we need to know, per WhatsApp Business account, which
templates Meta has approved, in which language, and with what wording.

One row per (account, template, language), copied from Meta by
services/whatsapp_approvals.py. A sync replaces all of an account's rows at
once. A marker row (name "__last_sync__") records that a sync happened even
when Meta returned no templates, so "synced, nothing approved" is never
mistaken for "never synced".
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

SYNC_MARKER = "__last_sync__"


class WhatsAppTemplateStatus(Base):
    __tablename__ = "whatsapp_template_statuses"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # The WhatsApp Business Account id. Templates are approved per account,
    # not per phone number, so two numbers on one account share these rows.
    business_account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    language: Mapped[str] = mapped_column(String(15), nullable=False)
    # APPROVED | PENDING | REJECTED | PAUSED | DISABLED | ... as Meta says it.
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    # UTILITY | MARKETING | AUTHENTICATION. Meta can change this on its own.
    category: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # The approved wording, so the preview shows what Meta will really send.
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    buttons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    meta_template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Meta's full component list (header, body, footer, buttons), as Meta
    # returned it, so the Sales Assistant can fill every variable. Older rows
    # (synced before this column) are empty until the next sync.
    components: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # "positional" ({{1}}) or "named" ({{first_name}}).
    parameter_format: Mapped[str | None] = mapped_column(String(12), nullable=True)
    rejected_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        UniqueConstraint(
            "business_account_id", "name", "language", name="uq_whatsapp_template_status"
        ),
    )


class WhatsAppTemplateSync(Base):
    """
    How the last attempts to read one account's templates went.

    The problem: a failed sync must not wipe good data, but it must not be
    silent either. The status rows above are only ever replaced by a
    successful sync; this row records every attempt, so the dashboard can say
    "last checked 09:26, the 15:26 check failed: token expired" instead of
    quietly showing six-hour-old answers as if they were fresh.
    """

    __tablename__ = "whatsapp_template_syncs"

    business_account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Empty after a success. Meta's words, already a sentence.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # manual | scheduled | webhook
    last_trigger: Mapped[str | None] = mapped_column(String(20), nullable=True)
    failures_in_a_row: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
