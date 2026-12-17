"""Configure event subscriptions without exposing the Slack workspace directory."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select

from src.app.access.models import Role
from src.app.access.service import scopes_for
from src.app.database import get_db
from src.app.departments.models.database.models import AppRole, Department, DepartmentGroup, RoleAssignment
from src.app.domain_events.models import EventType, Rule
from src.app.domain_events.registry import CATALOG
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.people.models.database.models import Person
from src.app.sermons.access import get_sermon_actor
from src.app.slack import read as read_slack
from src.app.users.models.database.models import User

router = APIRouter(prefix="/notification-rules", tags=["Notification rules"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)
PERMISSION = "notifications.manage"
ACTIVE_GROUP = (Group.status == "active", Group.archived_at.is_(None))
ACTIVE_MEMBER = (GroupMembership.status == "active", GroupMembership.date_left.is_(None))


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: Annotated[str, Field(min_length=1, max_length=64)]
    scope_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    target_kind: Literal["person", "channel"]
    target_id: Annotated[str, Field(min_length=1, max_length=32)]
    enabled: bool = True


@dataclass(frozen=True)
class Access:
    admin: bool = False
    group_ids: frozenset[int] = frozenset()

    @property
    def can_manage(self):
        return self.admin or bool(self.group_ids)

    def covers(self, group_id):
        return self.admin or group_id in self.group_ids


def active_account(db, account):
    if not account or not account.enabled:
        return False
    if account.person_id is None:
        return True
    return db.scalar(select(Person.id).where(Person.id == account.person_id, Person.archived_at.is_(None))) is not None


def access_for(db, actor):
    if not active_account(db, actor):
        return Access()
    scopes = scopes_for(db, actor.person_id, PERMISSION, user_id=actor.id)
    if "global" in scopes:
        return Access(admin=True)
    person_id = actor.person_id
    if person_id is None:
        return Access()

    memberships = (
        select(Group.id).join(GroupMembership, GroupMembership.group_id == Group.id)
        .outerjoin(GroupRole, GroupRole.id == GroupMembership.role_id)
        .where(GroupMembership.person_id == person_id, *ACTIVE_MEMBER, *ACTIVE_GROUP)
    )
    if "group" not in scopes:
        memberships = memberships.where(GroupRole.is_leader.is_(True), GroupRole.active.is_(True))

    ministry_ids = (
        select(Department.id).join(AppRole, AppRole.department_id == Department.id)
        .join(RoleAssignment, RoleAssignment.role_id == AppRole.id)
        .where(Department.active.is_(True), AppRole.kind == "ministry_leader", RoleAssignment.person_id == person_id,
               RoleAssignment.scope_key == "ministry", RoleAssignment.group_id.is_(None))
    )
    attached_groups = select(DepartmentGroup.group_id).where(DepartmentGroup.department_id.in_(ministry_ids))
    managed_ministries = select(Group.id).where(
        *ACTIVE_GROUP, or_(Group.department_id.in_(ministry_ids), Group.id.in_(attached_groups)),
    )
    managed_groups = (
        select(Group.id).join(RoleAssignment, RoleAssignment.group_id == Group.id)
        .join(AppRole, AppRole.id == RoleAssignment.role_id)
        .where(*ACTIVE_GROUP, AppRole.kind == "group_administrator", RoleAssignment.person_id == person_id)
    )
    return Access(group_ids=frozenset(db.scalars(memberships.union(managed_ministries, managed_groups))))


def active_groups(db, access):
    stmt = select(Group.id, Group.name).where(*ACTIVE_GROUP)
    if not access.admin:
        stmt = stmt.where(Group.id.in_(access.group_ids))
    return dict(db.execute(stmt.order_by(Group.name, Group.id)).all())


def person_targets(db, access):
    stmt = (select(User.id, User.first_name, User.last_name, Person.first_name, Person.last_name)
            .outerjoin(Person, Person.id == User.person_id)
            .where(User.enabled.is_(True), or_(User.person_id.is_(None), Person.id.is_not(None) & Person.archived_at.is_(None))))
    membership = (
        select(User.id, GroupMembership.group_id).join(GroupMembership, GroupMembership.person_id == User.person_id)
        .join(Group, Group.id == GroupMembership.group_id)
        .where(User.enabled.is_(True), *ACTIVE_MEMBER, *ACTIVE_GROUP)
    )
    if not access.admin:
        membership = membership.where(Group.id.in_(access.group_ids))
        stmt = stmt.where(User.id.in_(membership.with_only_columns(User.id)))
    scopes = defaultdict(set)
    for user_id, group_id in db.execute(membership):
        scopes[user_id].add(group_id)
    result = []
    for user_id, first, last, legal_first, legal_last in db.execute(stmt):
        label = " ".join(part for part in (legal_first or first, legal_last or last) if part)
        result.append({"id": str(user_id), "label": label or f"Account {user_id}", "scope_ids": sorted(scopes[user_id])})
    return sorted(result, key=lambda x: (x["label"].casefold(), x["id"]))


def configured_channel_routes(db):
    """Current explicit Slack destinations only. Deliberately avoid Slack directory calls."""
    config = read_slack(db)
    if not config.get("install"):
        return []
    return [
        route for route in config.get("routes", [])
        if not route.get("private") and route.get("channel") and route.get("owner")
    ]


def channel_targets(db, access, groups):
    routes = configured_channel_routes(db)
    role_names = dict(db.execute(select(Role.id, Role.name)).all()) if access.admin and routes else {}
    names, scopes = defaultdict(set), defaultdict(set)
    for route in routes:
        kind, _, key = route["owner"].partition(":")
        if not key.isascii() or not key.isdecimal():
            continue
        owner_id, channel_id = int(key), route["channel"]
        if kind == "group" and owner_id in groups:
            names[channel_id].add(groups[owner_id])
            scopes[channel_id].add(owner_id)
        elif kind == "role" and owner_id in role_names:
            names[channel_id].add(role_names[owner_id])
    return [
        {"id": channel, "label": ", ".join(sorted(labels)) + " · Slack", "scope_ids": sorted(scopes[channel])}
        for channel, labels in sorted(names.items(), key=lambda item: (sorted(item[1]), item[0]))
    ]


def group_active(db, group_id):
    return db.scalar(select(Group.id).where(Group.id == group_id, *ACTIVE_GROUP)) is not None


def target_allowed(db, target_kind, target_id, scope_id):
    if target_kind == "person":
        if not target_id.isascii() or not target_id.isdecimal() or len(target_id) > 10:
            return False
        user_id = int(target_id)
        if not 0 < user_id <= 2_147_483_647 or str(user_id) != target_id:
            return False
        user = db.get(User, user_id)
        if not active_account(db, user):
            return False
        if scope_id is None:
            return True
        return db.scalar(select(GroupMembership.id).where(
            GroupMembership.group_id == scope_id, GroupMembership.person_id == user.person_id, *ACTIVE_MEMBER,
        )) is not None
    if target_kind != "channel":
        return False
    for route in configured_channel_routes(db):
        if route["channel"] != target_id:
            continue
        if scope_id is not None:
            if route["owner"] == f"group:{scope_id}":
                return True
        else:
            kind, _, raw_id = route["owner"].partition(":")
            if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 9:
                continue
            owner_id = int(raw_id)
            if (kind == "group" and group_active(db, owner_id)) or (kind == "role" and db.get(Role, owner_id)):
                return True
    return False


def may_dispatch_rule(db, rule):
    """Revalidate saved authority and destination after queues/revocations/settings changes."""
    if not rule.enabled or rule.created_by is None or rule.event_type not in CATALOG:
        return False
    if not access_for(db, db.get(User, rule.created_by)).covers(rule.scope_id):
        return False
    if rule.scope_id is not None and not group_active(db, rule.scope_id):
        return False
    event_type = db.get(EventType, rule.event_type)
    return bool(event_type and valid_scope(event_type, rule.scope_id)
                and target_allowed(db, rule.target_kind, rule.target_id, rule.scope_id))


def valid_scope(event_type, scope_id):
    return (
        event_type.scope_kind == "optional"
        or (event_type.scope_kind == "global" and scope_id is None)
        or (event_type.scope_kind == "group" and scope_id is not None)
    )


def validate_rule(db, access, data):
    if not access.covers(data.scope_id):
        raise HTTPException(403, "Choose a group you manage")
    if data.scope_id is not None and not group_active(db, data.scope_id):
        raise HTTPException(422, "Choose an active group")
    event_type = db.get(EventType, data.event_type)
    if data.event_type not in CATALOG or not event_type or not valid_scope(event_type, data.scope_id):
        raise HTTPException(422, "Choose a registered event type and a compatible group scope")
    if not target_allowed(db, data.target_kind, data.target_id, data.scope_id):
        raise HTTPException(422, "Choose an available recipient or mapped Slack channel")


def describe(rule):
    return {"id": rule.id, "event_type": rule.event_type, "scope_id": rule.scope_id,
            "target_kind": rule.target_kind, "target_id": rule.target_id, "enabled": rule.enabled}


def existing_rule(db, access, rule_id):
    row = db.get(Rule, rule_id, with_for_update=True)
    if row is None or not access.covers(row.scope_id):
        raise HTTPException(404, "Rule unavailable")
    return row


@router.get("")
def list_rules(capability_only: bool = False, db=DB, actor=Actor):
    access = access_for(db, actor)
    if capability_only:
        return dict(can_manage=access.can_manage, admin=access.admin)
    if not access.can_manage:
        return dict(types=[], groups=[], people=[], channels=[], rules=[], can_manage=False, admin=False)
    groups = active_groups(db, access)
    event_types = select(EventType).where(EventType.key.in_(CATALOG)).order_by(EventType.label, EventType.key)
    rules = select(Rule).order_by(Rule.id)
    if not access.admin:
        event_types = event_types.where(EventType.scope_kind.in_(("group", "optional")))
        rules = rules.where(Rule.scope_id.in_(access.group_ids))
    return dict(
        can_manage=True, admin=access.admin,
        types=[dict(key=t.key, label=t.label, scope_kind=t.scope_kind) for t in db.scalars(event_types)],
        rules=[describe(rule) for rule in db.scalars(rules)],
        groups=[dict(id=i, label=name) for i, name in groups.items()],
        people=person_targets(db, access),
        channels=channel_targets(db, access, groups),
    )


@router.post("", status_code=201)
def create_rule(data: RuleInput, db=DB, actor=Actor):
    access = access_for(db, actor)
    validate_rule(db, access, data)
    row = Rule(**data.model_dump(), created_by=actor.id)
    db.add(row)
    db.flush()
    result = describe(row)
    db.commit()
    return result


@router.put("/{rule_id}")
def update_rule(rule_id: int, data: RuleInput, db=DB, actor=Actor):
    access = access_for(db, actor)
    row = existing_rule(db, access, rule_id)
    validate_rule(db, access, data)
    for key, value in data.model_dump().items():
        setattr(row, key, value)
    # Record the current authorising account, so edits by an administrator can
    # explicitly take ownership of a rule whose original author lost access.
    row.created_by = actor.id
    result = describe(row)
    db.commit()
    return result


@router.delete("/{rule_id}", status_code=204)
def delete_rule(rule_id: int, db=DB, actor=Actor):
    row = existing_rule(db, access_for(db, actor), rule_id)
    db.delete(row)
    db.commit()
    return Response(status_code=204)
