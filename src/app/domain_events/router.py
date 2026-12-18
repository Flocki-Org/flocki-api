"""Configure event subscriptions without exposing the Slack workspace directory."""

import asyncio
import os
import re
import secrets
from collections import defaultdict
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import Header, APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import false, or_, select

from src.app.access.models import AccountRole, Role
from src.app.access.service import SUPERADMIN, effective_roles, scopes_for
from src.app.database import get_db
from src.app.departments.models.database.models import AppRole, Department, DepartmentGroup, RoleAssignment
from sqlalchemy.exc import IntegrityError

from src.app.domain_events import email_templates, email_transport
from src.app.domain_events.models import EmailVersion, EmailSuppression, EmailTemplate, EventType, Rule
from src.app.domain_events.registry import CATALOG
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.people.models.database.models import Person
from src.app.sermons.access import get_sermon_actor
from src.app.slack import State as SlackState, read as read_slack
from src.app.users.models.database.models import User

router = APIRouter(prefix="/notification-rules", tags=["Notification rules"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)
PERMISSION = "notifications.manage"
ACTIVE_GROUP = (Group.status == "active", Group.archived_at.is_(None))
ACTIVE_MEMBER = (GroupMembership.status == "active", GroupMembership.date_left.is_(None))
PERSON_RECIPIENTS = {"person", "slack_dm", "email"}
GROUP_RECIPIENTS = {"group", "slack_dm_group", "email_group"}
ROLE_RECIPIENTS = {"role", "slack_dm_role", "email_role"}


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: Annotated[str, Field(min_length=1, max_length=64)]
    scope_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    scope_role_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    target_kind: Literal["person", "group", "role", "channel", "slack_dm", "slack_dm_group", "slack_dm_role",
                         "email", "email_group", "email_role"]
    template_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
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


_SLACK_MEMBER_ID = re.compile(r"[UW][A-Z0-9]{1,32}")


def verified_member(link, user_id, installation):
    if (link.get("install") != installation or link.get("verified") is not True
            or type(link.get("uid")) is not int or link["uid"] != user_id):
        return None
    member = link.get("member")
    return member if isinstance(member, str) and _SLACK_MEMBER_ID.fullmatch(member) else None


def dm_member(db, user_id, config=None):
    config = config if config is not None else read_slack(db)
    if not config.get("install"):
        return None
    link = read_slack(db, "link:"+str(user_id))
    member = verified_member(link, user_id, config["install"])
    return member if member and not read_slack(db, "mute:"+str(user_id)).get("value") else None


def dm_targets(db, people):
    config = read_slack(db)
    if not config.get("install"):
        return []
    recipients = []
    for start in range(0, len(people), 100):
        candidates = [(option, identifier(str(option["id"]))) for option in people[start:start+100]]
        keys = [f"{kind}:{uid}" for _, uid in candidates if uid is not None for kind in ("link", "mute")]
        states = dict(db.execute(select(SlackState.key, SlackState.data).where(SlackState.key.in_(keys))).all())
        for option, uid in candidates:
            if (uid is not None
                    and verified_member(states.get(f"link:{uid}", {}), uid, config["install"])
                    and not states.get(f"mute:{uid}", {}).get("value")):
                recipients.append(option)
    return recipients


def configured_channel_routes(db, config=None):
    """Current explicit Slack channel mappings, independent of notification triggers."""
    from src.app.slack import channel_mappings

    config = config if config is not None else read_slack(db)
    return channel_mappings(config) if config.get("install") else []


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


def identifier(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        return None
    pk = int(value)
    return pk if 0 < pk <= 2_147_483_647 and str(pk) == value else None


def group_members(group_id):
    return select(GroupMembership.person_id).join(Group, Group.id == GroupMembership.group_id).where(
        Group.id == group_id, *ACTIVE_GROUP, *ACTIVE_MEMBER,
    )


def active_user_query():
    return select(User.id).where(User.enabled.is_(True), or_(
        User.person_id.is_(None),
        User.person_id.in_(select(Person.id).where(Person.archived_at.is_(None))),
    ))


def recipient_query_for_rule(rule):
    """Resolve only current eligible Flocki accounts, without Slack identities."""
    stmt = active_user_query()
    target_id = identifier(rule.target_id)
    if target_id is None:
        return stmt.where(false())
    if rule.scope_id is not None:
        stmt = stmt.where(User.person_id.in_(group_members(rule.scope_id)))
    if rule.target_kind in PERSON_RECIPIENTS:
        return stmt.where(User.id == target_id)
    if rule.target_kind in GROUP_RECIPIENTS:
        if rule.scope_id is not None and rule.scope_id != target_id:
            return stmt.where(false())
        return stmt.where(User.person_id.in_(group_members(target_id)))
    if rule.target_kind in ROLE_RECIPIENTS:
        inherited_and_direct = effective_roles()
        direct_accounts = select(AccountRole.user_id).join(Role, Role.id == AccountRole.role_id).where(
            AccountRole.role_id == target_id, Role.key != SUPERADMIN,
        )
        return stmt.where(or_(
            User.person_id.in_(select(inherited_and_direct.c.person_id)
                               .where(inherited_and_direct.c.role_id == target_id)),
            User.person_id.is_(None) & User.id.in_(direct_accounts),
        ))
    return stmt.where(false())


def recipient_user_ids(db, rule, *, after=0, limit=50):
    stmt = recipient_query_for_rule(rule).where(User.id > after).order_by(User.id).limit(max(0, min(limit, 100)))
    return list(db.scalars(stmt))


def rule_contains_user(db, rule, uid):
    return db.scalar(recipient_query_for_rule(rule).where(User.id == uid).limit(1)) is not None


def role_targets(db, access):
    role_assignments = effective_roles()
    scopes_stmt = (
        select(role_assignments.c.role_id, GroupMembership.group_id).distinct()
        .select_from(role_assignments)
        .join(User, User.person_id == role_assignments.c.person_id)
        .join(Person, Person.id == User.person_id)
        .join(GroupMembership, GroupMembership.person_id == Person.id)
        .join(Group, Group.id == GroupMembership.group_id)
        .where(User.enabled.is_(True), Person.archived_at.is_(None), *ACTIVE_MEMBER, *ACTIVE_GROUP)
    )
    if not access.admin:
        scopes_stmt = scopes_stmt.where(Group.id.in_(access.group_ids))
    scopes = defaultdict(list)
    for role_id, group_id in db.execute(scopes_stmt):
        scopes[role_id].append(group_id)
    roles_stmt = select(Role.id, Role.name).order_by(Role.name, Role.id)
    if not access.admin:
        roles_stmt = roles_stmt.where(Role.id.in_(scopes))
    return [dict(id=str(i), label=name, scope_ids=sorted(scopes[i])) for i, name in db.execute(roles_stmt)]


def target_allowed(db, target_kind, target_id, scope_id):
    if target_kind in PERSON_RECIPIENTS | GROUP_RECIPIENTS | ROLE_RECIPIENTS:
        pk = identifier(target_id)
        if pk is None:
            return False
        if target_kind in GROUP_RECIPIENTS:
            return (scope_id is None or scope_id == pk) and group_active(db, pk)
        if target_kind in ROLE_RECIPIENTS:
            return db.scalar(select(Role.id).where(Role.id == pk)) is not None
        user = db.get(User, pk)
        if not active_account(db, user) or (target_kind == "slack_dm" and not dm_member(db, pk)):
            return False
        if scope_id is None:
            return True
        return db.scalar(group_members(scope_id).where(GroupMembership.person_id == user.person_id)) is not None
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
    access = access_for(db, db.get(User, rule.created_by))
    if not access.covers(rule.scope_id) or (rule.scope_role_id is not None and not access.admin):
        return False
    if rule.scope_id is not None and not group_active(db, rule.scope_id):
        return False
    if rule.scope_role_id is not None and not db.get(Role, rule.scope_role_id):
        return False
    definition = CATALOG[rule.event_type]
    return (definition.accepts_filter(rule.scope_id, rule.scope_role_id)
            and target_allowed(db, rule.target_kind, rule.target_id, rule.scope_id))


def validate_rule(db, access, data):
    if not access.covers(data.scope_id) or (data.scope_role_id is not None and not access.admin):
        raise HTTPException(403, "Choose a group you manage")
    if data.scope_id is not None and not group_active(db, data.scope_id):
        raise HTTPException(422, "Choose an active group")
    definition = CATALOG.get(data.event_type)
    if not (definition and db.get(EventType, data.event_type)
            and definition.accepts_filter(data.scope_id, data.scope_role_id)):
        raise HTTPException(422, "Choose a filter supported for this activity")
    if data.scope_role_id is not None and not db.get(Role, data.scope_role_id):
        raise HTTPException(422, "Choose an existing role")
    if not target_allowed(db, data.target_kind, data.target_id, data.scope_id):
        raise HTTPException(422, "Choose an available recipient or mapped Slack channel")
    if not access.admin and data.target_kind in ROLE_RECIPIENTS:
        if not recipient_user_ids(db, data, limit=1):
            raise HTTPException(422, "Choose a role with an active recipient in this group")
    if data.target_kind.startswith("email"):
        template = db.get(EmailTemplate, data.template_id, with_for_update=True) if data.template_id else None
        if not template:
            raise HTTPException(422, "Choose an email template")
        missing = email_templates.incompatible(template, data.event_type)
        if missing:
            raise HTTPException(422, "Unavailable variables: " + ", ".join(missing))
        if data.target_kind == "email":
            user_id = identifier(data.target_id)
            recipient = db.get(User, user_id) if user_id else None
            if not recipient or not email_transport.address(recipient.email):
                raise HTTPException(422, "Choose a recipient with a valid email address")
    elif data.template_id is not None:
        raise HTTPException(422, "Templates are only supported for email rules")


def describe(rule):
    definition = CATALOG.get(rule.event_type)
    needs_review = bool(definition and not definition.accepts_filter(rule.scope_id, rule.scope_role_id))
    return {"id": rule.id, **({"template_id": rule.template_id} if rule.template_id else {}), "event_type": rule.event_type, "scope_id": rule.scope_id,
            "scope_role_id": rule.scope_role_id, "target_kind": rule.target_kind, "target_id": rule.target_id,
            "enabled": rule.enabled and not needs_review, "needs_review": needs_review}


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
        return dict(types=[], groups=[], roles=[], people=[], channels=[], direct_messages=[], rules=[], can_manage=False, admin=False)
    groups = active_groups(db, access)
    event_types = select(EventType).where(EventType.key.in_(CATALOG)).order_by(EventType.label, EventType.key)
    rules = select(Rule).order_by(Rule.id)
    if not access.admin:
        event_types = event_types.where(EventType.key.in_(
            key for key, definition in CATALOG.items() if "group" in definition.filter_kinds))
        rules = rules.where(Rule.scope_id.in_(access.group_ids))
    from src.app.domain_events.dispatch import email_origin

    people = person_targets(db, access)
    templates = db.scalars(select(EmailTemplate).order_by(EmailTemplate.name))
    return dict(
        email_configured=bool(email_transport.provider() and email_origin()),
        email_templates=[describe_template(t) for t in templates],
        can_manage=True, admin=access.admin,
        types=[dict(key=t.key, label=t.label, scope_kind=CATALOG[t.key].scope_kind,
                    variables=email_templates.available(t.key), filter_kinds=list(CATALOG[t.key].filter_kinds)) for t in db.scalars(event_types)],
        rules=[describe(rule) for rule in db.scalars(rules)],
        groups=[dict(id=i, label=name) for i, name in groups.items()],
        people=people,
        roles=role_targets(db, access),
        direct_messages=dm_targets(db, people),
        channels=channel_targets(db, access, groups),
    )


def describe_template(row):
    return dict(id=row.id, variables=email_templates.references(row),
                **email_templates.TemplateInput.model_validate(row).model_dump())


def template_admin(db, actor):
    if not access_for(db, actor).admin:
        raise HTTPException(403, "Only church-wide notification managers can edit shared templates")


def save_template(db, row, actor):
    try:
        db.flush()
        db.add(EmailVersion(template_id=row.id, author=actor.id,
                            snapshot=email_templates.TemplateInput.model_validate(row).model_dump()))
        result = describe_template(row)
        db.commit()
        return result
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Choose a different template name") from None


@router.post("/templates", status_code=201)
def create_template(data: email_templates.TemplateInput, db=DB, actor=Actor):
    template_admin(db, actor)
    row = EmailTemplate(**data.model_dump())
    db.add(row)
    return save_template(db, row, actor)


def locked_template(db, template_id):
    row = db.get(EmailTemplate, template_id, with_for_update=True)
    if row is None:
        raise HTTPException(404, "Template unavailable")
    return row


@router.put("/templates/{template_id}")
def update_template(template_id: int, data: email_templates.TemplateInput, db=DB, actor=Actor):
    template_admin(db, actor)
    row = locked_template(db, template_id)
    keys = db.scalars(select(Rule.event_type).where(Rule.template_id == template_id).distinct())
    for key in keys:
        if key not in CATALOG or email_templates.incompatible(data, key):
            raise HTTPException(409, f"This would break rules for {key}. Save a new template instead.")
    for key, value in data.model_dump().items():
        setattr(row, key, value)
    return save_template(db, row, actor)


@router.delete("/templates/{template_id}", status_code=204)
def delete_template(template_id: int, db=DB, actor=Actor):
    template_admin(db, actor)
    row = locked_template(db, template_id)
    if db.scalar(select(Rule.id).where(Rule.template_id == template_id).limit(1)):
        raise HTTPException(409, "Change the rules that use this template first")
    from sqlalchemy import delete
    db.execute(delete(EmailVersion).where(EmailVersion.template_id == row.id))
    db.delete(row)
    db.commit()
    return Response(status_code=204)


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


@router.get("/templates/{template_id}/versions")
def versions(template_id: int, db=DB, actor=Actor):
    template_admin(db, actor)
    return [dict(id=v.id, created_at=v.created_at, snapshot=v.snapshot)
            for v in db.scalars(select(EmailVersion).where(
                EmailVersion.template_id == template_id).order_by(EmailVersion.id.desc()))]


@router.post("/templates/test")
def test_email(data: email_templates.TemplateInput, db=DB, actor=Actor):
    from src.app.domain_events.email_limits import reserve, with_unsubscribe
    template_admin(db, actor)
    provider = email_transport.provider()
    recipient = email_transport.address(actor.email)
    if not provider or not recipient:
        raise HTTPException(409, "Configure email and a valid account address first")
    if not reserve(db, recipient, actor.id):
        raise HTTPException(429, "Daily limit reached or address suppressed")
    db.commit()
    values = {key: key.replace(".", " ") for key in email_templates.references(data)}
    values.update({"recipient.firstName": "Alex", "recipient.name": "Alex Meyer",
                   "recipient.email": "alex@example.org", "event.label": "Sample notification"})
    data.subject = "[Test] " + data.subject
    try:
        message = email_templates.render(data, values, recipient, "https://example.org/")
        asyncio.run(provider.send(with_unsubscribe(message, actor.id)))
    except (email_transport.EmailBlocked, email_transport.EmailRetry):
        raise HTTPException(502, "Test email could not be confirmed") from None
    return {"accepted": True}


class SuppressionInput(BaseModel):
    email: str = Field(max_length=320)
    reason: Literal["hard_bounce", "spam_complaint", "unsubscribe"]


@router.post("/email-feedback")
def email_feedback(data: SuppressionInput, authorization: str = Header(default=""), db=DB):
    """Authenticated relay endpoint for normalised permanent provider feedback."""
    from src.app.domain_events.email_limits import digest
    from sqlalchemy.dialects.postgresql import insert as postgres
    from sqlalchemy.dialects.sqlite import insert as sqlite
    token = os.getenv("FLOCKI_EMAIL_FEEDBACK_SECRET", "")
    if len(token) < 32 or not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(403, "Forbidden")
    insert = sqlite if db.get_bind().dialect.name == "sqlite" else postgres
    db.execute(insert(EmailSuppression).values(digest=digest(data.email), reason=data.reason)
               .on_conflict_do_nothing())
    db.commit()
    return {"accepted": True}


class UnsubscribeInput(BaseModel):
    token: str = Field(min_length=80, max_length=512)


EMAIL_TOPICS = {"rosters": "Roster assignments", "services": "Services", "calendar": "Calendar events", "sermons": "Sermons",
                "people": "People", "people_flows": "People Flows"}


def unsubscribe_context(data, db):
    """The encrypted capability authorises only an email opt-out for this address."""
    from cryptography.fernet import InvalidToken
    from sqlalchemy import delete
    from src.app.domain_events.email_limits import digest, unsubscribe_cipher
    from src.app.notifications.models import Subscription

    try:
        uid, expected, group_id = unsubscribe_cipher().decrypt(data.token.encode()).decode().split(":")
        if uid.startswith("person-"):
            profile = db.get(Person, int(uid.removeprefix("person-")), with_for_update=True)
            address = email_transport.address(profile.email) if profile else None
            if not address or not secrets.compare_digest(expected, digest(address)):
                raise InvalidToken()
            return address, {"mute:rosters": EMAIL_TOPICS["rosters"]}
        account = db.get(User, int(uid), with_for_update=True)
        address = email_transport.address(account.email) if account else None
        if not address or not secrets.compare_digest(expected, digest(address)):
            raise InvalidToken()
    except (InvalidToken, ValueError):
        raise HTTPException(400, "Invalid unsubscribe link") from None
    choices = {"mute:" + key: name for key, name in EMAIL_TOPICS.items()}
    if group_id != "0" and account.person_id:
        group = db.get(Group, int(group_id))
        if group and db.scalar(group_members(group.id).where(GroupMembership.person_id == account.person_id)):
            choices["mute:group:" + group_id] = group.name + " (team)"
    return account.id, choices


@router.post("/email-options")
def email_options(data: UnsubscribeInput, db=DB):
    _, choices = unsubscribe_context(data, db)
    return [{"key": key, "label": name} for key, name in choices.items()]


class UnsubscribeSelection(UnsubscribeInput):
    choices: list[str] = Field(min_length=1, max_length=10)


@router.post("/email-unsubscribe")
def unsubscribe_email(data: UnsubscribeSelection, db=DB):
    from sqlalchemy import delete
    from sqlalchemy.dialects.postgresql import insert as postgres
    from sqlalchemy.dialects.sqlite import insert as sqlite
    from src.app.notifications.models import Subscription

    uid, options = unsubscribe_context(data, db)
    if isinstance(uid, str):
        from src.app.domain_events.email_limits import digest
        if data.choices not in (["all"], ["mute:rosters"]):
            raise HTTPException(422, "Choose a valid email preference")
        key = digest(uid if data.choices == ["all"] else "roster:" + uid)
        insert = sqlite if db.get_bind().dialect.name == "sqlite" else postgres
        db.execute(insert(EmailSuppression).values(digest=key, reason="unsubscribe").on_conflict_do_nothing())
    elif data.choices == ["all"]:
        db.execute(delete(Subscription).where(Subscription.user_id == uid, Subscription.section == "email"))
    elif set(data.choices) <= options.keys():
        insert = sqlite if db.get_bind().dialect.name == "sqlite" else postgres
        for key in set(data.choices):
            db.execute(insert(Subscription).values(user_id=uid, section=key).on_conflict_do_nothing())
    else:
        raise HTTPException(422, "Choose a valid email preference")
    db.commit()
    return {"subscribed": False}
