"""
Which customers a dashboard number is about: real ones, or Test chat ones.

The problem: the owner tries the assistant in Test chat ten times. Without a
filter, the Leads page says "10 leads, 2 won", and none of them were real
people. Real numbers and practice numbers must never be added together.

So every analytics query passes its rows through one of these filters.
"real" is the default everywhere; "test" shows the practice numbers on their
own, labelled as such. There is no "both".

A Test chat customer is one whose number starts with "sim-" or who is marked
simulated. The webhook refuses any message where those two disagree
(inbound.py), so the rule cannot drift between tables.
"""

from __future__ import annotations

from typing import Literal

from sqlalchemy import not_, or_, select

from app.models.sales import SalesContact, SalesConversation

DataScope = Literal["real", "test"]
SCOPE_NOTE = {
    "real": "Real customers only. Test chat is left out.",
    "test": "Test chat only. These are practice chats, not customers.",
}


def _contact_is_test():
    return or_(SalesContact.is_simulated.is_(True), SalesContact.wa_id.like("sim-%"))


def contacts(agent_id, scope: DataScope):
    """The contact ids of this business on one side of the line."""
    cond = _contact_is_test() if scope == "test" else not_(_contact_is_test())
    return select(SalesContact.id).where(SalesContact.agent_id == agent_id, cond)


def conversations(agent_id, scope: DataScope):
    """The chat ids of this business on one side of the line."""
    test_contacts = select(SalesContact.id).where(SalesContact.agent_id == agent_id, _contact_is_test())
    is_test = or_(SalesConversation.is_simulated.is_(True), SalesConversation.contact_id.in_(test_contacts))
    return select(SalesConversation.id).where(SalesConversation.agent_id == agent_id,
                                              is_test if scope == "test" else not_(is_test))


def is_test(conversation, contact) -> bool:
    """The same rule, for one chat already loaded."""
    return bool(conversation.is_simulated or contact.is_simulated or contact.wa_id.startswith("sim-"))


def is_test_contact(contact) -> bool:
    return bool(contact.is_simulated or contact.wa_id.startswith("sim-"))
