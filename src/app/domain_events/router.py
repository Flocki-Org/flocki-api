"""Configure event subscriptions without exposing the Slack workspace directory."""

import asyncio
import os
import re
import secrets
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from fastapi import Header, APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import false, or_, select

from src.app.departments.organisation import group_members, group_ids, main_leaders, audience_memberships
from src.app.access.service import scopes_for
from src.app.database import get_db
from sqlalchemy.exc import IntegrityError

from src.app.domain_events import email_templates, email_transport
from src.app.domain_events.models import Delivery, EmailVersion, EmailSuppression, EmailTemplate, EventType, Rule
from src.app.domain_events.registry import CATALOG

from src.app.domain_events.rule_input import RuleInput
from src.app.domain_events.column_rules import COLUMN_EVENTS, board_options, can_manage_column, column_ministry, managed_columns
from src.app.domain_events.flow_rules import STEP_EVENTS
from src.app.people_flows.models import Step, Flow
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
PERSON_RECIPIENTS = {"person", "slack_dm", "email"}
GROUP_RECIPIENTS = {"group", "slack_dm_group", "email_group", "telegram_dm_group",
                    "telegram_chat", "telegram_both"}
TELEGRAM_PERSON_RECIPIENTS = {"telegram_dm"}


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

    allowed = group_ids(person_id) if "group" in scopes else (
        main_leaders().with_only_columns(GroupMembership.group_id)
        .where(GroupMembership.person_id == person_id)
    )
    from src.app.access.group_scope import administered_groups
    from src.app.access.ministry import coordinator_groups
    from src.app.departments.organisation import appointments, links
    link = links()
    appointed = select(Group.id).join(link,link.c.group_id == Group.id).where(
        *ACTIVE_GROUP,link.c.department_id.in_(appointments(person_id)))
    return Access(group_ids=frozenset(set(db.scalars(allowed.union(appointed)))
        | coordinator_groups(db, person_id) | administered_groups(db, person_id)))


def active_groups(db, access):
    stmt = select(Group.id, Group.name).where(*ACTIVE_GROUP)
    if not access.admin:
        stmt = stmt.where(Group.id.in_(access.group_ids))
    return dict(db.execute(stmt.order_by(Group.name, Group.id)).all())


def person_targets(db, access):
    stmt = (select(User.id, User.first_name, User.last_name, Person.first_name, Person.last_name)
            .outerjoin(Person, Person.id == User.person_id)
            .where(User.enabled.is_(True), or_(User.person_id.is_(None), Person.id.is_not(None) & Person.archived_at.is_(None))))
    active = audience_memberships().subquery()
    membership = (
        select(User.id, active.c.group_id).join(active, active.c.person_id == User.person_id)
        .where(User.enabled.is_(True))
    )
    if not access.admin:
        membership = membership.where(active.c.group_id.in_(access.group_ids))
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


def telegram_person_targets(db, access):
    from src.app.telegram.models import TelegramPersonLink
    from src.app.people_flows.service import live

    audience = audience_memberships().subquery()
    membership = select(audience.c.person_id, audience.c.group_id)
    stmt = (select(Person.id, Person.first_name, Person.last_name)
            .join(TelegramPersonLink, TelegramPersonLink.person_id == Person.id)
            .where(*live, TelegramPersonLink.state == "active", TelegramPersonLink.notify.is_(True)))
    if not access.admin:
        membership = membership.where(audience.c.group_id.in_(access.group_ids))
        stmt = stmt.where(Person.id.in_(membership.with_only_columns(audience.c.person_id)))
    scopes = defaultdict(set)
    for person_id, group_id in db.execute(membership):
        scopes[person_id].add(group_id)
    return sorted([
        {"id": str(pid), "label": " ".join(x for x in (first, last) if x) or f"Person {pid}",
         "scope_ids": sorted(scopes[pid])}
        for pid, first, last in db.execute(stmt)
    ], key=lambda option: (option["label"].casefold(), option["id"]))


def telegram_group_targets(db, groups):
    from src.app.telegram.models import TelegramGroupMap
    ids = set(db.scalars(select(TelegramGroupMap.group_id).where(TelegramGroupMap.state == "active")))
    return [dict(id=i, label=name) for i, name in groups.items() if i in ids]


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
    names, scopes = defaultdict(set), defaultdict(set)
    for route in routes:
        kind, _, key = route["owner"].partition(":")
        if not key.isascii() or not key.isdecimal():
            continue
        owner_id, channel_id = int(key), route["channel"]
        if kind == "group" and owner_id in groups:
            names[channel_id].add(groups[owner_id])
            scopes[channel_id].add(owner_id)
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
    return stmt.where(false())


def recipient_user_ids(db, rule, *, after=0, limit=50):
    stmt = recipient_query_for_rule(rule).where(User.id > after).order_by(User.id).limit(max(0, min(limit, 100)))
    return list(db.scalars(stmt))


def rule_contains_user(db, rule, uid):
    return db.scalar(recipient_query_for_rule(rule).where(User.id == uid).limit(1)) is not None


def target_allowed(db, target_kind, target_id, scope_id):
    if target_kind in TELEGRAM_PERSON_RECIPIENTS:
        from src.app.people.models.database.models import Person
        from src.app.people_flows.service import live
        from src.app.telegram.delivery import active_link, person_in_group

        pk = identifier(target_id)
        if pk is None or db.scalar(select(Person.id).where(Person.id == pk, *live)) is None:
            return False
        if active_link(db, pk) is None:
            return False
        if scope_id is None:
            return True
        return person_in_group(db, scope_id, pk)
    if target_kind in PERSON_RECIPIENTS | GROUP_RECIPIENTS:
        pk = identifier(target_id)
        if pk is None:
            return False
        if target_kind in GROUP_RECIPIENTS:
            if not ((scope_id is None or scope_id == pk) and group_active(db, pk)):
                return False
            if target_kind in {"telegram_chat", "telegram_both"}:
                from src.app.telegram.models import TelegramGroupMap
                mapped = db.scalar(select(TelegramGroupMap.id).where(
                    TelegramGroupMap.group_id == pk, TelegramGroupMap.state == "active").limit(1))
                return mapped is not None
            return True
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
            if kind == "group" and group_active(db, owner_id):
                return True
    return False


def may_dispatch_rule(db, rule):
    """Revalidate saved authority and destination after queues/revocations/settings changes."""
    if not rule.enabled or rule.created_by is None or rule.event_type not in CATALOG:
        return False
    creator = db.get(User, rule.created_by)
    if rule.column_id:
        column, ministry = column_ministry(db, rule.column_id)
        if not column or not ministry or not creator:
            return False
        if not access_for(db, creator).admin and not can_manage_column(db, creator, rule.column_id):
            return False
    if rule.step_id:
        from src.app.people_flows.service import has
        step = db.get(Step, rule.step_id)
        if (not step or not creator or not has(db, creator, "people_flows.manage")
                or db.get(Flow, step.flow).state != "published"):
            return False
    access = access_for(db, creator)
    if rule.column_id:
        if rule.scope_id is not None or rule.scope_role_id is not None:
            return False
    elif not access.covers(rule.scope_id) or (rule.scope_role_id is not None and not access.admin):
        return False
    if rule.scope_id is not None and not group_active(db, rule.scope_id):
        return False
    if rule.scope_role_id is not None:
        return False
    definition = CATALOG[rule.event_type]
    return (definition.accepts_filter(rule.scope_id, rule.scope_role_id)
            and target_allowed(db, rule.target_kind, rule.target_id, rule.scope_id))


def validate_rule(db, access, data, actor=None):
    if (data.event_type in STEP_EVENTS) != (data.step_id is not None):
        raise HTTPException(422, "Select a step for step activity only")
    if (data.event_type in COLUMN_EVENTS) != (data.column_id is not None):
        raise HTTPException(422, "Select a column for ministry task activity only")
    if data.step_id and data.column_id:
        raise HTTPException(422, "Choose either a flow step or a ministry task column")
    if data.column_id:
        if not actor or not (access.admin or can_manage_column(db, actor, data.column_id)):
            raise HTTPException(403, "Managing column rules requires ministry task and notification access")
        column, ministry = column_ministry(db, data.column_id)
        if not column or not ministry:
            raise HTTPException(422, "Choose a current ministry task column")
    if data.step_id:
        from src.app.people_flows.service import has
        if not access.admin or not actor or not has(db, actor, "people_flows.manage"):
            raise HTTPException(403, "Managing step rules requires People Flows and notification access")
        step = db.get(Step, data.step_id, with_for_update=True)
        if not step or db.get(Flow, step.flow).state == "archived":
            raise HTTPException(422, "Choose a current flow step")
    if data.column_id:
        if data.scope_id is not None or data.scope_role_id is not None:
            raise HTTPException(422, "Ministry task column rules apply to that column only")
    elif not access.covers(data.scope_id) or (data.scope_role_id is not None and not access.admin):
        raise HTTPException(403, "Choose a group you manage")
    if data.scope_id is not None and not group_active(db, data.scope_id):
        raise HTTPException(422, "Choose an active group")
    definition = CATALOG.get(data.event_type)
    if not (definition and db.get(EventType, data.event_type)
            and definition.accepts_filter(data.scope_id, data.scope_role_id)):
        raise HTTPException(422, "Choose a filter supported for this activity")
    if not target_allowed(db, data.target_kind, data.target_id, data.scope_id):
        raise HTTPException(422, "Choose an available recipient or mapped channel")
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
    binding = {"step_id": rule.step_id, "notify_actor": rule.notify_actor} if rule.step_id else {}
    if rule.column_id:
        binding = {"column_id": rule.column_id, "notify_actor": rule.notify_actor}
    return {"id": rule.id, **binding, **({"template_id": rule.template_id} if rule.template_id else {}), "event_type": rule.event_type, "scope_id": rule.scope_id,
            "scope_role_id": rule.scope_role_id, "target_kind": rule.target_kind, "target_id": rule.target_id,
            "enabled": rule.enabled and not needs_review, "needs_review": needs_review}


def existing_rule(db, access, rule_id, actor):
    row = db.get(Rule, rule_id, with_for_update=True)
    from src.app.people_flows.service import has
    if row is None or (row.step_id and not has(db, actor, "people_flows.manage")):
        raise HTTPException(404, "Rule unavailable")
    if row.column_id:
        if not (access.admin or can_manage_column(db, actor, row.column_id)):
            raise HTTPException(404, "Rule unavailable")
    elif not access.covers(row.scope_id):
        raise HTTPException(404, "Rule unavailable")
    return row


@router.get("")
def list_rules(capability_only: bool = False, db=DB, actor=Actor):
    access = access_for(db, actor)
    columns = managed_columns(db, actor, admin=access.admin)
    if capability_only:
        return dict(can_manage=access.can_manage or bool(columns), admin=access.admin)
    if not access.can_manage and not columns:
        return dict(types=[], groups=[], roles=[], people=[], channels=[], direct_messages=[], rules=[], can_manage=False, admin=False)
    groups = active_groups(db, access)
    if columns and not access.admin:
        board_groups, board_people = board_options(db, columns)
        groups = {**groups, **board_groups}
    event_types = select(EventType).where(EventType.key.in_(CATALOG)).order_by(EventType.label, EventType.key)
    rules = select(Rule).order_by(Rule.id)
    from src.app.people_flows.service import has
    bindings = []
    if access.admin and has(db, actor, "people_flows.manage"):
        bindings = [dict(id=sid, flow_id=fid, label=f"{flow} / {name}", state=state)
                    for sid, fid, flow, name, state in db.execute(
                        select(Step.id, Flow.id, Flow.name, Step.name, Flow.state)
                        .join(Flow, Flow.id == Step.flow).order_by(Flow.name, Step.position))]
    else:
        rules = rules.where(Rule.step_id.is_(None))
        event_types = event_types.where(EventType.key.not_in(STEP_EVENTS))
    if not columns:
        rules = rules.where(Rule.column_id.is_(None))
        event_types = event_types.where(EventType.key.not_in(COLUMN_EVENTS))
    elif not access.admin:
        managed_ids = [column["id"] for column in columns]
        rules = rules.where(or_(Rule.column_id.is_(None), Rule.column_id.in_(managed_ids)))
    if not access.admin:
        allowed = [key for key, definition in CATALOG.items() if "group" in definition.filter_kinds]
        if columns:
            allowed.extend(COLUMN_EVENTS)
        event_types = event_types.where(EventType.key.in_(allowed or [""]))
        if access.can_manage:
            rules = rules.where(or_(Rule.column_id.is_not(None), Rule.scope_id.in_(access.group_ids or [-1])))
        else:
            rules = rules.where(Rule.column_id.in_([column["id"] for column in columns]))
    from src.app.domain_events.dispatch import email_origin

    people = person_targets(db, access)
    if columns and not access.admin:
        known = {person["id"] for person in people}
        people = sorted([*people, *[person for person in board_people if person["id"] not in known]],
                        key=lambda item: (item["label"].casefold(), item["id"]))
    templates = db.scalars(select(EmailTemplate).order_by(EmailTemplate.name))
    return dict(
        flow_steps=bindings,
        task_columns=columns,
        email_configured=bool(email_transport.provider() and email_origin()),
        email_templates=[describe_template(t) for t in templates],
        can_manage=True, admin=access.admin,
        types=[dict(key=t.key, label=t.label, scope_kind=CATALOG[t.key].scope_kind,
                    variables=email_templates.available(t.key), filter_kinds=list(CATALOG[t.key].filter_kinds)) for t in db.scalars(event_types)],
        rules=[describe(rule) for rule in db.scalars(rules)],
        groups=[dict(id=i, label=name) for i, name in groups.items()],
        people=people,
        roles=[],
        direct_messages=dm_targets(db, people),
        telegram_people=telegram_person_targets(db, access),
        telegram_groups=telegram_group_targets(db, groups),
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
    validate_rule(db, access, data, actor)
    row = Rule(**data.model_dump(), created_by=actor.id)
    db.add(row)
    db.flush()
    result = describe(row)
    db.commit()
    return result


@router.put("/{rule_id}")
def update_rule(rule_id: int, data: RuleInput, db=DB, actor=Actor):
    access = access_for(db, actor)
    row = existing_rule(db, access, rule_id, actor)
    validate_rule(db, access, data, actor)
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
    row = existing_rule(db, access_for(db, actor), rule_id, actor)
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
    sample = "Service: Morning service\nWhen: Sun, 27 Dec 2026 · 09:00–10:30\nService leader: Alex Meyer\nSermon: Grace and truth\nPassage: John 1:14\nPreacher: Sam Jones"
    values["event.details"] = sample
    data.subject = "[Test] " + data.subject
    try:
        message = email_templates.render(data, values, recipient, "https://example.org/", activity_details=sample)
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
    # Provider callbacks cannot yet be mapped to a verified tenant.
    raise HTTPException(404, "Not found")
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
    from src.app.domain_events.email_limits import digest, unsubscribe_cipher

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


@router.post("/deliveries/{delivery_id}/replay")
def replay_delivery(delivery_id: int, db=DB, actor=Actor):
    if not access_for(db, actor).admin:
        raise HTTPException(403, "Administrator permission required")
    from src.app.domain_events.dispatch import replay_delivery_now

    row = db.get(Delivery, delivery_id)
    if row is None:
        raise HTTPException(404, "Delivery unavailable")
    if not replay_delivery_now(db, delivery_id):
        raise HTTPException(409, "Delivery cannot be replayed")
    db.commit()
    return {"id": delivery_id, "status": "pending"}
