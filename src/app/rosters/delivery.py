"""Single-recipient roster invitations delivered by the existing async dispatcher."""
import secrets
from datetime import timedelta
from html import escape

from sqlalchemy import or_, select

from src.app import slack
from src.app.domain_events import dispatch, email_limits, email_transport, outbox, slack_transport
from src.app.domain_events.models import EmailSuppression
from src.app.domain_events.router import dm_member
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.services.eventService import EventService
from src.app.notifications.models import Subscription, now
from src.app.rosters.models import DutyReply
from src.app.rosters.replies import current, token_digest
from src.app.users.models.database.models import User

OPTIONS = (("accepted", "Accept"), ("tentative", "Tentatively accept"), ("declined", "Decline"))


def links(origin, token):
    return [(label, f"{origin}/roster-reply#{choice}.{token}") for choice, label in OPTIONS]


def slack_target(db, person, account):
    cfg = slack.read(db)
    if not (cfg.get("enabled") and cfg.get("install") and cfg.get("token")):
        return None
    if account:
        member = dm_member(db, account.id, cfg) if account.enabled else None
    else:
        link = slack.read(db, f"person-link:{person.id}")
        member = link.get("member") if (
            link.get("install") == cfg["install"] and link.get("verified") is True
            and link.get("person_id") == person.id and person.email
            and link.get("email_digest") == email_limits.digest(person.email)
        ) else None
    return (cfg, member) if member else None


def email_target(db, person, account, group_id):
    if account:
        if (not account.enabled or not db.get(Subscription, (account.id, "email"))
                or db.get(Subscription, (account.id, "mute:rosters"))
                or (group_id and db.get(Subscription, (account.id, f"mute:group:{group_id}")))):
            return None
    address = email_transport.address(account.email if account else person.email)
    if not address or db.get(EmailSuppression, email_limits.digest("roster:" + address)):
        return None
    return address


def destination_matches(db, person, job):
    account = db.scalar(select(User).where(User.person_id == person.id))
    if job.delivery == "slack":
        target = slack_target(db, person, account)
        return target and job.destination_hash == token_digest(f"{target[0]['install']}:{target[1]}")
    if job.delivery == "email":
        address = email_transport.address(account.email if account else person.email)
        return (not account or account.enabled) and address and job.destination_hash == email_limits.digest(address)
    return False


def prepare(db, job):
    context = current(EventService(EventDAO(db)), job.assignment_id, job.person_id)
    if not context or job.response:
        return None
    slot, person, info = context
    from src.app.rosters.lineups import absent_people
    if absent_people(db, slot, [person.id]):
        return None
    account = db.scalar(select(User).where(User.person_id == person.id))
    from src.app.rosters.lineups import serving_team
    group_id = serving_team(db, slot) if slot.purpose == "position" else slot.group_id
    day, clock = info["date"], info["time"]
    when = day.strftime("%A, %d %B %Y") + (clock.strftime(" at %H:%M") if clock else "")
    description = " · ".join(filter(None, (slot.label, info["ministry"], info["team"], info["service"])))
    description = f"{description}\n{when}"
    if slot.note:
        description += f"\nAssignment notes: {slot.note}"
    return (description, slack_target(db, person, account),
            email_target(db, person, account, group_id),
            account.id if account else f"person-{person.id}", group_id)


def message(recipient, description, actions):
    heading = "Can you serve?"
    note = "Confirm your first reply without signing in. To change it later, sign in to Flocki."
    text = "\n\n".join([heading, description, *(f"{name}: {url}" for name, url in actions), note])
    buttons = " ".join(
        f'<a style="display:inline-block;background:{colour};color:white;padding:12px 16px;'
        f'border-radius:8px;margin:4px 2px;text-decoration:none" href="{escape(url)}">{name}</a>'
        for (name, url), colour in zip(actions, ("#047857", "#92400e", "#be123c"))
    )
    html = f"""<!doctype html><html><body style="background:#f1f5f9;padding:20px">
    <div style="margin:auto;max-width:520px;background:white;padding:24px;font:16px/1.6 Arial,sans-serif;color:#1e293b">
    <strong>Flocki · Roster assignment</strong><h1>{heading}</h1>
    <p>{escape(description).replace(chr(10), '<br>')}</p>{buttons}<p>{note}</p></div></body></html>"""
    return email_transport.Message(recipient, "Can you serve? Your Flocki roster assignment", text, html)


def _finish(job, delivery, at, *, error=None, provider_message_id=None):
    job.delivery = delivery
    job.outcome = outbox.outcome_for_status(
        "sent" if delivery in {"slack", "email"} else delivery
    )
    job.last_error = outbox.sanitise_error(error) if error else None
    job.updated_at = at
    if delivery in {"slack", "email"}:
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
    if job.attempts >= dispatch.MAX_ATTEMPTS:
        _finish(job, "failed", at, error=job.last_error)
        return
    job.delivery = "pending"
    job.outcome = outbox.OUTCOME_TRANSIENT
    job.next_attempt = at + timedelta(seconds=outbox.retry_delay(job.attempts, getattr(exc, "retry_after", None)))
    outbox.clear_claim(job)


async def recover_expired(session, *, at=None):
    at = at or now()
    rows = list(await session.scalars(select(DutyReply).where(
        DutyReply.delivery == "pending", DutyReply.claim_token.is_not(None),
        DutyReply.lease_expires_at.is_not(None), DutyReply.lease_expires_at <= at,
    ).with_for_update(skip_locked=True)))
    for job in rows:
        outbox.clear_claim(job)
        job.updated_at = at
    return len(rows)


async def claim_one(session, *, at=None):
    at = at or now()
    await recover_expired(session, at=at)
    job = await session.scalar(select(DutyReply).where(
        DutyReply.delivery == "pending", DutyReply.next_attempt <= at,
        or_(DutyReply.lease_expires_at.is_(None), DutyReply.lease_expires_at <= at),
    ).order_by(DutyReply.next_attempt, DutyReply.assignment_id, DutyReply.person_id)
        .limit(1).with_for_update(skip_locked=True))
    if not job:
        return None
    token = outbox.stamp_claim(job, at)
    claimed = {"assignment_id": job.assignment_id, "person_id": job.person_id, "token": token, "send": False}
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        _finish(job, "blocked", at, error="external delivery is disabled in demo workspaces")
        return claimed
    prepared = await session.run_sync(prepare, job)
    if not prepared:
        _finish(job, "obsolete", at, error="assignment is no longer eligible")
        return claimed
    description, target, address, principal, group_id = prepared
    reply_token = secrets.token_urlsafe(32)
    job.token_hash = token_digest(reply_token)
    try:
        origin = dispatch.web_origin("FLOCKI_SLACK_WEB_ORIGIN")
        if origin and target:
            config, member = target
            claimed.update(send=True, transport="slack", config=config, member=member,
                           description=description, reply_token=reply_token, origin=origin,
                           address=address, principal=principal, group_id=group_id)
            job.destination_hash = token_digest(f"{config['install']}:{member}")
            return claimed
        provider, origin = email_transport.provider(), dispatch.email_origin()
        if not address or not provider or not origin:
            raise email_transport.EmailBlocked()
        mail = email_limits.with_unsubscribe(message(address, description, links(origin, reply_token)),
                                             principal, group_id)
        job.destination_hash = email_limits.digest(address)
        claimed.update(send=True, transport="email", provider=provider, mail=mail,
                       reply_token=reply_token, address=address)
    except email_transport.EmailBlocked as exc:
        job.token_hash = None
        _finish(job, "blocked", at, error=exc)
    return claimed


async def recheck_one(session, claimed, *, at=None):
    at = at or now()
    job = await session.get(DutyReply, (claimed["assignment_id"], claimed["person_id"]), with_for_update=True)
    if not job or job.claim_token != claimed["token"] or job.delivery != "pending" or job.response:
        claimed["send"] = False
        if job and job.claim_token == claimed["token"] and job.response:
            _finish(job, "obsolete", at, error="assignment was answered before send")
        return claimed
    prepared = await session.run_sync(prepare, job)
    if not prepared:
        _finish(job, "obsolete", at, error="assignment changed before send")
        claimed["send"] = False
        return claimed
    description, target, address, principal, group_id = prepared
    if claimed.get("transport") == "slack":
        if not target:
            if address and email_transport.provider() and dispatch.email_origin():
                claimed["transport"] = "email"
            else:
                _finish(job, "blocked", at, error="roster destination is no longer eligible")
                claimed["send"] = False
                return claimed
        else:
            claimed["config"], claimed["member"] = target
    if claimed.get("transport") == "email":
        provider, origin = email_transport.provider(), dispatch.email_origin()
        if not address or not provider or not origin:
            _finish(job, "blocked", at, error="email transport is no longer configured")
            claimed["send"] = False
            return claimed
        mail = email_limits.with_unsubscribe(
            message(address, description, links(origin, claimed["reply_token"])), principal, group_id)
        if not await session.run_sync(email_limits.reserve, address):
            _finish(job, "blocked", at, error="email budget is exhausted")
            claimed["send"] = False
            return claimed
        claimed.update(provider=provider, mail=mail, address=address, reserved=address)
        job.destination_hash = email_limits.digest(address)
    return claimed


async def send_claimed(claimed):
    if claimed.get("transport") == "slack":
        try:
            message_id = await slack_transport.send_notice(
                claimed["config"], claimed["member"], direct_message=True,
                label="Can you serve?\n" + claimed["description"],
                roster_links=links(claimed["origin"], claimed["reply_token"]))
        except slack_transport.SlackBlocked:
            if claimed.get("address") and email_transport.provider() and dispatch.email_origin():
                claimed["transport"] = "email"
                claimed["need_email_reserve"] = True
                provider, origin = email_transport.provider(), dispatch.email_origin()
                claimed["mail"] = email_limits.with_unsubscribe(
                    message(claimed["address"], claimed["description"],
                            links(origin, claimed["reply_token"])),
                    claimed["principal"], claimed["group_id"])
                claimed["provider"] = provider
                return None
            raise
        except slack_transport.SlackRetry:
            raise
        else:
            return message_id
    return await claimed["provider"].send(claimed["mail"])


async def complete_one(session, claimed, *, at=None, error=None, provider_message_id=None, channel=None):
    at = at or now()
    job = await session.get(DutyReply, (claimed["assignment_id"], claimed["person_id"]), with_for_update=True)
    if not job or job.claim_token != claimed["token"]:
        return False
    if error is None:
        _finish(job, channel or claimed.get("transport"), at, provider_message_id=provider_message_id)
        return True
    if claimed.get("reserved") and not getattr(error, "uncertain", False):
        await session.run_sync(email_limits.release, claimed["reserved"])
    if isinstance(error, email_transport.EmailBlocked):
        _finish(job, "blocked", at, error=error)
    elif isinstance(error, (slack_transport.SlackRetry, email_transport.EmailRetry)):
        _retry(job, at, error)
    else:
        _retry(job, at, email_transport.EmailRetry(uncertain=True))
        job.last_error = outbox.sanitise_error(error)
    return True


async def deliver_one(session, *, at=None):
    claimed = await claim_one(session, at=at)
    if not claimed:
        return False
    if claimed.get("send"):
        raise RuntimeError("Network delivery must release the database session before sending")
    return True


async def deliver_due(sessions, *, at=None):
    async with sessions.begin() as session:
        from src.app.tenancy.session import bind_request_session
        await session.run_sync(bind_request_session)
        claimed = await claim_one(session, at=at)
    if not claimed:
        return False
    if not claimed.get("send"):
        return True
    async with sessions.begin() as session:
        from src.app.tenancy.session import bind_request_session
        await session.run_sync(bind_request_session)
        claimed = await recheck_one(session, claimed, at=at)
    if not claimed.get("send"):
        return True
    error = None
    channel = None
    provider_message_id = None
    try:
        provider_message_id = await send_claimed(claimed)
        if claimed.get("need_email_reserve"):
            async with sessions.begin() as session:
                from src.app.tenancy.session import bind_request_session
                await session.run_sync(bind_request_session)
                claimed = await recheck_one(session, claimed, at=at)
            if not claimed.get("send"):
                return True
            provider_message_id = await send_claimed(claimed)
        channel = claimed.get("transport")
    except Exception as exc:
        error = exc
        if claimed.get("transport") == "slack" and isinstance(exc, slack_transport.SlackBlocked):
            error = email_transport.EmailBlocked()
    async with sessions.begin() as session:
        from src.app.tenancy.session import bind_request_session
        await session.run_sync(bind_request_session)
        await complete_one(session, claimed, at=at, error=error,
                           provider_message_id=provider_message_id, channel=channel)
    return True
