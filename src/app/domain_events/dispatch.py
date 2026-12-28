"""Async event fan-out and delivery. No per-event tasks or thread executor."""
import asyncio
import logging
import os
from secrets import token_hex
from urllib.parse import urlsplit
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import case, delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.app.i18n import language, delivery_locale, tr
from src.app.domain_events import content, email_templates, email_transport, outbox
from src.app.domain_events.models import AccessRequest, Delivery, DomainEvent, Rule
from src.app.domain_events.registry import CATALOG
from src.app.notifications.models import Notice, now

log = logging.getLogger(__name__)
POLL_SECONDS = 30
EVENT_BATCH = 20
RULE_BATCH = 50
SEND_BATCH = 20
MAX_ATTEMPTS = outbox.MAX_ATTEMPTS
RETRY_SECONDS = outbox.RETRY_BASE_SECONDS
LEASE_SECONDS = outbox.LEASE_SECONDS
# Dispatcher pool size is 1; keep tenant and provider work sequential.
TENANT_CONCURRENCY = 1
EXTERNAL_CONCURRENCY = 1
AUDIENCES = {"email_group": "email", "group": "person", "slack_dm_group": "slack_dm",
             "telegram_dm_group": "telegram_dm", "telegram_both": "telegram_dm"}
# Delivery.target_kind encodes provider and purpose:
# person=inbox, email=email, slack_dm=Slack DM, channel=Slack channel.
DELIVERY_PURPOSES = {
    "person": ("inbox", "inbox"),
    "email": ("email", "email"),
    "slack_dm": ("slack", "direct_message"),
    "channel": ("slack", "channel"),
    "telegram_dm": ("telegram", "direct_message"),
    "telegram_chat": ("telegram", "chat"),
}
SHARED_TARGETS = frozenset({"channel", "telegram_chat"})


def make_engine(url):
    if url.get_backend_name() == "sqlite":
        return create_async_engine(url.set(drivername="sqlite+aiosqlite"))
    # Session and transaction-pooler endpoints both work without prepared statements.
    return create_async_engine(url.set(drivername="postgresql+psycopg"), pool_size=1,
                               max_overflow=0, pool_pre_ping=True,
                               connect_args={"prepare_threshold": None})


def inbox_target(db, actor, event, lookup):
    """Resolve with the current domain's own rules, not the rule author's grants."""
    from src.app.events.permissions import grant_scopes
    from src.app.people_flows.models import Run

    definition = CATALOG.get(event.event_type)
    if not definition or not actor.enabled:
        return None
    if definition.target_type == "ministry_task":
        from src.app.ministry_tasks.models import TaskCard
        from src.app.ministry_tasks.service import can_view
        card = db.get(TaskCard, event.entity_id)
        actor_token = type("Actor", (), {"user_id": actor.id, "person_id": actor.person_id})()
        if not card or not can_view(db, actor_token, card.ministry_id):
            return None
        return card.title, f"/ministries/{card.ministry_id}/tasks"
    if definition.target_type:
        return lookup(definition.target_type, event.entity_id, definition.legacy_kind or event.event_type)
    if "global" not in grant_scopes(db, actor, definition.permission):
        return None
    if not db.get(Run, event.entity_id):
        return None
    return None, "/people/flows"


def resolve_for_recipient(db, actor, event):
    from src.app.events.daos.eventDAO import EventDAO
    from src.app.events.services.eventService import EventService
    from src.app.notifications.router import audiences

    lookup = audiences(db, actor, EventService(EventDAO(db)))
    return inbox_target(db, actor, event,
                        lambda kind, pk, action: lookup(SimpleNamespace(target_type=kind, target_id=pk, kind=action)))


def visible_to_recipient(db, user_id, event):
    from src.app.users.models.database.models import User

    user = db.get(User, user_id)
    return bool(user and resolve_for_recipient(db, user, event))


def access_path(delivery):
    return f"/notifications/activity/{delivery.access_key}"


def make_receipt(delivery):
    if not delivery.access_key:
        delivery.access_key = token_hex(24)


def slack_open_link(delivery):
    origin = web_origin("FLOCKI_SLACK_WEB_ORIGIN")
    return origin + access_path(delivery) if origin else None


def web_origin(setting):
    from src.app.tenancy.links import tenant_link_origin

    tenant_origin = tenant_link_origin()
    if tenant_origin:
        return tenant_origin
    origin = os.getenv(setting, "").rstrip("/")
    if origin.startswith("http://localhost") or origin.startswith("http://127.0.0.1"):
        return origin
    try:
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.path or url.query or url.fragment
                or any(ch in origin for ch in "<>| ") or chr(92) in origin):
            return None
    except ValueError:
        return None
    return origin


def email_origin():
    return web_origin("FLOCKI_EMAIL_WEB_ORIGIN")


def deliver_inbox(db, user_id, event, delivery):
    definition = CATALOG[event.event_type]
    if definition.legacy_kind and visible_to_recipient(db, user_id, event):
        legacy_kinds = ("event_created", "service_created") if event.event_type == "calendar.event_created" else (definition.legacy_kind,)
        # A built-in subscription that the recipient can see already covered this event.
        recent = db.scalar(select(Notice.id).where(
            Notice.user_id == user_id, Notice.kind.in_(legacy_kinds),
            Notice.target_type == definition.target_type, Notice.target_id == event.entity_id,
            Notice.created_at >= event.created_at - timedelta(seconds=2),
            Notice.created_at <= event.created_at + timedelta(seconds=2)).limit(1))
        if recent:
            return "skipped"
    make_receipt(delivery)
    db.add(Notice(user_id=user_id, section="activity", kind="domain_activity",
                  target_id=delivery.id, target_type="domain_delivery"))
    return "sent"


def slack_destination(db, scope_id, channel):
    from src.app.domain_events.router import configured_channel_routes
    from src.app.people_flows.service import eligible
    from src.app.slack import links, read

    cfg = read(db)
    if not cfg.get("enabled") or not cfg.get("token") or not cfg.get("bot"):
        return None
    routes = [
        mapping for mapping in configured_channel_routes(db, cfg)
        if mapping["channel"] == channel and (scope_id is None or mapping["owner"] == f"group:{scope_id}")
    ]
    if not routes:
        return None
    strict_owners = {mapping["owner"] for mapping in routes if mapping["trusted_only"]}
    if not strict_owners:
        return cfg, None
    mapping = links(db, cfg)
    # A trusted mapping covers the currently eligible group membership.
    # When several strict owners share an unscoped channel, everyone must be
    # trusted by every applicable mapping; a relaxed sibling cannot weaken it.
    trust = set.intersection(*({mapping[uid] for uid in eligible(db, [owner], assignment=False)
                                if uid in mapping} for owner in strict_owners))
    return (cfg, trust) if trust else None


def slack_dm_destination(db, user_id, event):
    from src.app.domain_events.router import dm_member
    from src.app.slack import read

    config = read(db)
    if not config.get("enabled") or not config.get("token"):
        return None
    member = dm_member(db, user_id, config)
    if member and getattr(event, "entered_step_id", None):
        from src.app.people_flows.models import Run, Step
        from src.app.slack import audience
        run = db.get(Run, event.entity_id)
        if run and run.status == "active" and run.step == event.entered_step_id:
            owner = run.assignee or db.get(Step, run.step).owner
            private = any(r["kind"] == "task" and r["owner"] == owner and r.get("private")
                          for r in config.get("routes", []))
            if owner and (owner.startswith("user:") or private) and member in audience(db, config, "task", owner):
                return None
    return (config, member) if member else None


def matching_rules(event, *, after=0):
    # An explicit subscription starts when configured. It never replays historic events.
    from .column_rules import ENTER as COLUMN_ENTER, LEFT as COLUMN_LEFT
    from .flow_rules import ENTER, COMPLETE
    triggers = [(Rule.event_type == event.event_type) & Rule.step_id.is_(None) & Rule.column_id.is_(None)]
    if event.entered_step_id:
        triggers.append((Rule.event_type == ENTER) & (Rule.step_id == event.entered_step_id))
    if event.completed_step_id:
        triggers.append((Rule.event_type == COMPLETE) & (Rule.step_id == event.completed_step_id))
    if getattr(event, "entered_column_id", None):
        triggers.append((Rule.event_type == COLUMN_ENTER) & (Rule.column_id == event.entered_column_id))
    if getattr(event, "left_column_id", None):
        triggers.append((Rule.event_type == COLUMN_LEFT) & (Rule.column_id == event.left_column_id))
    return select(Rule).where(
        Rule.id > after, or_(*triggers), Rule.enabled.is_(True),
        Rule.target_kind.in_((*AUDIENCES, "person", "email", "slack_dm", "channel",
                              "telegram_dm", "telegram_chat")),
        Rule.updated_at <= event.created_at,
        or_(Rule.scope_id.is_(None), Rule.scope_id == event.scope_id),
        Rule.scope_role_id.is_(None),
    ).order_by(Rule.id)


def audience_targets(db, rule, *, after):
    from src.app.domain_events.router import dm_targets, may_dispatch_rule, recipient_user_ids

    if not may_dispatch_rule(db, rule):
        return [], None
    if AUDIENCES[rule.target_kind] == "telegram_dm":
        from src.app.telegram.delivery import linked_person_ids
        people = linked_person_ids(db, int(rule.target_id), after=after, limit=RULE_BATCH)
        next_cursor = people[-1] if len(people) == RULE_BATCH else None
        return [str(person_id) for person_id in people], next_cursor
    people = recipient_user_ids(db, rule, after=after, limit=RULE_BATCH)
    next_cursor = people[-1] if len(people) == RULE_BATCH else None
    if AUDIENCES[rule.target_kind] == "slack_dm":
        # Only queue currently linked/opted-in members; verify again at send.
        return [r["id"] for r in dm_targets(db, [{"id": str(uid)} for uid in people])], next_cursor
    return [str(uid) for uid in people], next_cursor


async def fan_out_one(session):
    event = await session.scalar(select(DomainEvent).where(DomainEvent.dispatched_at.is_(None))
                                 .order_by(DomainEvent.id).limit(1).with_for_update(skip_locked=True))
    if not event:
        return False
    rules = list(await session.scalars(matching_rules(event, after=event.rule_cursor).limit(RULE_BATCH)))
    rows = []

    def add_targets(rule, kind, ids):
        from src.app.tenancy.context import current_tenant_id

        tenant_id = current_tenant_id()
        rows.extend({"event_id": event.id, "rule_id": rule.id, "target_kind": kind, "target_id": target,
                     **({"tenant_id": tenant_id} if tenant_id is not None else {})}
                    for target in ids)

    for rule in rules:
        kind = AUDIENCES.get(rule.target_kind)
        if kind:
            after = (event.audience_cursor or 0) if rule.id == event.audience_rule_id else 0
            targets, resume = await session.run_sync(audience_targets, rule, after=after)
            if rule.target_kind == "telegram_both" and after == 0:
                add_targets(rule, "telegram_chat", [rule.target_id])
            add_targets(rule, kind, targets)
            event.audience_rule_id = rule.id if resume is not None else None
            event.audience_cursor = resume
            if resume is None:
                event.rule_cursor = rule.id
            # Bound each transaction to at most one page of group recipients.
            # Cursors and inserts commit together, so a crash resumes without
            # dropping a page. Unique keys make a repeated page a no-op.
            break
        add_targets(rule, rule.target_kind, [rule.target_id])
        event.rule_cursor = rule.id
    else:
        if len(rules) < RULE_BATCH:
            event.dispatched_at = now()
    if rows:
        insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
        conflict = [Delivery.event_id, Delivery.target_kind, Delivery.target_id]
        if session.get_bind().dialect.name != "sqlite" or "tenant_id" in Delivery.__table__.c:
            conflict = [Delivery.tenant_id, *conflict]
        await session.execute(insert(Delivery).values(rows).on_conflict_do_nothing(index_elements=conflict))
        outbox.count("fan_out", len(rows))
    return True


def authorized_rule(db, job, event):
    from src.app.domain_events.router import may_dispatch_rule, rule_contains_user

    # If one overlapping rule was removed, another valid rule can still cover the recipient.
    criteria = (Rule.target_kind == job.target_kind) & (Rule.target_id == job.target_id)
    expanded = [rule_kind for rule_kind, delivery_kind in AUDIENCES.items() if delivery_kind == job.target_kind]
    if job.target_kind == "telegram_chat":
        expanded.append("telegram_both")
    if expanded:
        criteria = or_(criteria, Rule.target_kind.in_(expanded))
    rules = matching_rules(event).where(criteria)
    muted = set()
    if job.target_kind == "email":
        from src.app.notifications.models import Subscription
        muted = set(db.scalars(select(Subscription.section).where(Subscription.user_id == int(job.target_id))))
        if event.event_type in CATALOG and "mute:" + CATALOG[event.event_type].section in muted:
            return None
        rules = rules.order_by(None).order_by(
            case((Rule.target_kind == "email", 0), (Rule.target_kind == "email_group", 1), else_=2),
            (Rule.scope_id.is_(None) & Rule.scope_role_id.is_(None)), Rule.id)
    def covers(rule):
        if job.target_kind == "telegram_chat":
            return rule.target_kind in {"telegram_chat", "telegram_both"} and rule.target_id == job.target_id
        if rule.target_kind not in AUDIENCES:
            return True
        if AUDIENCES[rule.target_kind] == "telegram_dm":
            from src.app.telegram.delivery import person_in_group
            return person_in_group(db, int(rule.target_id), int(job.target_id))
        return rule_contains_user(db, rule, int(job.target_id))

    def actor_matches(rule):
        if not ((rule.step_id or rule.column_id) and not rule.notify_actor and job.target_kind not in SHARED_TARGETS):
            return False
        if job.target_kind == "telegram_dm":
            from src.app.users.models.database.models import User
            actor = db.get(User, event.actor_id) if event.actor_id else None
            return bool(actor and actor.person_id is not None and str(actor.person_id) == job.target_id)
        return str(event.actor_id) == job.target_id

    return next((rule for rule in db.scalars(rules.execution_options(yield_per=RULE_BATCH))
                 if not (rule.target_kind == "email_group" and "mute:group:" + rule.target_id in muted)
                 and not actor_matches(rule)
                 and may_dispatch_rule(db, rule)
                 and covers(rule)), None)


def _finish(job, status, at, *, error=None, provider_message_id=None):
    job.status = status
    job.outcome = outbox.outcome_for_status(status)
    job.last_error = outbox.sanitise_error(error) if error else None
    job.updated_at = at
    if status == "sent":
        job.sent_at = at
        if provider_message_id:
            job.provider_message_id = str(provider_message_id)[:64]
    outbox.clear_claim(job)


def _retry(job, at, exc):
    job.attempts = (job.attempts or 0) + 1
    job.last_error = outbox.sanitise_error(
        "provider result uncertain" if getattr(exc, "uncertain", False) else exc
    )
    job.updated_at = at
    if job.attempts >= MAX_ATTEMPTS:
        _finish(job, "failed", at, error=job.last_error)
        return
    job.status = "pending"
    job.outcome = outbox.OUTCOME_TRANSIENT
    job.next_attempt = at + timedelta(seconds=outbox.retry_delay(job.attempts, getattr(exc, "retry_after", None)))
    outbox.clear_claim(job)


async def recover_expired_deliveries(session, *, at=None):
    at = at or now()
    rows = list(await session.scalars(select(Delivery).where(
        Delivery.status == "pending", Delivery.claim_token.is_not(None),
        Delivery.lease_expires_at.is_not(None), Delivery.lease_expires_at <= at,
    ).with_for_update(skip_locked=True)))
    for job in rows:
        outbox.clear_claim(job)
        job.updated_at = at
    return len(rows)


async def claim_delivery(session, *, at=None):
    """Claim one due delivery and prepare a send. Caller must commit before network I/O."""
    at = at or now()
    await recover_expired_deliveries(session, at=at)
    job = await session.scalar(select(Delivery).join(DomainEvent).where(
        Delivery.status == "pending", Delivery.next_attempt <= at, DomainEvent.dispatched_at.is_not(None),
        or_(Delivery.lease_expires_at.is_(None), Delivery.lease_expires_at <= at),
    ).order_by(Delivery.next_attempt, Delivery.id).limit(1).with_for_update(of=Delivery, skip_locked=True))
    if not job:
        return None
    token = outbox.stamp_claim(job, at)
    if job.target_kind == "telegram_chat":
        job.telegram_destination = None
    event = await session.get(DomainEvent, job.event_id)
    rule = await session.run_sync(authorized_rule, job, event)
    prepared = {"id": job.id, "token": token, "kind": job.target_kind, "send": False}
    if not rule or event.event_type not in CATALOG:
        _finish(job, "obsolete", at, error="rule or event is no longer eligible")
        return prepared
    if job.target_kind == "person":
        _finish(job, await session.run_sync(deliver_inbox, int(job.target_id), event, job), at)
        return prepared
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        _finish(job, "blocked", at, error="external delivery is disabled in demo workspaces")
        return prepared
    try:
        if not job.delivery_locale:
            job.delivery_locale = await session.run_sync(delivery_locale, job)
        prepared["locale"] = job.delivery_locale
        label = tr(CATALOG[rule.event_type].label, job.delivery_locale)
        if job.target_kind == "email":
            job.rule_id = rule.id
            provider = email_transport.provider()
            origin = email_origin()
            if not provider or not origin:
                raise email_transport.EmailBlocked()
            make_receipt(job)
            prepared.update(send=True, transport="email", provider=provider)
        elif job.target_kind == "telegram_dm":
            from src.app.telegram.delivery import dm_destination
            destination, reason = await session.run_sync(dm_destination, int(job.target_id), event)
            if not destination:
                _finish(job, "blocked", at, error=reason or "telegram private link is missing")
                return prepared
            make_receipt(job)
            prepared.update(send=True, transport="telegram", destination=destination)
        elif job.target_kind == "telegram_chat":
            from src.app.telegram.delivery import chat_destination
            destination, reason = await session.run_sync(chat_destination, int(job.target_id), event)
            if not destination:
                _finish(job, "blocked", at, error=reason or "telegram group mapping is missing")
                return prepared
            make_receipt(job)
            prepared.update(send=True, transport="telegram", destination=destination)
        elif job.target_kind == "slack_dm":
            destination = await session.run_sync(slack_dm_destination, int(job.target_id), event)
            if not destination:
                _finish(job, "blocked", at, error="slack direct message is unavailable")
                return prepared
            config, member = destination
            make_receipt(job)
            open_link = slack_open_link(job)
            prepared.update(send=True, transport="slack", config=config, channel=member,
                            label=label, direct_message=True,
                            options={"open_link": open_link} if open_link else {})
        else:
            destination = await session.run_sync(slack_destination, rule.scope_id, job.target_id)
            if not destination:
                _finish(job, "blocked", at, error="slack channel is unavailable")
                return prepared
            config, trust = destination
            prepared.update(send=True, transport="slack", config=config, channel=job.target_id,
                            label=label, direct_message=False, options={"trusted_members": trust})
    except email_transport.EmailBlocked as exc:
        _finish(job, "blocked", at, error=exc)
    return prepared


async def recheck_delivery(session, claimed, *, at=None):
    with language(claimed.get("locale")):
        return await _recheck_delivery(session, claimed, at=at)


async def _recheck_delivery(session, claimed, *, at=None):
    """Recheck cancellation, eligibility and configuration after the claim commit."""
    at = at or now()
    job = await session.get(Delivery, claimed["id"], with_for_update=True)
    if not job or job.claim_token != claimed["token"] or job.status != "pending":
        claimed["send"] = False
        return claimed
    event = await session.get(DomainEvent, job.event_id)
    rule = await session.run_sync(authorized_rule, job, event)
    if not rule or event.event_type not in CATALOG:
        _finish(job, "obsolete", at, error="rule or event changed before send")
        claimed["send"] = False
        return claimed
    if job.target_kind == "email":
        if not email_transport.provider() or not email_origin():
            _finish(job, "blocked", at, error="email transport is no longer configured")
            claimed["send"] = False
        else:
            from src.app.domain_events.email_limits import reserve, with_unsubscribe
            try:
                message = await session.run_sync(email_templates.prepare, rule, event, job,
                                                 email_origin() + access_path(job))
                group_id = rule.target_id if rule.target_kind == "email_group" else None
                claimed["message"] = with_unsubscribe(message, int(job.target_id), group_id)
            except email_transport.EmailBlocked as exc:
                _finish(job, "blocked", at, error=exc)
                claimed["send"] = False
                return claimed
            recipient = message.recipient
            claimed["recipient"] = recipient
            if not await session.run_sync(reserve, recipient):
                _finish(job, "blocked", at, error="email budget is exhausted")
                claimed["send"] = False
            else:
                claimed["reserved"] = recipient
    elif job.target_kind == "telegram_dm":
        from src.app.telegram.delivery import dm_destination
        destination, reason = await session.run_sync(dm_destination, int(job.target_id), event)
        if not destination:
            _finish(job, "blocked", at, error=reason or "telegram private link is no longer eligible")
            claimed["send"] = False
        else:
            claimed["destination"] = destination
    elif job.target_kind == "telegram_chat":
        from src.app.telegram.delivery import chat_destination, destination_key
        destination, reason = await session.run_sync(chat_destination, int(job.target_id), event)
        if not destination:
            _finish(job, "blocked", at, error=reason or "telegram group mapping is no longer eligible")
            claimed["send"] = False
        else:
            # The event row serialises reservations for the same actual chat/topic.
            # Pending rows do not mean the provider received the message.
            await session.get(DomainEvent, job.event_id, with_for_update=True, populate_existing=True)
            key = destination_key(destination)
            other = await session.scalar(select(Delivery.id).where(
                Delivery.event_id == job.event_id, Delivery.id != job.id,
                Delivery.target_kind == "telegram_chat", Delivery.telegram_destination == key,
                Delivery.status == "sent").limit(1))
            if other is not None:
                job.telegram_destination = key
                _finish(job, "skipped", at, error="telegram destination already covered")
                claimed["send"] = False
            else:
                held = await session.scalar(select(Delivery.id).where(
                    Delivery.event_id == job.event_id, Delivery.id != job.id,
                    Delivery.target_kind == "telegram_chat", Delivery.telegram_destination == key,
                    Delivery.status == "pending", Delivery.lease_expires_at > at,
                    Delivery.claim_token.is_not(None)).limit(1))
                if held is not None:
                    job.next_attempt = at + timedelta(seconds=5)
                    outbox.clear_claim(job)
                    claimed["send"] = False
                else:
                    job.telegram_destination = key
                    claimed["destination"] = destination
    elif job.target_kind == "slack_dm":
        destination = await session.run_sync(slack_dm_destination, int(job.target_id), event)
        if not destination:
            _finish(job, "blocked", at, error="slack direct message is no longer eligible")
            claimed["send"] = False
        else:
            claimed["config"], claimed["channel"] = destination
    elif job.target_kind == "channel":
        destination = await session.run_sync(slack_destination, rule.scope_id, job.target_id)
        if not destination:
            _finish(job, "blocked", at, error="slack channel is no longer approved")
            claimed["send"] = False
        else:
            claimed["config"], trust = destination
            claimed["options"] = {"trusted_members": trust}
    if claimed.get("send") and job.target_kind != "email":
        label = tr(CATALOG[rule.event_type].label)
        if job.target_kind in {"telegram_dm", "telegram_chat"}:
            from src.app.telegram.delivery import notice_text, user_id_for_person
            shared = job.target_kind == "telegram_chat"
            account_id = None if shared else await session.run_sync(user_id_for_person, int(job.target_id))
            origin = web_origin("FLOCKI_TELEGRAM_WEB_ORIGIN") or web_origin("FLOCKI_SLACK_WEB_ORIGIN")
            open_link = origin + access_path(job) if origin and (shared or account_id) else None
            body = await session.run_sync(content.message, event, label, user_id=account_id, shared=shared,
                                          shared_group_id=int(job.target_id) if shared else None)
            claimed["text"] = notice_text(label=label, open_link=open_link, shared=shared,
                                          event_type=event.event_type, body=body)
        elif job.target_kind == "slack_dm":
            claimed["label"] = await session.run_sync(content.message, event, label, user_id=int(job.target_id))
        else:
            # A mapped channel does not grant access to sensitive personal records.
            detail = await session.run_sync(content.details, event, shared=True, shared_group_id=rule.scope_id)
            if not detail and trust:
                # Only disclose sensitive fields if every potentially allowed
                # Slack member currently has access; Slack verifies the actual
                # channel membership before sending. Otherwise keep the label.
                detail = await session.run_sync(trusted_channel_details, event, claimed["config"], trust)
            claimed["label"] = "\n".join(filter(None, (label, detail)))
    return claimed


def trusted_channel_details(db, event, config, trust):
    from src.app.slack import links

    authorized = {member for uid, member in links(db, config).items()
                  if member in trust and visible_to_recipient(db, uid, event)}
    return content.details(db, event) if trust and authorized == trust else ""


async def send_claimed_delivery(claimed):
    with language(claimed.get("locale")):
        return await _send_claimed_delivery(claimed)


async def _send_claimed_delivery(claimed):
    from src.app.domain_events.slack_transport import send_notice

    if claimed.get("transport") == "email":
        return await claimed["provider"].send(claimed["message"])
    if claimed.get("transport") == "telegram":
        from src.app.telegram.transport import send_message
        destination = claimed["destination"]
        return await send_message(destination["token"], destination["chat_id"], claimed["text"],
                                  thread_id=destination.get("thread_id"), user_id=destination.get("user_id"))
    options = dict(claimed.get("options") or {})
    if claimed.get("direct_message"):
        options["direct_message"] = True
    return await send_notice(claimed["config"], claimed["channel"], label=claimed["label"], **options)


async def complete_delivery(session, claimed, *, at=None, error=None, provider_message_id=None):
    at = at or now()
    job = await session.get(Delivery, claimed["id"], with_for_update=True)
    if not job or job.claim_token != claimed["token"]:
        return False
    if error is None:
        _finish(job, "sent", at, provider_message_id=provider_message_id)
        outbox.count("sent")
        return True
    from src.app.domain_events.slack_transport import SlackBlocked, SlackRetry
    from src.app.telegram.transport import TelegramBlocked, TelegramRetry

    if claimed.get("reserved") and not getattr(error, "uncertain", False):
        from src.app.domain_events.email_limits import release
        await session.run_sync(release, claimed["reserved"])
    if isinstance(error, TelegramBlocked):
        await session.run_sync(_apply_telegram_failure, error, claimed.get("destination") or {})
        _finish(job, "blocked", at, error=error)
        outbox.count("blocked")
    elif isinstance(error, (SlackBlocked, email_transport.EmailBlocked)):
        _finish(job, "blocked", at, error=error)
        outbox.count("blocked")
    elif isinstance(error, TelegramRetry):
        if error.migrate_to and claimed.get("destination"):
            from src.app.telegram.delivery import apply_chat_migration
            await session.run_sync(apply_chat_migration, claimed["destination"]["chat_id"], error.migrate_to, claimed["destination"])
        _retry(job, at, error)
        outbox.count("retry")
    elif isinstance(error, (SlackRetry, email_transport.EmailRetry)):
        _retry(job, at, error)
        outbox.count("retry")
    else:
        _retry(job, at, email_transport.EmailRetry(uncertain=True))
        job.last_error = outbox.sanitise_error(error)
        outbox.count("uncertain")
    return True


async def deliver_one(session, *, at=None):
    """Claim and finish one delivery. Network sends require deliver_due()."""
    claimed = await claim_delivery(session, at=at)
    if not claimed:
        return False
    if claimed.get("send"):
        raise RuntimeError("Network delivery must release the database session before sending")
    return True


async def deliver_due(sessions, *, at=None):
    async with sessions.begin() as session:
        from src.app.tenancy.session import bind_request_session
        await session.run_sync(bind_request_session)
        claimed = await claim_delivery(session, at=at)
    if not claimed:
        return False
    if not claimed.get("send"):
        return True
    async with sessions.begin() as session:
        from src.app.tenancy.session import bind_request_session
        await session.run_sync(bind_request_session)
        claimed = await recheck_delivery(session, claimed, at=at)
    if not claimed.get("send"):
        return True
    error = None
    provider_message_id = None
    try:
        provider_message_id = await send_claimed_delivery(claimed)
    except Exception as exc:
        error = exc
    async with sessions.begin() as session:
        from src.app.tenancy.session import bind_request_session
        await session.run_sync(bind_request_session)
        await complete_delivery(session, claimed, at=at, error=error,
                                provider_message_id=provider_message_id)
    return True


def _apply_telegram_failure(db, error, destination):
    from src.app.telegram.delivery import mark_chat_removed, mark_unhealthy
    from src.app.telegram.linking import handle_blocked

    from src.app.telegram.models import TelegramConfig
    config = db.scalar(select(TelegramConfig).limit(1))
    if not config or (config.bot_id, config.config_version) != (destination.get("bot_id"), destination.get("config_version")):
        return
    if getattr(error, "unhealthy", False):
        mark_unhealthy(db, str(error))
    if getattr(error, "blocked_user", None):
        handle_blocked(db, int(error.blocked_user))
    if getattr(error, "removed_chat", None):
        mark_chat_removed(db, int(error.removed_chat))


REPLAYABLE = {"failed", "blocked", "obsolete"}


def replay_delivery_now(db, delivery_id, *, at=None):
    """Requeue one unsuccessful delivery. Successful sends stay sent."""
    at = at or now()
    job = db.get(Delivery, delivery_id, with_for_update=True)
    if not job or job.status not in REPLAYABLE:
        return False
    event = db.get(DomainEvent, job.event_id)
    if not event or event.event_type not in CATALOG or event.dispatched_at is None:
        return False
    rule = authorized_rule(db, job, event)
    if not rule:
        return False
    if job.target_kind == "channel" and not slack_destination(db, rule.scope_id, job.target_id):
        return False
    if job.target_kind == "slack_dm" and not slack_dm_destination(db, int(job.target_id), event):
        return False
    if job.target_kind == "email" and (not email_transport.provider() or not email_origin()):
        return False
    if job.target_kind == "telegram_dm":
        from src.app.telegram.delivery import dm_destination
        destination, _ = dm_destination(db, int(job.target_id), event)
        if not destination:
            return False
    if job.target_kind == "telegram_chat":
        from src.app.telegram.delivery import chat_destination
        destination, _ = chat_destination(db, int(job.target_id), event)
        if not destination:
            return False
    job.status = "pending"
    job.outcome = outbox.OUTCOME_TRANSIENT
    job.next_attempt = at
    job.last_error = None
    job.updated_at = at
    outbox.clear_claim(job)
    outbox.count("replay")
    return True


async def replay_delivery(session, delivery_id, *, at=None):
    return await session.run_sync(replay_delivery_now, delivery_id, at=at)


async def prune(session):
    """Drop inbox pointers after 30 days. Keep events and deliveries for dedupe and audit."""
    ids = list(await session.scalars(select(DomainEvent.id).where(
        DomainEvent.dispatched_at < now() - timedelta(days=30),
        ~exists().where(Delivery.event_id == DomainEvent.id, Delivery.status == "pending"))
        .order_by(DomainEvent.id).limit(100)))
    if ids:
        await session.execute(delete(Notice).where(Notice.target_type == "domain_event", Notice.target_id.in_(ids)))
        await session.execute(delete(Notice).where(Notice.target_type == "domain_delivery", Notice.target_id.in_(
            select(Delivery.id).where(Delivery.event_id.in_(ids)))))
        await session.execute(delete(Notice).where(Notice.target_type == "domain_access_request", Notice.target_id.in_(
            select(AccessRequest.id).where(AccessRequest.event_id.in_(ids)))))
        outbox.count("prune", len(ids))


async def run(stop, engine):
    from src.app.rosters.delivery import deliver_due as deliver_invitation

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    next_prune = now()
    try:
        while not stop.is_set():
            try:
                from src.app.tenancy.context import tenant_context
                from src.app.tenancy.workers import list_active_tenants

                tenants = outbox.rotate_tenants(await asyncio.to_thread(list_active_tenants))
                for tenant in tenants:
                    if stop.is_set():
                        break
                    try:
                        with tenant_context(tenant):
                            for _ in range(EVENT_BATCH):
                                if stop.is_set():
                                    break
                                async with sessions.begin() as session:
                                    from src.app.tenancy.session import bind_request_session
                                    await session.run_sync(bind_request_session)
                                    if not await fan_out_one(session):
                                        break
                            for handler in (deliver_due, deliver_invitation):
                                for _ in range(SEND_BATCH):
                                    if stop.is_set():
                                        break
                                    if not await handler(sessions):
                                        break
                            if not stop.is_set() and now() >= next_prune:
                                async with sessions.begin() as session:
                                    from src.app.tenancy.session import bind_request_session
                                    await session.run_sync(bind_request_session)
                                    await prune(session)
                    except Exception as exc:
                        log.error("Domain dispatcher tenant %s paused (%s)", tenant.slug, type(exc).__name__)
                if not stop.is_set() and now() >= next_prune:
                    next_prune = now() + timedelta(minutes=30)
            except Exception as exc:
                # Don't log payloads, credentials or private event details.
                log.error("Domain notification dispatcher paused until next poll (%s)", type(exc).__name__)
            else:
                log.info("Domain dispatcher counters %s", outbox.snapshot())
            try:
                await asyncio.wait_for(stop.wait(), POLL_SECONDS)
            except TimeoutError:
                pass
    finally:
        await engine.dispose()
