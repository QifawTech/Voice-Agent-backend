"""
Voice Agent Platform — Call Accounting (phase 3)

The problem: the dashboard said the call was sent, and nobody was told that
Amma never spoke. A phone that is answered by a voicemail greeting is answered
as far as the carrier is concerned — the call connects, the money is spent, and
the delivery row says "sent". A caregiver reading a green tick then believes
his mother confirmed her tablet when all that happened was an answering
machine.

So the call channel records what it knows when it dials (the phone was
answered), and this module corrects the record when the call ends with what
only the agent on the call can know: whether a human actually said anything,
and how long it lasted.

Two things get written:

    cost     what the call cost, so phase 8 can cap daily spend
    status   downgraded to failed when no human spoke

Downgrading leaves the occurrence alone on purpose. The engine has already set
its five-minute escalation wait, and that is the behaviour wanted: the ladder
climbs to WhatsApp and email exactly as it would for a phone that rang out. The
only thing being fixed is the honesty of the log.
"""

from datetime import datetime, timezone

from sqlalchemy import select

from app.config import get_settings
from app.logger import get_logger
from app.models.delivery import Delivery

logger = get_logger(__name__)


def call_cost(duration_seconds: float) -> float | None:
    """
    What a call of this length cost, in rupees.

    Returns None when no rate is configured, which keeps the column honest:
    an invented cost is worse than an empty one, because phase 8's spend caps
    would be built on it.

    Billed by the minute, rounded up. Carriers bill in pulses — per second,
    per thirty seconds, per minute — and rounding a 15-second call up to a
    whole minute over-estimates rather than under-estimates. An over-estimate
    trips a spend cap early, which is the safe direction for a system that
    dials telephones.
    """
    rate = get_settings().CALL_COST_PER_MINUTE
    if rate <= 0:
        return None
    minutes = max(1, -(-int(duration_seconds) // 60))  # ceiling division
    return round(minutes * rate, 4)


async def record_call_outcome(
    session_factory,
    *,
    occurrence_id,
    sip_call_id: str | None,
    duration_seconds: float,
    human_spoke: bool,
    answered: bool = True,
) -> bool:
    """
    Write what the finished call actually cost and whether anyone spoke.

    Updates the most recent call delivery for this occurrence. "Most recent"
    rather than an id passed in, because the engine writes the delivery row
    only after the dial returns — at the moment the call is placed there is no
    row to point at yet.

    Returns True when a row was updated. False means there was nothing to
    update, which happens in exactly one normal case: a call placed by hand
    from the dashboard rather than by the engine.
    """
    now = datetime.now(timezone.utc)
    cost = call_cost(duration_seconds)

    async with session_factory() as session:
        async with session.begin():
            result = await session.execute(
                select(Delivery)
                .where(
                    Delivery.occurrence_id == occurrence_id,
                    Delivery.channel == "call",
                )
                .order_by(Delivery.created_at.desc())
                .limit(1)
            )
            delivery = result.scalar_one_or_none()

            if delivery is None:
                logger.info(
                    "call_outcome_no_delivery_row",
                    occurrence_id=str(occurrence_id),
                    sip_call_id=sip_call_id,
                )
                return False

            if cost is not None:
                delivery.cost = cost

            # The carrier's call id, if the dial did not already record it.
            # It is the only thing that ties this row to a line on the bill.
            if sip_call_id and not delivery.provider_message_id:
                delivery.provider_message_id = sip_call_id

            if answered and not human_spoke:
                delivery.status = "failed"
                delivery.error = (
                    "The call was answered but nobody spoke — most likely "
                    "voicemail or a handset picked up and put down. Treated as "
                    "no answer, so the next channel was tried."
                )

    logger.info(
        "call_outcome_recorded",
        occurrence_id=str(occurrence_id),
        sip_call_id=sip_call_id,
        duration_seconds=round(duration_seconds, 1),
        human_spoke=human_spoke,
        cost=cost,
        recorded_at=now.isoformat(),
    )
    return True
