#!/usr/bin/env python
"""
Seed one WhatsApp test reminder.

The problem: proving the WhatsApp rung works needs a person, a reminder and an
occurrence all lined up and due right now. Building those by hand is several
API calls, and one wrong field looks exactly like a broken integration — a
channel ladder that starts with "call" sends a phone call instead, and a quiet
hour that covers the moment defers the send to morning with no error anywhere.

This writes the three rows directly, arranged so the next scheduler tick sends
exactly one WhatsApp template and nothing else: no call, no email fallback, no
second occurrence tomorrow.

    python seed_whatsapp_test.py 9876543210

The number must already be on the test number's allow-list in the Meta App
Dashboard. Meta silently refuses everyone else.
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import select  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402

MARKER = "WhatsApp test"


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="Seed one WhatsApp test reminder due in a few minutes."
    )
    parser.add_argument(
        "phone",
        help="Recipient. Must be allow-listed on the Meta test number. "
        "10 digits or E.164. normalise_number adds 91 to a bare ten.",
    )
    parser.add_argument(
        "--title",
        default="BP tablet",
        help="What fills {{1}} in medicine_due. Default: BP tablet",
    )
    parser.add_argument(
        "--language",
        default="english",
        choices=["english", "tamil", "telugu", "kannada", "malayalam"],
        help="Chooses the Meta language code. Only 'english' (en) is approved "
        "so far, so anything else will come back as error 132001.",
    )
    parser.add_argument(
        "--in-minutes", type=int, default=1, help="How soon it comes due. Default: 1"
    )
    parser.add_argument("--tz", default="Asia/Kolkata")
    parser.add_argument(
        "--agent-id", default=None, help="Defaults to the first agent in the table."
    )
    args = parser.parse_args()

    tz = ZoneInfo(args.tz)
    due_at = datetime.now(dt_timezone.utc) + timedelta(minutes=args.in_minutes)
    local_due = due_at.astimezone(tz).replace(tzinfo=None)

    async with async_session_factory() as db:
        if args.agent_id:
            agent = await db.get(Agent, args.agent_id)
        else:
            agent = (await db.execute(select(Agent).limit(1))).scalars().first()
        if agent is None:
            print("No agent in the database. Create one first, or pass --agent-id.")
            return 1

        person = Person(
            agent_id=agent.id,
            name=f"{MARKER} ({args.phone})",
            whatsapp=args.phone,
            phone=args.phone,
            language=args.language,
            timezone=args.tz,
            # A one-minute quiet window at 03:00. The default is 22:00-07:00,
            # which would defer an evening test to the next morning and look
            # like the send had failed.
            quiet_hours_start=time(3, 0),
            quiet_hours_end=time(3, 1),
        )
        db.add(person)
        await db.flush()

        reminder = Reminder(
            agent_id=agent.id,
            person_id=person.id,
            title=args.title,
            # 'medicine' is what makes build_template pick medicine_due rather
            # than reminder_due. The other categories need a due date in the
            # wording.
            category="medicine",
            schedule_kind="repeating",
            rrule="FREQ=DAILY",
            time_of_day=local_due.time(),
            timezone=args.tz,
            # WhatsApp only. With the default ladder this would ring the phone
            # first and never reach WhatsApp at all.
            channel_ladder=["whatsapp"],
            max_attempts=1,
            grace_minutes=120,
            # Far ahead, so the occurrence generator considers this reminder
            # already covered and adds no daily stream behind the one below.
            generated_through=local_due.date() + timedelta(days=3650),
        )
        db.add(reminder)
        await db.flush()

        occurrence = Occurrence(
            reminder_id=reminder.id,
            due_at=due_at,
            local_due_at=local_due,
            status="scheduled",
            attempt_no=0,
            channel_ladder=["whatsapp"],
        )
        db.add(occurrence)
        await db.commit()

        print("Seeded three rows:")
        print(f"  agent       {agent.id}")
        print(f"  person      {person.id}")
        print(f"  reminder    {reminder.id}   '{args.title}' (medicine, whatsapp only)")
        print(f"  occurrence  {occurrence.id}")
        print(
            f"  due         {local_due:%Y-%m-%d %H:%M} {args.tz} "
            f"(in {args.in_minutes} min)"
        )
        print()
        print("Start the scheduler and watch for whatsapp_sent:")
        print("    python -m app.scheduler")
        print()
        print("To undo, delete the person — the reminder and occurrence cascade:")
        print(f"    DELETE FROM people WHERE id = '{person.id}';")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
