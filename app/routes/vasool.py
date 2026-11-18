"""
Voice Agent Platform — Vasool Routes (phase 5)

    POST   /api/v1/agents/{id}/customers              add one
    POST   /api/v1/agents/{id}/customers/import       paste from Excel
    GET    /api/v1/agents/{id}/customers
    PATCH  /api/v1/agents/{id}/customers/{cid}
    POST   /api/v1/agents/{id}/customers/{cid}/archive
    POST   /api/v1/agents/{id}/invoices               raise a one-off
    GET    /api/v1/agents/{id}/invoices
    POST   /api/v1/invoices/{iid}/paid                the manual tick
    POST   /api/v1/invoices/{iid}/status              write off / dispute
    GET    /api/v1/agents/{id}/chase-policy
    PUT    /api/v1/agents/{id}/chase-policy
    POST   /api/v1/agents/{id}/billing-run            raise this month's
    GET    /api/v1/agents/{id}/outstanding            the owner's screen

Everything here is scoped to a vasool agent and refuses to operate on any
other kind, because a Nudge agent has no customers and a restaurant agent has
no invoices — and an endpoint that silently accepts the wrong agent type is
how somebody's mother ends up on a debt-chasing ladder.
"""

from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.account import Account
from app.models.admin_user import AdminUser
from app.models.agent import Agent
from app.models.chase_policy import ChasePolicy
from app.models.customer import Customer
from app.models.invoice import Invoice
from app.models.occurrence import TERMINAL_STATUSES, Occurrence
from app.models.person import Person
from app.schemas.vasool import (
    AgeingBucket,
    ChasePolicyIn,
    ChasePolicyOut,
    CustomerCreate,
    CustomerImport,
    CustomerOut,
    CustomerUpdate,
    ImportResult,
    InvoiceCreate,
    InvoiceOut,
    InvoiceStatusChange,
    MarkPaid,
    OutstandingSummary,
)
from app.services import chase_generator
from app.services.timekeeping import utcnow

# Imported rather than copied. A tenancy guard that exists in two places is a
# tenancy guard that will be fixed in one of them.
from app.routes.reminders import _require_agent

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Vasool"])

_BUCKET_LABELS = {
    "not_yet_due": "Not yet due",
    "overdue_1_7": "Overdue 1 to 7 days",
    "overdue_8_30": "Overdue 8 to 30 days",
    "overdue_over_30": "Overdue over 30 days",
}


# ---------------------------------------------------------------- scoping


async def _require_vasool_agent(
    agent_id: UUID, current_user: AdminUser, db: AsyncSession
) -> Agent:
    """This agent, and only if it is a Vasool agent."""
    agent = await _require_agent(agent_id, current_user, db)
    if agent.type != "vasool":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"'{agent.name}' is a {agent.type} agent. Customers and "
                "invoices belong to a payment reminders agent."
            ),
        )
    return agent


async def _business(db: AsyncSession, agent: Agent) -> tuple[str, str | None]:
    """The business's name and UPI ID, as they appear to a customer."""
    account = (
        await db.execute(select(Account).where(Account.id == agent.account_id))
    ).scalar_one_or_none()
    if account is None:
        return agent.name, None
    return account.name or agent.name, account.upi_id


async def _require_customer(
    agent: Agent, customer_id: UUID, db: AsyncSession
) -> Customer:
    result = await db.execute(
        select(Customer)
        .options(joinedload(Customer.person))
        .where(Customer.id == customer_id, Customer.agent_id == agent.id)
    )
    customer = result.unique().scalar_one_or_none()
    if customer is None:
        raise HTTPException(status_code=404, detail="No such customer.")
    return customer


async def _require_invoice(
    invoice_id: UUID, current_user: AdminUser, db: AsyncSession
) -> tuple[Invoice, Agent]:
    """An invoice the caller may act on, with its agent."""
    result = await db.execute(
        select(Invoice)
        .options(joinedload(Invoice.customer).joinedload(Customer.person))
        .where(Invoice.id == invoice_id)
    )
    invoice = result.unique().scalar_one_or_none()
    if invoice is None:
        raise HTTPException(status_code=404, detail="No such invoice.")
    agent = await _require_vasool_agent(invoice.agent_id, current_user, db)
    return invoice, agent


# ---------------------------------------------------------------- shaping


def _last_ten(number: str | None) -> str | None:
    if not number:
        return None
    digits = "".join(ch for ch in number if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else None


async def _customer_out(
    db: AsyncSession, customer: Customer
) -> CustomerOut:
    person = customer.person
    totals = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(Invoice.amount - func.coalesce(Invoice.paid_amount, 0)),
                    0,
                ),
                func.count(Invoice.id),
            ).where(
                Invoice.customer_id == customer.id,
                Invoice.status.in_(("open", "partly_paid")),
            )
        )
    ).one()
    return CustomerOut(
        id=str(customer.id),
        name=person.name,
        phone=person.phone,
        whatsapp=person.whatsapp,
        email=person.email,
        language=person.language,
        timezone=person.timezone,
        billing_amount=customer.billing_amount,
        billing_day=customer.billing_day,
        billing_label=customer.billing_label,
        notes=customer.notes,
        archived_at=customer.archived_at,
        opted_out_at=person.opted_out_at,
        opt_out_reason=person.opt_out_reason,
        outstanding=Decimal(str(totals[0] or 0)),
        open_invoices=int(totals[1] or 0),
    )


async def _invoice_out(db: AsyncSession, invoice: Invoice) -> InvoiceOut:
    steps_left = 0
    if invoice.reminder_id is not None:
        steps_left = int(
            (
                await db.execute(
                    select(func.count(Occurrence.id)).where(
                        Occurrence.reminder_id == invoice.reminder_id,
                        Occurrence.status.not_in(TERMINAL_STATUSES),
                    )
                )
            ).scalar()
            or 0
        )
    return InvoiceOut(
        id=str(invoice.id),
        number=invoice.number,
        description=invoice.description,
        customer_id=str(invoice.customer_id),
        customer_name=invoice.customer.person.name
        if invoice.customer and invoice.customer.person
        else "",
        amount=Decimal(str(invoice.amount)),
        paid_amount=Decimal(str(invoice.paid_amount))
        if invoice.paid_amount is not None
        else None,
        outstanding=Decimal(str(invoice.outstanding)),
        issued_on=invoice.issued_on,
        due_on=invoice.due_on,
        status=invoice.status,
        days_overdue=invoice.days_overdue(date.today()),
        paid_at=invoice.paid_at,
        payment_ref=invoice.payment_ref,
        payment_link_url=invoice.payment_link_url,
        customer_says_paid_at=invoice.customer_says_paid_at,
        chase_steps_left=steps_left,
    )


# ---------------------------------------------------------------- customers


@router.post(
    "/agents/{agent_id}/customers",
    response_model=CustomerOut,
    status_code=status.HTTP_201_CREATED,
    summary="Add Customer",
)
async def add_customer(
    agent_id: UUID,
    payload: CustomerCreate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Add one customer.

    The person row is created alongside, because a customer is a person we can
    reach plus an arrangement about money — and everything that does the
    reaching already reads `people`.
    """
    agent = await _require_vasool_agent(agent_id, current_user, db)

    existing = await _find_duplicate(db, agent.id, payload.phone, payload.email)
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"{existing} is already a customer with that number. Two rows "
                "for one person means two invoices and two chases every month."
            ),
        )

    now = utcnow()
    person = Person(
        agent_id=agent.id,
        name=payload.name,
        phone=payload.phone,
        whatsapp=payload.whatsapp,
        email=payload.email,
        language=payload.language,
        timezone=payload.timezone,
        consent_confirmed_at=now,
        consent_confirmed_by=getattr(current_user, "email", None),
    )
    db.add(person)
    await db.flush()

    customer = Customer(
        agent_id=agent.id,
        person_id=person.id,
        billing_amount=payload.billing_amount,
        billing_day=payload.billing_day,
        billing_label=payload.billing_label,
        notes=payload.notes,
    )
    db.add(customer)
    await db.commit()
    await db.refresh(customer)
    customer.person = person

    logger.info("customer_added", customer_id=str(customer.id))
    return await _customer_out(db, customer)


async def _find_duplicate(
    db: AsyncSession, agent_id, phone: str | None, email: str | None
) -> str | None:
    """
    Whether this agent already has a customer at this number or address.

    Matched on the last ten digits, because the same number is written three
    ways — "+91 98410 00000", "098410 00000", "9841000000" — and an import
    that misses those adds Kumar a second time.
    """
    tail = _last_ten(phone)
    if tail is None and not email:
        return None

    result = await db.execute(
        select(Person)
        .join(Customer, Customer.person_id == Person.id)
        .where(Customer.agent_id == agent_id, Customer.archived_at.is_(None))
    )
    for person in result.scalars().all():
        if tail and (_last_ten(person.phone) == tail or _last_ten(person.whatsapp) == tail):
            return person.name
        if email and person.email and person.email.lower() == email.lower():
            return person.name
    return None


@router.post(
    "/agents/{agent_id}/customers/import",
    response_model=ImportResult,
    summary="Import Customers",
)
async def import_customers(
    agent_id: UUID,
    payload: CustomerImport,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Paste a spreadsheet.

    Rows are taken one at a time and a bad row never stops the good ones: an
    import of thirty customers that fails entirely because row nineteen has no
    phone number is an import nobody retries.
    """
    agent = await _require_vasool_agent(agent_id, current_user, db)
    now = utcnow()

    added = 0
    duplicates: list[str] = []
    rejected: list[dict] = []

    # Numbers seen inside this paste, so a spreadsheet with Kumar twice is
    # caught as well as one that clashes with the existing roster.
    seen: set[str] = set()

    for index, row in enumerate(payload.rows, start=1):
        if not (row.phone or row.email):
            rejected.append(
                {"row": index, "name": row.name, "why": "No phone and no email."}
            )
            continue
        if (row.billing_amount is None) != (row.billing_day is None):
            rejected.append(
                {
                    "row": index,
                    "name": row.name,
                    "why": "A standing amount needs a day of the month, and vice versa.",
                }
            )
            continue

        tail = _last_ten(row.phone)
        if tail and tail in seen:
            duplicates.append(f"{row.name} (row {index}, repeated in this paste)")
            continue

        clash = await _find_duplicate(db, agent.id, row.phone, row.email)
        if clash is not None:
            duplicates.append(f"{row.name} (row {index}, already here as {clash})")
            continue

        person = Person(
            agent_id=agent.id,
            name=row.name,
            phone=row.phone,
            email=row.email,
            language=row.language,
            timezone="Asia/Kolkata",
            consent_confirmed_at=now,
            consent_confirmed_by=getattr(current_user, "email", None),
        )
        db.add(person)
        await db.flush()
        db.add(
            Customer(
                agent_id=agent.id,
                person_id=person.id,
                billing_amount=row.billing_amount,
                billing_day=row.billing_day,
            )
        )
        if tail:
            seen.add(tail)
        added += 1

    await db.commit()
    logger.info(
        "customers_imported",
        agent_id=str(agent_id),
        added=added,
        duplicates=len(duplicates),
        rejected=len(rejected),
    )
    return ImportResult(added=added, duplicates=duplicates, rejected=rejected)


@router.get(
    "/agents/{agent_id}/customers",
    response_model=list[CustomerOut],
    summary="List Customers",
)
async def list_customers(
    agent_id: UUID,
    include_archived: bool = Query(default=False),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_vasool_agent(agent_id, current_user, db)
    query = (
        select(Customer)
        .options(joinedload(Customer.person))
        .where(Customer.agent_id == agent.id)
    )
    if not include_archived:
        query = query.where(Customer.archived_at.is_(None))

    customers = (await db.execute(query)).unique().scalars().all()
    return [await _customer_out(db, c) for c in customers]


@router.patch(
    "/agents/{agent_id}/customers/{customer_id}",
    response_model=CustomerOut,
    summary="Update Customer",
)
async def update_customer(
    agent_id: UUID,
    customer_id: UUID,
    payload: CustomerUpdate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_vasool_agent(agent_id, current_user, db)
    customer = await _require_customer(agent, customer_id, db)
    person = customer.person
    fields = payload.model_dump(exclude_unset=True)

    for field in ("name", "phone", "whatsapp", "email", "language", "timezone"):
        if field in fields:
            setattr(person, field, fields[field])
    for field in ("billing_amount", "billing_day", "billing_label", "notes"):
        if field in fields:
            setattr(customer, field, fields[field])

    if (customer.billing_amount is None) != (customer.billing_day is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "A standing arrangement needs both an amount and a day of the "
                "month. Clear both to bill this customer only by one-off "
                "invoices."
            ),
        )
    if not (person.phone or person.whatsapp or person.email):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{person.name} would be left with no way to be reached.",
        )

    customer.updated_at = utcnow()
    await db.commit()
    return await _customer_out(db, customer)


@router.post(
    "/agents/{agent_id}/customers/{customer_id}/archive",
    response_model=CustomerOut,
    summary="Archive Customer",
)
async def archive_customer(
    agent_id: UUID,
    customer_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Stop billing and chasing this customer, keeping their history.

    Never a hard delete. Last year's ₹54,000 is part of this business's books
    and has to survive the customer leaving.
    """
    agent = await _require_vasool_agent(agent_id, current_user, db)
    customer = await _require_customer(agent, customer_id, db)

    now = utcnow()
    if customer.archived_at is None:
        customer.archived_at = now
        customer.updated_at = now

        # Stop any chase in flight. An archived customer who keeps getting
        # messages is the complaint that gets the sending number reported.
        open_invoices = (
            (
                await db.execute(
                    select(Invoice).where(
                        Invoice.customer_id == customer.id,
                        Invoice.status.in_(("open", "partly_paid")),
                    )
                )
            )
            .scalars()
            .all()
        )
        for invoice in open_invoices:
            await chase_generator.cancel_chase(
                db,
                invoice=invoice,
                reason="The business archived this customer.",
                now=now,
            )
        await db.commit()
        logger.info("customer_archived", customer_id=str(customer.id))

    return await _customer_out(db, customer)


# ---------------------------------------------------------------- invoices


@router.post(
    "/agents/{agent_id}/invoices",
    response_model=InvoiceOut,
    status_code=status.HTTP_201_CREATED,
    summary="Raise Invoice",
)
async def raise_invoice(
    agent_id: UUID,
    payload: InvoiceCreate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Raise a one-off invoice and start chasing it.

    The chase is written now, not later. Deciding how to chase at the moment
    the money becomes owed is what stops it depending on anyone remembering.
    """
    agent = await _require_vasool_agent(agent_id, current_user, db)
    customer = await _require_customer(agent, UUID(payload.customer_id), db)

    if customer.archived_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{customer.person.name} is archived. Restore them first.",
        )

    now = utcnow()
    issued = payload.issued_on or now.date()
    business_name, upi_id = await _business(db, agent)

    invoice = Invoice(
        agent_id=agent.id,
        customer_id=customer.id,
        number=payload.number
        or await chase_generator.next_invoice_number(db, agent_id=agent.id, on=issued),
        description=payload.description or f"{issued:%B} bill",
        amount=payload.amount,
        issued_on=issued,
        due_on=payload.due_on,
        status="open",
        notes=payload.notes,
    )
    db.add(invoice)

    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Invoice number '{payload.number}' is already used here.",
        )

    policy = await chase_generator.default_policy(db, agent.id)
    steps = await chase_generator.start_chase(
        db,
        invoice=invoice,
        customer=customer,
        person=customer.person,
        policy=policy,
        business_name=business_name,
        upi_id=upi_id,
        now=now,
    )
    await db.commit()
    await db.refresh(invoice)
    invoice.customer = customer

    logger.info("invoice_raised", invoice_id=str(invoice.id), steps=steps)
    return await _invoice_out(db, invoice)


@router.get(
    "/agents/{agent_id}/invoices",
    response_model=list[InvoiceOut],
    summary="List Invoices",
)
async def list_invoices(
    agent_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_vasool_agent(agent_id, current_user, db)
    query = (
        select(Invoice)
        .options(joinedload(Invoice.customer).joinedload(Customer.person))
        .where(Invoice.agent_id == agent.id)
        .order_by(Invoice.due_on.desc())
    )
    if status_filter:
        query = query.where(Invoice.status == status_filter)

    invoices = (await db.execute(query)).unique().scalars().all()
    return [await _invoice_out(db, i) for i in invoices]


@router.post(
    "/invoices/{invoice_id}/paid",
    response_model=InvoiceOut,
    summary="Mark Paid",
)
async def mark_paid(
    invoice_id: UUID,
    payload: MarkPaid,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    The owner confirming money arrived, and the chase stopping in the same breath.

    Always available, whatever the payment link says. Customers pay in cash,
    by an old UPI habit, or by a bank transfer nobody told the platform about,
    and a product that cannot record those is a product that keeps chasing
    people who have paid.
    """
    invoice, _agent = await _require_invoice(invoice_id, current_user, db)

    if invoice.is_settled:
        return await _invoice_out(db, invoice)

    now = utcnow()
    if payload.amount is not None and Decimal(str(payload.amount)) < Decimal(
        str(invoice.outstanding)
    ):
        await chase_generator.record_partial_payment(
            db,
            invoice=invoice,
            amount=payload.amount,
            payment_ref=payload.payment_ref,
            now=now,
        )
    else:
        await chase_generator.settle(
            db,
            invoice=invoice,
            status="paid",
            paid_amount=payload.amount,
            payment_ref=payload.payment_ref,
            now=now,
        )

    await db.commit()
    logger.info("invoice_marked_paid", invoice_id=str(invoice.id))
    return await _invoice_out(db, invoice)


@router.post(
    "/invoices/{invoice_id}/status",
    response_model=InvoiceOut,
    summary="Write Off Or Dispute",
)
async def change_status(
    invoice_id: UUID,
    payload: InvoiceStatusChange,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Give up on an invoice, or mark it disputed.

    Both stop the chase. A disputed invoice that keeps ringing is how a
    disagreement about ₹4,500 becomes a lost customer.
    """
    invoice, _agent = await _require_invoice(invoice_id, current_user, db)
    now = utcnow()

    if payload.reason:
        invoice.notes = (
            f"{invoice.notes}\n{payload.reason}" if invoice.notes else payload.reason
        )
    await chase_generator.settle(
        db, invoice=invoice, status=payload.status, now=now
    )
    await db.commit()
    return await _invoice_out(db, invoice)


# ---------------------------------------------------------------- chase policy


@router.get(
    "/agents/{agent_id}/chase-policy",
    response_model=ChasePolicyOut,
    summary="Get Chase Policy",
)
async def get_chase_policy(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_vasool_agent(agent_id, current_user, db)
    policy = await chase_generator.default_policy(db, agent.id)
    await db.commit()
    return ChasePolicyOut(
        id=str(policy.id),
        name=policy.name,
        steps=policy.ordered_steps(),
        stop_after_days=policy.stop_after_days,
    )


@router.put(
    "/agents/{agent_id}/chase-policy",
    response_model=ChasePolicyOut,
    summary="Set Chase Policy",
)
async def set_chase_policy(
    agent_id: UUID,
    payload: ChasePolicyIn,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Change the ladder.

    Invoices already being chased keep the steps they were written with.
    Rewriting them would move messages a customer has already been promised,
    and an invoice whose chase changes under it is one nobody can explain.
    """
    agent = await _require_vasool_agent(agent_id, current_user, db)
    policy = await chase_generator.default_policy(db, agent.id)

    policy.name = payload.name
    policy.steps = [s.model_dump() for s in payload.steps]
    policy.stop_after_days = payload.stop_after_days
    policy.updated_at = utcnow()
    await db.commit()

    logger.info("chase_policy_updated", agent_id=str(agent_id))
    return ChasePolicyOut(
        id=str(policy.id),
        name=policy.name,
        steps=policy.ordered_steps(),
        stop_after_days=policy.stop_after_days,
    )


# ---------------------------------------------------------------- billing run


@router.post(
    "/agents/{agent_id}/billing-run",
    response_model=list[InvoiceOut],
    summary="Run Standing Billing",
)
async def billing_run(
    agent_id: UUID,
    on: date | None = Query(default=None),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Raise today's standing invoices now, rather than waiting for the nightly job.

    Safe to press twice: `last_billed_month` means nobody is billed a second
    time this month.
    """
    agent = await _require_vasool_agent(agent_id, current_user, db)
    business_name, upi_id = await _business(db, agent)

    raised = await chase_generator.raise_standing_invoices(
        db,
        agent_id=agent.id,
        business_name=business_name,
        upi_id=upi_id,
        today=on,
    )
    await db.commit()

    out = []
    for invoice in raised:
        await db.refresh(invoice)
        result = await db.execute(
            select(Invoice)
            .options(joinedload(Invoice.customer).joinedload(Customer.person))
            .where(Invoice.id == invoice.id)
        )
        out.append(await _invoice_out(db, result.unique().scalar_one()))
    return out


# ---------------------------------------------------------------- dashboard


@router.get(
    "/agents/{agent_id}/outstanding",
    response_model=OutstandingSummary,
    summary="Outstanding Summary",
)
async def outstanding(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    The owner's screen: the pile of money he had written off, with a number on it.

    Split by how late it is, because ₹8,000 owed for forty days is a different
    problem from ₹46,000 that is not due yet — the first needs a phone call
    and the second needs nothing at all.
    """
    agent = await _require_vasool_agent(agent_id, current_user, db)
    today = date.today()

    invoices = (
        (
            await db.execute(
                select(Invoice).where(
                    Invoice.agent_id == agent.id,
                    Invoice.status.in_(("open", "partly_paid")),
                )
            )
        )
        .scalars()
        .all()
    )

    buckets: dict[str, dict] = {
        key: {"amount": Decimal("0"), "customers": set(), "invoices": 0}
        for key in _BUCKET_LABELS
    }
    total = Decimal("0")
    everyone: set = set()

    for invoice in invoices:
        bucket = chase_generator.ageing_bucket(invoice.days_overdue(today))
        amount = Decimal(str(invoice.outstanding))
        buckets[bucket]["amount"] += amount
        buckets[bucket]["customers"].add(invoice.customer_id)
        buckets[bucket]["invoices"] += 1
        total += amount
        everyone.add(invoice.customer_id)

    month_start = date(today.year, today.month, 1)
    collected = (
        await db.execute(
            select(func.coalesce(func.sum(Invoice.paid_amount), 0)).where(
                Invoice.agent_id == agent.id,
                Invoice.status == "paid",
                Invoice.paid_at.is_not(None),
                func.date(Invoice.paid_at) >= month_start,
            )
        )
    ).scalar() or 0

    roster = (
        await db.execute(
            select(func.count(Customer.id)).where(
                Customer.agent_id == agent.id,
                Customer.archived_at.is_(None),
            )
        )
    ).scalar() or 0

    opted_out = (
        await db.execute(
            select(func.count(Customer.id))
            .join(Person, Person.id == Customer.person_id)
            .where(
                Customer.agent_id == agent.id,
                Customer.archived_at.is_(None),
                Person.opted_out_at.is_not(None),
            )
        )
    ).scalar() or 0

    says_paid = (
        await db.execute(
            select(func.count(Invoice.id)).where(
                Invoice.agent_id == agent.id,
                Invoice.customer_says_paid_at.is_not(None),
                Invoice.status.in_(("open", "partly_paid")),
            )
        )
    ).scalar() or 0

    return OutstandingSummary(
        total_outstanding=total,
        total_customers=len(everyone),
        roster_customers=int(roster),
        buckets=[
            AgeingBucket(
                key=key,
                label=_BUCKET_LABELS[key],
                amount=data["amount"],
                customers=len(data["customers"]),
                invoices=data["invoices"],
            )
            for key, data in buckets.items()
        ],
        collected_this_month=Decimal(str(collected)),
        opted_out_customers=int(opted_out),
        says_paid_unconfirmed=int(says_paid),
    )
