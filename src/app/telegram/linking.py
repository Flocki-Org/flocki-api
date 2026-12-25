"""Person Telegram links, deep-link challenges and private-chat commands."""
from __future__ import annotations

import secrets
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.audit.daos.auditDAO import AuditDAO
from src.app.people.models.database.models import Person
from src.app.people_flows.service import has, live
from src.app.rosters.models import DutyAssignment
from src.app.telegram.crypto import hash_secret
from src.app.telegram.models import (
    TelegramChallenge,
    TelegramConfig,
    TelegramInteraction,
    TelegramPersonLink,
)
from src.app.telegram.service import _now, _require_config
from src.app.tenancy.context import current_tenant

LINK_TTL = timedelta(minutes=30)
ACTIVE_STATES = frozenset({"pending", "active", "opted_out", "blocked"})
TOKEN_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def _audit(db: Session, person_id: int, action: str, summary: dict, actor=None):
    AuditDAO(db).record(
        "telegram_person_link",
        person_id,
        action,
        summary,
        getattr(actor, "id", None),
    )


def _person(db: Session, person_id: int) -> Person:
    row = db.scalar(select(Person).where(Person.id == person_id, *live))
    if row is None:
        raise HTTPException(404, "Person not found")
    return row


def _link_for_person(db: Session, person_id: int) -> TelegramPersonLink | None:
    return db.scalar(select(TelegramPersonLink).where(TelegramPersonLink.person_id == person_id))


def _link_for_user(db: Session, telegram_user_id: int) -> TelegramPersonLink | None:
    return db.scalar(select(TelegramPersonLink).where(
        TelegramPersonLink.telegram_user_id == telegram_user_id,
        TelegramPersonLink.state != "revoked",
    ))


def public_link(link: TelegramPersonLink | None, *, person_id: int) -> dict:
    if link is None or link.state == "revoked":
        return dict(person_id=person_id, linked=False, state="unlinked", telegram_user_id=None,
                    username=None, notify=None, approval_method=None, approved_at=None)
    return dict(
        person_id=person_id,
        linked=link.state == "active",
        state=link.state,
        telegram_user_id=link.telegram_user_id,
        username=link.username,
        notify=bool(link.notify),
        approval_method=link.approval_method,
        approved_at=link.approved_at.isoformat() if link.approved_at else None,
    )


def _new_token() -> str:
    token = secrets.token_urlsafe(32)
    if len(token) > 64 or any(char not in TOKEN_ALPHABET for char in token):
        token = secrets.token_hex(24)
    return token


def invite(db: Session, actor, person_id: int) -> dict:
    config = _require_config(db)
    if not config.enabled or not config.bot_username:
        raise HTTPException(409, "Enable Telegram before inviting people")
    _person(db, person_id)
    existing = _link_for_person(db, person_id)
    if existing and existing.state in ACTIVE_STATES:
        raise HTTPException(409, "This person already has a Telegram link")
    invalidate_outstanding(db, reason="reinvite", person_id=person_id)
    token = _new_token()
    now = _now()
    db.add(TelegramChallenge(
        token_hash=hash_secret(token),
        purpose="link",
        person_id=person_id,
        bot_id=config.bot_id,
        config_version=config.config_version,
        initiated_by=getattr(actor, "id", None),
        expires_at=now + LINK_TTL,
        created_at=now,
    ))
    _audit(db, person_id, "invite", {"purpose": "link", "expires_in_seconds": int(LINK_TTL.total_seconds())}, actor)
    db.commit()
    return {
        "person_id": person_id,
        "deep_link": f"https://t.me/{config.bot_username}?start={token}",
        "expires_at": (now + LINK_TTL).isoformat(),
    }


def _slack_verified(db: Session, person_id: int) -> bool:
    from src.app.slack import State

    row = db.scalar(select(State).where(State.key == f"person-link:{person_id}"))
    return bool(row and isinstance(row.data, dict) and row.data.get("verified"))


def _activate(db: Session, link: TelegramPersonLink, *, method: str, actor=None):
    if link.state == "revoked":
        raise HTTPException(409, "This Telegram link was revoked")
    collision = _link_for_user(db, link.telegram_user_id)
    if collision and collision.person_id != link.person_id:
        raise HTTPException(409, "This Telegram account is already linked to another person")
    link.state = "active"
    link.notify = True
    link.approval_method = method
    link.approved_by = getattr(actor, "id", None)
    link.approved_at = _now()
    link.updated_at = _now()
    _audit(db, link.person_id, "approve", {"method": method, "telegram_user_id": link.telegram_user_id}, actor)


def approve(db: Session, actor, person_id: int) -> dict:
    _person(db, person_id)
    link = _link_for_person(db, person_id)
    if link is None or link.state != "pending":
        raise HTTPException(409, "No Telegram link is waiting for approval")
    _activate(db, link, method="admin", actor=actor)
    db.commit()
    return public_link(link, person_id=person_id)


def confirm(db: Session, actor, person_id: int) -> dict:
    if getattr(actor, "person_id", None) != person_id:
        raise HTTPException(403, "Confirm your own Telegram link")
    link = _link_for_person(db, person_id)
    if link is None or link.state != "pending":
        raise HTTPException(409, "No Telegram link is waiting for confirmation")
    _activate(db, link, method="self", actor=actor)
    db.commit()
    return public_link(link, person_id=person_id)


def revoke_link(db: Session, actor, person_id: int) -> dict:
    _person(db, person_id)
    link = _link_for_person(db, person_id)
    invalidate_outstanding(db, reason="unlink", person_id=person_id)
    if link and link.state != "revoked":
        link.state = "revoked"
        link.notify = False
        link.updated_at = _now()
        _audit(db, person_id, "revoke", {"telegram_user_id": link.telegram_user_id}, actor)
    db.commit()
    return public_link(link, person_id=person_id)


def status(db: Session, person_id: int) -> dict:
    _person(db, person_id)
    return public_link(_link_for_person(db, person_id), person_id=person_id)


def invalidate_outstanding(db: Session, *, reason: str, person_id: int | None = None, drop_links=False,
                           drop_maps=False, purpose: str | None = None, group_id: int | None = None):
    now = _now()
    challenges = select(TelegramChallenge).where(
        TelegramChallenge.consumed_at.is_(None),
        TelegramChallenge.revoked_at.is_(None),
    )
    interactions = select(TelegramInteraction).where(TelegramInteraction.state == "open")
    if person_id is not None:
        challenges = challenges.where(TelegramChallenge.person_id == person_id)
        interactions = interactions.where(TelegramInteraction.person_id == person_id)
    if purpose is not None:
        challenges = challenges.where(TelegramChallenge.purpose == purpose)
    if group_id is not None:
        challenges = challenges.where(TelegramChallenge.group_id == group_id)
    for row in db.scalars(challenges):
        row.revoked_at = now
    if purpose is None and group_id is None:
        for row in db.scalars(interactions):
            row.state = "revoked"
            row.updated_at = now
    if drop_links:
        links = select(TelegramPersonLink).where(TelegramPersonLink.state != "revoked")
        if person_id is not None:
            links = links.where(TelegramPersonLink.person_id == person_id)
        for link in db.scalars(links):
            link.state = "revoked"
            link.notify = False
            link.updated_at = now
            _audit(db, link.person_id, "revoke", {"reason": reason})
    if drop_maps:
        from src.app.telegram.models import TelegramGroupMap
        for mapping in db.scalars(select(TelegramGroupMap).where(TelegramGroupMap.state == "active")):
            mapping.state = "revoked"
            mapping.updated_at = now
            AuditDAO(db).record("telegram_group_map", mapping.id, "revoke", {"reason": reason})


def load_challenge(db: Session, token: str, *, purpose: str, bot_id: int, config_version: int) -> TelegramChallenge:
    if not token or len(token) > 64 or any(char not in TOKEN_ALPHABET for char in token):
        raise HTTPException(409, "This invitation is not valid")
    row = db.scalar(select(TelegramChallenge).where(
        TelegramChallenge.token_hash == hash_secret(token),
        TelegramChallenge.purpose == purpose,
    ).with_for_update())
    now = _now()
    if row is None or row.revoked_at is not None:
        raise HTTPException(409, "This invitation is not valid")
    if row.consumed_at is not None:
        raise HTTPException(409, "This invitation was already used")
    if row.expires_at <= now:
        raise HTTPException(409, "This invitation has expired")
    if row.bot_id != bot_id or row.config_version != config_version:
        raise HTTPException(409, "This invitation is for a different bot")
    return row


def consume_challenge(db: Session, token: str, *, purpose: str, bot_id: int, config_version: int) -> TelegramChallenge:
    row = load_challenge(db, token, purpose=purpose, bot_id=bot_id, config_version=config_version)
    row.consumed_at = _now()
    db.flush()
    return row


def _command(text: str) -> tuple[str, str]:
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return "", ""
    head, _, rest = raw.partition(" ")
    name = head[1:].split("@", 1)[0].lower()
    return name, rest.strip()


def handle_private_message(db: Session, config: TelegramConfig, message: dict) -> str | None:
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    if chat.get("type") != "private" or not sender.get("id") or sender.get("is_bot"):
        return None
    command, argument = _command(message.get("text") or "")
    user_id = int(sender["id"])
    chat_id = int(chat["id"])
    if command == "start":
        return _start(db, config, user_id, chat_id, sender.get("username"), argument)
    link = _link_for_user(db, user_id)
    if command == "help":
        return ("Flocki commands: /status, /assignments, /unlink, /stop. "
                "Linking needs an invitation from Flocki.")
    if command == "status":
        return _status_text(link)
    if command == "assignments":
        return _assignments_text(db, link)
    if command in {"unlink", "stop"}:
        return _unlink_or_stop(db, link, stop=command == "stop")
    return None


def _start(db: Session, config: TelegramConfig, user_id: int, chat_id: int, username: str | None, token: str) -> str:
    if not token:
        return "Open the invitation link from Flocki to connect this Telegram account."
    try:
        challenge = load_challenge(db, token, purpose="link", bot_id=config.bot_id,
                                   config_version=config.config_version)
    except HTTPException as exc:
        return str(exc.detail)
    person_id = challenge.person_id
    existing_person = _link_for_person(db, person_id)
    if existing_person and existing_person.state in ACTIVE_STATES:
        return "This person already has a Telegram link."
    collision = _link_for_user(db, user_id)
    if collision and collision.person_id != person_id:
        return "This Telegram account is already linked to another person."
    try:
        challenge = consume_challenge(db, token, purpose="link", bot_id=config.bot_id,
                                      config_version=config.config_version)
    except HTTPException as exc:
        return str(exc.detail)
    now = _now()
    link = existing_person or TelegramPersonLink(person_id=person_id, created_at=now)
    if existing_person is None:
        db.add(link)
    elif existing_person.state == "revoked":
        invalidate_outstanding(db, reason="relink", person_id=person_id)
    link.telegram_user_id = user_id
    link.private_chat_id = chat_id
    link.username = username
    link.state = "pending"
    link.notify = False
    link.bot_id = config.bot_id
    link.config_version = config.config_version
    link.approved_by = None
    link.approved_at = None
    link.approval_method = None
    link.updated_at = now
    _audit(db, person_id, "pending", {"telegram_user_id": user_id})
    if _slack_verified(db, person_id):
        _activate(db, link, method="channel")
        return "Telegram is linked. You can use /status or /assignments."
    return ("Telegram received this invitation. An administrator must approve the link, "
            "or you can confirm it while signed in to Flocki.")


def _status_text(link: TelegramPersonLink | None) -> str:
    if link is None:
        return "This Telegram account is not linked."
    if link.state == "pending":
        return "This link is waiting for approval."
    if link.state == "opted_out":
        return "Notifications are stopped for this link."
    if link.state == "blocked":
        return "This bot is blocked. Unblock it in Telegram, then ask an administrator to restore the link."
    if link.state == "active":
        return "This Telegram account is linked."
    return "This Telegram account is not linked."


def _assignments_text(db: Session, link: TelegramPersonLink | None) -> str:
    if link is None or link.state != "active":
        return "Link and approve Telegram before viewing assignments."
    if not link.notify:
        return "Notifications are stopped. Send /start after a new invitation to resume."
    rows = list(db.scalars(select(DutyAssignment).where(
        DutyAssignment.person_id == link.person_id,
        DutyAssignment.state == "published",
    ).order_by(DutyAssignment.duty_date, DutyAssignment.id).limit(10)))
    if not rows:
        return "You have no published assignments."
    lines = ["Your assignments:"]
    for row in rows:
        day = row.duty_date.isoformat() if row.duty_date else (row.service_original_date.isoformat() if row.service_original_date else "")
        lines.append(f"- {day} {row.label}".strip())
    return "\n".join(lines)


def _unlink_or_stop(db: Session, link: TelegramPersonLink | None, *, stop: bool) -> str:
    if link is None:
        return "This Telegram account is not linked."
    invalidate_outstanding(db, reason="stop" if stop else "unlink", person_id=link.person_id)
    if stop:
        link.state = "opted_out"
        link.notify = False
        link.updated_at = _now()
        _audit(db, link.person_id, "opt_out", {"telegram_user_id": link.telegram_user_id})
        return "Notifications are stopped. Your link remains until you /unlink or an administrator revokes it."
    link.state = "revoked"
    link.notify = False
    link.updated_at = _now()
    _audit(db, link.person_id, "revoke", {"telegram_user_id": link.telegram_user_id, "source": "telegram"})
    return "Telegram is unlinked."


def handle_blocked(db: Session, telegram_user_id: int):
    link = _link_for_user(db, telegram_user_id)
    if link is None:
        return
    invalidate_outstanding(db, reason="blocked", person_id=link.person_id)
    link.state = "blocked"
    link.notify = False
    link.updated_at = _now()
    _audit(db, link.person_id, "blocked", {"telegram_user_id": telegram_user_id})


def can_view_person(db: Session, actor, person_id: int) -> bool:
    return getattr(actor, "person_id", None) == person_id or has(db, actor, "people.view")


def can_manage_person(db: Session, actor, person_id: int) -> bool:
    return (getattr(actor, "person_id", None) == person_id
            or has(db, actor, "people.edit")
            or has(db, actor, "integrations.manage"))


def require_enabled_tenant():
    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        raise HTTPException(409, "External integrations are disabled in demo workspaces")
