"""
Voice Agent Platform — Email Channel

The first real channel, and the one the whole engine is proven with: a
reminder set for 21:00 arriving by email at 21:00, twice in a row, across a
restart.

Email is also the honest last rung. The plan is explicit that without SMS, a
person who misses the call and does not read WhatsApp has effectively not been
reminded — so an email that was sent must never be the reason a dashboard says
everything is fine. That judgement belongs to the engine; this module's only
job is to report truthfully what happened.

Async SMTP, not stdlib smtplib: a blocking send stalls the event loop, which
means it stalls the tick that is trying to send the next 99 reminders.
"""

import ssl
import uuid

import aiosmtplib
from email.message import EmailMessage

from app.logger import get_logger
from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.services.channels.base import SendResult
from app.services.channel_settings import EmailSettings, agent_of, resolve
from app.services.message_builder import Message

logger = get_logger(__name__)


class EmailChannel:
    """
    Sends reminders over SMTP.

    Which mailbox it sends from is decided per reminder: the agent's own, when
    the owner saved one in Agent config, otherwise the platform's from `.env`.
    """

    name = "email"
    provider = "smtp"

    def is_configured(self) -> bool:
        """Whether the platform mailbox exists. Kept for callers with no reminder."""
        return resolve("email").ready

    def readiness_for(self, reminder: Reminder | None) -> tuple[bool, str | None]:
        """Whether this reminder's agent can send email, and if not, why."""
        resolved = resolve("email", agent_of(reminder))
        return resolved.ready, resolved.reason

    async def send(
        self,
        *,
        person: Person,
        reminder: Reminder,
        occurrence: Occurrence,
        message: Message,
    ) -> SendResult:
        resolved = resolve("email", agent_of(reminder))
        if not resolved.ready:
            return SendResult.skipped(self.provider, resolved.reason or "Email is not set up.")
        smtp: EmailSettings = resolved.settings

        to_address = person.email
        if not to_address:
            return SendResult.skipped(
                self.provider, f"{person.name} has no email address"
            )

        # A Message-ID we generate ourselves, so the delivery row can be tied
        # to the message in a mail server's logs during a dispute. Most servers
        # keep the one they are given.
        domain = smtp.from_address.split("@")[-1] or "localhost"
        message_id = f"<{uuid.uuid4()}@{domain}>"

        try:
            await _deliver(smtp, to_address, message, message_id=message_id)
        except Exception as exc:
            # Every failure becomes a result, never an exception: one bad
            # mailbox must not stop the other reminders due this minute.
            # The exception type is included because "Connection refused" and
            # "535 auth failed" need completely different fixes.
            reason = f"{type(exc).__name__}: {exc}"
            logger.error(
                "email_send_failed",
                occurrence_id=str(occurrence.id),
                recipient=to_address,
                mailbox=smtp.source,
                error=reason,
            )
            return SendResult.failed(self.provider, reason, recipient=to_address)

        logger.info(
            "email_sent",
            occurrence_id=str(occurrence.id),
            reminder=reminder.title,
            recipient=to_address,
            mailbox=smtp.source,
        )
        return SendResult(
            status="sent",
            provider=self.provider,
            recipient=to_address,
            provider_message_id=message_id,
            # SMTP through SES or Gmail is cheap enough per message that a
            # per-send figure would be invented. Phase 8 prices channels
            # properly for the spend caps; until then the column stays honest
            # by staying empty.
            cost=None,
        )

    async def send_plain(
        self,
        *,
        to_address: str,
        message: Message,
        reminder: Reminder | None = None,
        smtp: EmailSettings | None = None,
    ) -> SendResult:
        """
        Send to an arbitrary address, outside the reminder ladder.

        Used for the "nobody answered" notice to whoever set the reminder up,
        and for the test button in Agent config. That recipient is an account
        holder, not a `people` row, so it cannot go through the normal path.

        Pass `reminder` to send from that reminder's agent's mailbox, or `smtp`
        to send with details that have not been saved yet.
        """
        if smtp is None:
            resolved = resolve("email", agent_of(reminder))
            if not resolved.ready:
                return SendResult.skipped(self.provider, resolved.reason or "Email is not set up.")
            smtp = resolved.settings

        try:
            await _deliver(smtp, to_address, message)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            logger.error("notice_send_failed", recipient=to_address, error=reason)
            return SendResult.failed(self.provider, reason, recipient=to_address)

        return SendResult(
            status="sent", provider=self.provider, recipient=to_address
        )


async def _deliver(
    smtp: EmailSettings,
    to_address: str,
    message: Message,
    *,
    message_id: str | None = None,
) -> None:
    """Build one email and hand it to the mail server. Raises on failure."""
    mail = EmailMessage()
    mail["From"] = f"{smtp.from_name} <{smtp.from_address}>"
    mail["To"] = to_address
    mail["Subject"] = message.subject
    if message_id:
        mail["Message-ID"] = message_id
    # Marks this as an automated service message. Well-behaved mail clients
    # use it to suppress out-of-office replies, which would otherwise bounce
    # back at a mailbox nobody reads.
    mail["Auto-Submitted"] = "auto-generated"
    mail.set_content(message.body)

    # Port 465 speaks TLS from the first byte; 587 starts plain and upgrades
    # (STARTTLS). Owners type either, so both have to work.
    implicit_tls = smtp.use_tls and smtp.port == 465
    await aiosmtplib.send(
        mail,
        hostname=smtp.host,
        port=smtp.port,
        username=smtp.username,
        password=smtp.password,
        use_tls=implicit_tls,
        start_tls=smtp.use_tls and not implicit_tls,
        tls_context=ssl.create_default_context() if smtp.use_tls else None,
        timeout=smtp.timeout,
    )
