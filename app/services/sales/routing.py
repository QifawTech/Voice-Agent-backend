"""
Sales Assistant — which business owns an incoming WhatsApp change, and proof.

The problem
-----------
Two businesses use the platform, each with its own Meta app: Kanchi Silks and
a tuition centre. Until now the webhook accepted a delivery if it was signed
with ANY secret we knew. So the tuition centre's app secret could sign a fake
message addressed to Kanchi Silks' number, and we would have handled it as a
Kanchi Silks customer. With one business that is harmless. With many, it is a
hole between customers.

The rule
--------
A delivery is checked change by change. Each change names the business number
it is for (`value.metadata.phone_number_id`) inside a WhatsApp Business
Account (`entry.id`). A change is accepted only if:

  1. we know which agent owns that number, and
  2. it was signed by THAT agent's Meta app — or by the platform's own app, when
     the agent connected its number through the platform's app (no app secret
     of its own), and
  3. if the agent saved its WhatsApp Business Account id, the change comes from
     that account.

A change that fails is dropped and logged. The other changes in the same
delivery still go through, so one bad entry cannot hold up another business's
customers.

Numbers no agent owns keep today's behaviour exactly — handled as reminder
replies — but only when the platform's own app signed them. That keeps every
existing reminder flow and test working while closing the gap above.

Everything here is pure: no database, no network. The webhook loads the rows
and passes them in, so these rules can be tested on their own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Literal
from uuid import UUID


@dataclass(frozen=True)
class NumberOwner:
    """An agent that has saved this WhatsApp number in Channel config."""

    agent_id: UUID
    agent_type: str
    phone_number_id: str
    business_account_id: str | None
    # The agent's own Meta app secret, decrypted. None means the number was
    # connected through the platform's app.
    app_secret: str | None


@dataclass(frozen=True)
class Verdict:
    route: Literal["sales", "reminder", "reject"]
    owner: NumberOwner | None = None
    reason: str = ""


def matched_secrets(
    candidates: Iterable[str | None], check
) -> frozenset[str]:
    """
    The secrets that really signed this body.

    `check(secret) -> bool` is signature_ok with the body and header bound.
    Normally exactly one secret matches. Several agents of one Meta app share
    a secret, which is why this is a set of secrets, not a single agent.
    """
    return frozenset(s for s in {c for c in candidates if c} if check(s))


def _signed_by_owner(owner: NumberOwner, matched: frozenset[str], platform_secret: str) -> bool:
    if owner.app_secret:
        return owner.app_secret in matched
    return bool(platform_secret) and platform_secret in matched


def _account_matches(owner: NumberOwner, waba_id: str | None) -> bool:
    if not owner.business_account_id:
        return True
    return bool(waba_id) and owner.business_account_id == waba_id


def authorize_change(
    *,
    phone_number_id: str | None,
    waba_id: str | None,
    owners: list[NumberOwner],
    matched: frozenset[str],
    platform_secret: str,
) -> Verdict:
    """Decide where one change of a delivery goes. Never raises."""
    platform_signed = bool(platform_secret) and platform_secret in matched

    if not owners:
        # Not a number any agent saved: the platform's shared number, Meta's
        # test number, or a payload with no metadata. Today's reminder path,
        # but only on the platform app's signature.
        if platform_signed:
            return Verdict("reminder")
        return Verdict("reject", reason="number_not_ours")

    sales = [o for o in owners if o.agent_type == "sales"]
    if sales:
        if len(owners) > 1:
            # Saving is refused for exactly this (one number, one sales
            # agent), so this only happens if rows were edited by hand. Never
            # guess which business a customer meant.
            return Verdict("reject", reason="number_shared_with_sales_agent")
        owner = sales[0]
        if not _signed_by_owner(owner, matched, platform_secret):
            return Verdict("reject", owner, "signed_by_another_app")
        if not _account_matches(owner, waba_id):
            return Verdict("reject", owner, "wrong_business_account")
        return Verdict("sales", owner)

    for owner in owners:
        if _signed_by_owner(owner, matched, platform_secret) and _account_matches(owner, waba_id):
            return Verdict("reminder", owner)
    return Verdict("reject", owners[0], "signed_by_another_app")


def authorize_account_change(
    *,
    waba_id: str | None,
    secret_accounts: dict[str, set[str]],
    matched: frozenset[str],
    platform_secret: str,
) -> bool:
    """
    Template approvals and similar account-level changes carry no number.

    Accepted when the platform's app signed them, or when the app that signed
    them belongs to an agent that saved this WhatsApp Business Account id.
    `secret_accounts` maps each agent app secret to the account ids saved
    with it.
    """
    if platform_secret and platform_secret in matched:
        return True
    if not waba_id:
        return False
    return any(waba_id in secret_accounts.get(secret, set()) for secret in matched)


def phone_number_id_of(change: dict) -> str | None:
    value = change.get("value") or {}
    metadata = value.get("metadata") or {}
    pid = metadata.get("phone_number_id")
    return str(pid) if pid else None
