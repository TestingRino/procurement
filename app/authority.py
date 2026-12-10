"""Separation of duties for approval authority (REQ-003).

An admin may change who can approve, but not in their own favour: delegating another approver's
steps to themselves, raising their own approval limit, joining an approval group, or naming
themselves on a routing rule needs a different admin. The routes and `workflow.set_delegation`
call these checks, so the rule holds wherever the change is made."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ApprovalGroup, AuditEvent, RouteKind, RouteRule, User
from app.workflow import WorkflowError

_SELF_GRANT = "You can't {what} yourself; another admin must make this change (separation of duties)."


def _refuse(what: str) -> WorkflowError:
    return WorkflowError(_SELF_GRANT.format(what=what))


def _is_member(group: ApprovalGroup | None, actor: User) -> bool:
    return group is not None and any(m.id == actor.id for m in group.members)


def holds_proxy(db: Session, actor: User, account: User | None) -> bool:
    """Whether the actor has ever set or reset `account`'s local password, from the audit trail.

    Not tied to the current must_change_password flag: whoever set the password can sign in, change it
    and clear the flag. Events record the account by id; older events without it are matched on the
    email in their summary, which can only over-match (it fails closed for that admin)."""
    if account is None or account.id == actor.id:
        return False
    q = select(AuditEvent).where(AuditEvent.actor_id == actor.id, AuditEvent.action == "password_set")
    for event in db.scalars(q):
        target = event.details.get("target_user_id")
        if target == account.id or (target is None and account.email in event.summary):
            return True
    return False


def check_grantee(db: Session, actor: User, grantee: User | None) -> None:
    """Authority may not be granted to an account whose local password the actor has set (REQ-006)."""
    if holds_proxy(db, actor, grantee):
        raise WorkflowError(
            f"You set {grantee.display_name}'s temporary password, so another admin must grant that account "
            "approval authority (separation of duties)."
        )


def check_delegation(db: Session, actor: User, user: User, delegate: User | None) -> None:
    """An admin may not delegate someone else's approvals to themselves or to an account they hold."""
    if delegate is not None and delegate.id == actor.id and user.id != actor.id:
        raise _refuse("delegate another approver's steps to")
    check_grantee(db, actor, delegate)


def check_approval_limit(db: Session, actor: User, target: User, new_limit: Decimal | None) -> None:
    """An admin may lower their own approval limit, never raise it (None means no limit); nor raise
    the limit of an account they hold the password of."""
    old = target.approval_limit
    raises = (new_limit is None and old is not None) or (new_limit is not None and old is not None and new_limit > old)
    if raises and target.id == actor.id:
        raise _refuse("raise the approval limit of")
    if raises:
        check_grantee(db, actor, target)


def check_roles(db: Session, actor: User, target: User, new_roles: str) -> None:
    """Admin roles may not be given to an account whose password the actor set."""
    added = set(filter(None, new_roles.split(","))) - set(filter(None, target.roles.split(",")))
    if added:
        check_grantee(db, actor, target)


def check_group_members(db: Session, actor: User, current_members: Iterable[User], new_members: Iterable[User]) -> None:
    """An admin may not add themselves, or an account they hold the password of, to an approval group."""
    already = {m.id for m in current_members}
    for m in (m for m in new_members if m.id not in already):
        if m.id == actor.id:
            raise _refuse("add to an approval group")
        check_grantee(db, actor, m)


def check_group_reactivation(actor: User, group: ApprovalGroup, now_active: bool) -> None:
    """An admin may not bring a group they belong to back into use."""
    if now_active and not group.is_active and _is_member(group, actor):
        raise _refuse("reactivate an approval group you belong to for")


def check_group_assignment(actor: User, new_group: ApprovalGroup | None) -> None:
    """An admin may not save the threshold, PO review or category review step with a group they belong to.
    Checked on every save, not only on a change, so clearing and re-setting, or joining the group
    first, does not get round it."""
    if new_group is not None and _is_member(new_group, actor):
        raise _refuse("route an approval step to a group you belong to for")


def check_lead(db: Session, actor: User, old_id: int | None, new: User | None) -> None:
    """An admin may not make themselves, or an account they hold the password of, a project/program lead."""
    if new is None or new.id == old_id:
        return
    if new.id == actor.id:
        raise _refuse("name as a project or program lead")
    check_grantee(db, actor, new)


def check_routing_rules(
    db: Session, actor: User, old_rules: Iterable[RouteRule], new_rules: Iterable[RouteRule]
) -> None:
    """An admin may not gain approval steps through routing: a rule naming them, or a group rule whose
    group they belong to, beyond what they already had. Nor name an account they hold the password of."""

    def own(rules: Iterable[RouteRule]) -> int:
        named = (r.user is not None and r.user.id == actor.id for r in rules if r.kind == RouteKind.USER)
        return sum(named) + sum(1 for r in rules if r.kind == RouteKind.GROUP and _is_member(r.group, actor))

    old, new = list(old_rules), list(new_rules)
    if own(new) > own(old):
        raise _refuse("put on a routing rule")
    for r in new:
        if r.kind == RouteKind.USER:
            check_grantee(db, actor, r.user)
