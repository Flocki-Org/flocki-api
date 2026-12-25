"""Resolve a recipient-bound activity link without granting access to its source."""

import re

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import or_, select

from src.app.access.models import AccountRole, Role, RoleGrant
from src.app.access.service import SUPERADMIN, effective_roles, scopes_for
from src.app.database import get_db
from src.app.domain_events.models import AccessRequest, Delivery, DomainEvent
from src.app.domain_events.router import active_account, active_user_query
from src.app.notifications.models import Notice
from src.app.sermons.access import get_sermon_actor
from src.app.users.models.database.models import User

router = APIRouter(prefix="/notifications/activity", tags=["Activity notifications"])
RECEIPT_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}")
PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
RECIPIENT_KINDS = ("person", "slack_dm", "email")
ASSIGN_PERMISSION = "roles.assign"
MAX_REVIEWERS = 20
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)


def unavailable():
    raise HTTPException(404, "Notification unavailable", headers=PRIVATE_HEADERS)


def received_event(db, actor, receipt, *, lock=False):
    if not RECEIPT_PATTERN.fullmatch(receipt) or not active_account(db, actor):
        unavailable()
    delivery = db.scalar(select(Delivery).where(
        Delivery.access_key == receipt, Delivery.status == "sent",
        or_(
            (Delivery.target_id == str(actor.id)) & Delivery.target_kind.in_(RECIPIENT_KINDS),
            (Delivery.target_id == str(actor.person_id)) & (Delivery.target_kind == "telegram_dm"),
            Delivery.target_kind == "telegram_chat",
        ),
    ))
    if delivery is None:
        unavailable()
    if delivery.target_kind == "telegram_chat":
        from src.app.telegram.delivery import person_in_group
        if actor.person_id is None:
            unavailable()
        approved_groups = [int(delivery.target_id)]
        # A shared destination may serve multiple Flocki groups. Only the
        # groups whose deliveries were confirmed/coalesced for this event
        # have access to this shared receipt, and membership is rechecked.
        if delivery.telegram_destination:
            approved_groups.extend(int(gid) for gid in db.scalars(select(Delivery.target_id).where(
                Delivery.event_id == delivery.event_id, Delivery.target_kind == "telegram_chat",
                Delivery.telegram_destination == delivery.telegram_destination,
                Delivery.status.in_(("sent", "skipped")))))
        if not any(person_in_group(db, gid, actor.person_id) for gid in set(approved_groups)):
            unavailable()
    event = db.get(DomainEvent, delivery.event_id, with_for_update=lock)
    if event is None:
        unavailable()
    return delivery, event


def requested_access(db, actor, event):
    # Avoid duplicate requests if the same person received the activity in both
    # their Flocki inbox and their Slack DM.
    return db.scalar(select(AccessRequest.id)
                     .where(AccessRequest.event_id == event.id, AccessRequest.requester_id == actor.id).limit(1)) is not None


def resolve(db, actor, event):
    from src.app.domain_events.dispatch import resolve_for_recipient

    return resolve_for_recipient(db, actor, event)


def resolve_admin_request(db, actor, request_id):
    if not active_account(db, actor) or "global" not in scopes_for(
            db, actor.person_id, ASSIGN_PERMISSION, user_id=actor.id):
        return None
    request = db.get(AccessRequest, request_id)
    event = db.get(DomainEvent, request.event_id) if request else None
    details = resolve(db, actor, event) if event else None
    if not details:
        return None
    user = db.get(User, request.requester_id)
    name = " ".join(str(part) for part in (user.first_name, user.last_name) if part).strip() if user else ""
    subject, path = details
    return " · ".join(value for value in (name or "A Flocki user", subject) if value), path


def candidate_reviewers(db, requester_id):
    # Filter in SQL; not every user needs a visibility/permissions lookup.
    assigned = effective_roles()
    grant_role_ids = select(RoleGrant.role_id).where(
        RoleGrant.permission == ASSIGN_PERMISSION, RoleGrant.scope == "global",
    )
    superadmin_ids = select(Role.id).where(Role.key == SUPERADMIN)
    person_admins = select(assigned.c.person_id).where(or_(
        assigned.c.role_id.in_(grant_role_ids), assigned.c.role_id.in_(superadmin_ids),
    ))
    standalone = (select(AccountRole.user_id).join(Role, Role.id == AccountRole.role_id)
                  .where(AccountRole.role_id.in_(grant_role_ids), Role.key != SUPERADMIN))
    stmt = active_user_query().where(User.id != requester_id, or_(
        User.person_id.in_(person_admins),
        User.person_id.is_(None) & User.id.in_(standalone),
    )).order_by(User.id)
    return db.scalars(stmt.execution_options(yield_per=50))


def available(result):
    return {"status": "available", "path": result[1]}


@router.get("/{receipt}")
def get_activity(receipt: str, response: Response, db=DB, actor=Actor):
    response.headers.update(PRIVATE_HEADERS)
    _, event = received_event(db, actor, receipt)
    result = resolve(db, actor, event)
    if result:
        return available(result)
    return {"status": "access_required", "requested": requested_access(db, actor, event)}


@router.post("/{receipt}/request")
def request_activity_access(receipt: str, response: Response, db=DB, actor=Actor):
    response.headers.update(PRIVATE_HEADERS)
    # PostgreSQL serialises requests for the same event, including when an
    # account clicks links from two different delivery channels.
    delivery, event = received_event(db, actor, receipt, lock=True)
    result = resolve(db, actor, event)
    if result:
        return available(result)
    if requested_access(db, actor, event):
        return {"status": "requested"}

    request = AccessRequest(delivery_id=delivery.id, event_id=event.id, requester_id=actor.id)
    db.add(request)
    db.flush()
    notified = 0
    for candidate_id in candidate_reviewers(db, actor.id):
        candidate = db.get(User, candidate_id)
        if not candidate or not resolve(db, candidate, event):
            continue
        db.add(Notice(user_id=candidate.id, target_type="domain_access_request", target_id=request.id,
                      section="access", kind="domain_access_requested"))
        notified += 1
        if notified >= MAX_REVIEWERS:
            break
    if not notified:
        db.rollback()
        raise HTTPException(409, "No administrator with access to this item is available to review your request",
                            headers=PRIVATE_HEADERS)
    db.commit()
    return {"status": "requested"}
