"""Separation of duties for approval authority (REQ-003).

An admin may change who can approve, but not in their own favour: delegating another approver's
steps to themselves, raising their own approval limit, joining an approval group, or naming
themselves on a routing rule needs a different admin. The routes and `workflow.set_delegation`
call these checks, so the rule holds wherever the change is made."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from app.models import RouteKind, RouteRule, User
from app.workflow import WorkflowError

_SELF_GRANT = "You can't {what} yourself; another admin must make this change (separation of duties)."


def _refuse(what: str) -> WorkflowError:
    return WorkflowError(_SELF_GRANT.format(what=what))


def check_delegation(actor: User, user: User, delegate: User | None) -> None:
    """An admin may not delegate someone else's approvals to themselves."""
    if delegate is not None and delegate.id == actor.id and user.id != actor.id:
        raise _refuse("delegate another approver's steps to")


def check_approval_limit(actor: User, target: User, new_limit: Decimal | None) -> None:
    """An admin may lower their own approval limit, never raise it (None means no limit)."""
    old = target.approval_limit
    raises = (new_limit is None and old is not None) or (new_limit is not None and old is not None and new_limit > old)
    if target.id == actor.id and raises:
        raise _refuse("raise the approval limit of")


def check_group_members(actor: User, current_members: Iterable[User], new_members: Iterable[User]) -> None:
    """An admin may not add themselves to an approval group."""
    already = {m.id for m in current_members}
    if any(m.id == actor.id and m.id not in already for m in new_members):
        raise _refuse("add to an approval group")


def check_routing_rules(actor: User, old_rules: Iterable[RouteRule], new_rules: Iterable[RouteRule]) -> None:
    """An admin may not put themselves on more routing rules than they are already on."""

    def own(rules: Iterable[RouteRule]) -> int:
        return sum(1 for r in rules if r.kind == RouteKind.USER and r.user is not None and r.user.id == actor.id)

    if own(new_rules) > own(old_rules):
        raise _refuse("put on a routing rule")
