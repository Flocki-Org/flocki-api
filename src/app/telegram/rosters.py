"""Private Telegram roster invitations and verified callback replies."""
from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.i18n import tr, assignment_date
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.services.eventService import EventService
from src.app.rosters.models import DutyReply
from src.app.telegram.crypto import hash_secret
from src.app.telegram.delivery import active_link, config_ready, escape
from src.app.telegram.models import TelegramConfig, TelegramInteraction, TelegramPersonLink
from src.app.telegram.service import _now
from src.app.tenancy.context import current_tenant

log = logging.getLogger(__name__)

ACTIONS = (("accepted", "Accept"), ("declined", "Decline"), ("tentative", "Tentative"))
ACTION_VALUES = {choice for choice, _ in ACTIONS}
LABELS = {"accepted": "Accepted", "declined": "Declined", "tentative": "Tentative"}
TOKEN_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def invalidate_assignment(db: Session, assignment_id: int, person_id: int | None = None):
    now = _now()
    query = select(TelegramInteraction).where(
        TelegramInteraction.assignment_id == assignment_id,
        TelegramInteraction.state == "open",
    )
    if person_id is not None:
        query = query.where(TelegramInteraction.person_id == person_id)
    for row in db.scalars(query):
        row.state = "revoked"
        row.updated_at = now


def telegram_target(db: Session, person_id: int):
    config = config_ready(db)
    if config is None:
        return None
    link = active_link(db, person_id)
    if link is None or not link.notify:
        return None
    return config, link


def _zone():
    from src.app.rosters.replies import ZONE
    return ZONE


def _expires_at(day, clock) -> datetime:
    local = datetime.combine(day, clock or time(23, 59), tzinfo=_zone())
    return local.astimezone(UTC).replace(tzinfo=None)


def assignment_text(slot, info, *, response=None, locale=None) -> str:
    from src.app.rosters.replies import ZONE

    day, clock = info["date"], info["time"]
    when = assignment_date(day, clock, locale)
    when += f" ({ZONE.key})"
    lines = [
        escape("Flocki: " + tr("Can you serve?", locale)),
        escape(slot.label or "Duty"),
        escape(info.get("ministry") or ""),
        escape(when),
    ]
    if info.get("service"):
        lines.append(escape(info["service"]))
    if info.get("team"):
        lines.append(escape(info["team"]))
    if slot.note:
        lines.append(escape(tr("Notes", locale) + ": " + slot.note))
    if response:
        lines.append(escape(tr("Your reply", locale) + ": " + tr(LABELS.get(response, response), locale)))
    return "\n".join(line for line in lines if line)


def _new_token() -> str:
    token = secrets.token_urlsafe(16)
    if len(token.encode()) > 64 or any(char not in TOKEN_ALPHABET for char in token):
        token = secrets.token_hex(16)
    return token


def prepare_buttons(db: Session, job: DutyReply, slot, info, config: TelegramConfig, link: TelegramPersonLink):
    invalidate_assignment(db, job.assignment_id, job.person_id)
    now = _now()
    expires = _expires_at(info["date"], info["time"])
    buttons = []
    for action, label in ACTIONS:
        token = _new_token()
        db.add(TelegramInteraction(
            token_hash=hash_secret(token),
            person_id=job.person_id,
            assignment_id=job.assignment_id,
            assignment_revision=slot.revision,
            chat_id=int(link.private_chat_id),
            bot_id=config.bot_id,
            action=action,
            state="open",
            expires_at=expires,
            created_at=now,
            updated_at=now,
        ))
        buttons.append({"text": tr(label, job.delivery_locale), "callback_data": token})
    db.flush()
    return {
        "text": assignment_text(slot, info, locale=job.delivery_locale),
        "reply_markup": {"inline_keyboard": [buttons]},
        "chat_id": int(link.private_chat_id),
        "user_id": int(link.telegram_user_id),
        "token": config.token_encrypted,
        "bot_id": config.bot_id,
        "config_version": config.config_version,
    }


def remember_message(db: Session, assignment_id: int, person_id: int, message_id):
    if message_id is None:
        return
    now = _now()
    for row in db.scalars(select(TelegramInteraction).where(
        TelegramInteraction.assignment_id == assignment_id,
        TelegramInteraction.person_id == person_id,
        TelegramInteraction.state == "open",
    )):
        row.message_id = int(message_id)
        row.updated_at = now


def _callback_parts(query: dict):
    data = query.get("data")
    sender = query.get("from") or {}
    message = query.get("message") or {}
    chat = message.get("chat") or {}
    return data, sender, message, chat


def handle_callback(db: Session, config: TelegramConfig, query: dict) -> dict:
    callback_id = query.get("id")
    data, sender, message, chat = _callback_parts(query)
    result = {"callback_id": callback_id, "toast": "This invitation is no longer available.", "edit": None}
    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        result["toast"] = "Telegram is unavailable in this workspace."
        return result
    if not config or not config.enabled or not config.token_encrypted or config.status in {"disconnected", "error"}:
        result["toast"] = "Telegram is disabled."
        return result
    if not isinstance(data, str) or not data or len(data.encode()) > 64 or any(char not in TOKEN_ALPHABET for char in data):
        return result
    if chat.get("type") != "private":
        result["toast"] = "Reply from your private chat with the bot."
        return result
    if not sender.get("id") or sender.get("is_bot"):
        result["toast"] = "This reply could not be verified."
        return result
    interaction = db.scalar(select(TelegramInteraction).where(
        TelegramInteraction.token_hash == hash_secret(data),
    ).with_for_update())
    now = _now()
    if (interaction is None or interaction.assignment_id is None or interaction.action not in ACTION_VALUES
            or interaction.bot_id != config.bot_id):
        return result
    if interaction.expires_at and interaction.expires_at <= now:
        interaction.state = "expired"
        interaction.updated_at = now
        result["toast"] = "This invitation has expired."
        return result
    if interaction.state not in {"open", "used"}:
        return result
    link = db.scalar(select(TelegramPersonLink).where(
        TelegramPersonLink.person_id == interaction.person_id,
        TelegramPersonLink.state == "active",
    ))
    chat_id = chat.get("id")
    if (link is None or int(sender["id"]) != int(link.telegram_user_id)
            or chat_id is None or int(chat_id) != int(link.private_chat_id)
            or (interaction.chat_id is not None and int(interaction.chat_id) != int(chat_id))):
        result["toast"] = "This reply could not be verified."
        return result
    from src.app.rosters import replies

    service = EventService(EventDAO(db))
    context = replies.current(service, interaction.assignment_id, interaction.person_id, lock=True)
    if not context:
        interaction.state = "revoked"
        interaction.updated_at = now
        result["toast"] = "This assignment is no longer available."
        return result
    slot, person, info = context
    if slot.revision != interaction.assignment_revision:
        interaction.state = "revoked"
        interaction.updated_at = now
        result["toast"] = "This assignment changed. Use the latest invitation."
        return result
    reply = next((row for row in slot.replies if row.person_id == person.id), None)
    locale = reply.delivery_locale if reply else None
    current_response = reply.response if reply else None
    if current_response == interaction.action:
        interaction.state = "used"
        interaction.updated_at = now
        result["toast"] = tr("Already recorded", locale) + ": " + tr(LABELS[interaction.action], locale) + "."
        result["edit"] = _edit_payload(config, link, interaction, slot, info, current_response, locale)
        return result
    try:
        replies.record(db, slot, person.id, interaction.action, source="telegram", commit=False)
    except HTTPException as exc:
        result["toast"] = str(exc.detail)
        return result
    interaction.state = "used"
    interaction.updated_at = _now()
    result["toast"] = tr("Recorded", locale) + ": " + tr(LABELS[interaction.action], locale) + "."
    result["edit"] = _edit_payload(config, link, interaction, slot, info, interaction.action, locale)
    return result


def _edit_payload(config, link, interaction, slot, info, response, locale):
    message_id = interaction.message_id
    if not message_id:
        return None
    return {
        "chat_id": int(link.private_chat_id),
        "message_id": int(message_id),
        "text": assignment_text(slot, info, response=response, locale=locale),
        "token": config.token_encrypted,
    }
