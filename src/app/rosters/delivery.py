"""Single-recipient roster invitations delivered by the existing async dispatcher."""
import secrets
from datetime import timedelta
from html import escape

from sqlalchemy import select

from src.app import slack
from src.app.domain_events import dispatch, email_limits, email_transport, slack_transport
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


async def deliver_one(session, *, at=None):
    at = at or now()
    job = await session.scalar(select(DutyReply).where(
        DutyReply.delivery == "pending", DutyReply.next_attempt <= at,
    ).order_by(DutyReply.next_attempt, DutyReply.assignment_id, DutyReply.person_id)
        .limit(1).with_for_update(skip_locked=True))
    if not job:
        return False
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        job.delivery = "blocked"
        return True
    prepared = await session.run_sync(prepare, job)
    if not prepared:
        job.delivery = "obsolete"
        return True
    description, target, address, principal, group_id = prepared
    token = secrets.token_urlsafe(32)
    job.attempts += 1
    try:
        origin = dispatch.web_origin("FLOCKI_SLACK_WEB_ORIGIN")
        if origin and target:
            config, member = target
            try:
                await slack_transport.send_notice(config, member, direct_message=True,
                    label="Can you serve?\n" + description, roster_links=links(origin, token))
            except slack_transport.SlackBlocked:
                pass  # Fall back to eligible email.
            except slack_transport.SlackRetry:
                if job.attempts < dispatch.MAX_ATTEMPTS:
                    raise
            else:
                job.delivery = "slack"
                job.token_hash = token_digest(token)
                job.destination_hash = token_digest(f"{config['install']}:{member}")
                return True
        provider, origin = email_transport.provider(), dispatch.email_origin()
        if not address or not provider or not origin:
            raise email_transport.EmailBlocked()
        mail = email_limits.with_unsubscribe(message(address, description, links(origin, token)),
                                             principal, group_id)
        if not await session.run_sync(email_limits.reserve, address):
            raise email_transport.EmailBlocked()
        await provider.send(mail)
        job.delivery, job.token_hash = "email", token_digest(token)
        job.destination_hash = email_limits.digest(address)
    except email_transport.EmailBlocked:
        job.delivery = "blocked"
    except (slack_transport.SlackRetry, email_transport.EmailRetry) as exc:
        if job.attempts >= dispatch.MAX_ATTEMPTS:
            job.delivery = "failed"
        else:
            job.next_attempt = at + timedelta(seconds=max(dispatch.RETRY_SECONDS, exc.retry_after or 0))
    return True
