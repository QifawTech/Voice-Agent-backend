"""
Give every chat from before phase 4 its lead.

The problem: chats from phases 1-3 kept what the customer said in
sales_conversations.captured_details, and questions for the owner in
open_questions. Phase 4 keeps them in leads and escalations. Without this,
an older chat would get its lead only when that customer next writes.

Run once after `alembic upgrade head`:

    python -m scripts.sales_leads_backfill            # every business
    python -m scripts.sales_leads_backfill --dry-run  # only count what it would do

It never deletes or changes the old columns, never sends anything, and can be
run again: a chat that already has a lead is skipped. The details are applied
through the business's own lead fields and qualification rules.
"""

import argparse
import asyncio
from datetime import datetime, timezone

from sqlalchemy import func, select


async def main(dry_run: bool) -> None:
    from app.database import async_session_factory
    from app.models.sales import SalesConversation
    from app.services.sales import leads

    if dry_run:
        async with async_session_factory() as db:
            n = (await db.execute(select(func.count()).select_from(SalesConversation)
                                  .where(SalesConversation.lead_id.is_(None)))).scalar_one()
        print(f"{n} chats have no lead yet. Nothing was changed (dry run).")
        return
    totals = await leads.backfill(async_session_factory, now=datetime.now(timezone.utc))
    print("Done:", ", ".join(f"{k} {v}" for k, v in totals.items()))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dry-run", action="store_true")
    asyncio.run(main(p.parse_args().dry_run))
