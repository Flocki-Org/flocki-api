"""Resolve Telegram destinations and skip reasons for the shared dispatcher."""
from __future__ import annotations

from sqlalchemy import select
from hashlib import sha256
from sqlalchemy.orm import Session

from src.app.i18n import tr
from src.app.domain_events.models import Delivery
from src.app.domain_events.registry import CATALOG
from src.app.rosters.models import DutyAssignment
from src.app.people.models.database.models import Person
from src.app.people_flows.service import live
from src.app.telegram.models import TelegramConfig, TelegramGroupMap, TelegramPersonLink
from src.app.telegram.transport import escape
from src.app.users.models.database.models import User

TELEGRAM_DELIVERIES = frozenset({"telegram_dm", "telegram_chat"})
SHARED_SECTIONS = frozenset({"people_flows"})
MINIMAL = "You have a new notification"


def config_ready(db: Session) -> TelegramConfig | None:
    config = db.scalar(select(TelegramConfig).limit(1))
    if (not config or not config.enabled or not config.token_encrypted
            or config.status != "connected"):
        return None
    return config


def skip_reason_for_config(db: Session) -> str | None:
    config = db.scalar(select(TelegramConfig).limit(1))
    if not config or not config.token_encrypted or config.status == "disconnected":
        return "telegram is not connected"
    if config.status == "error":
        return "telegram configuration is unhealthy"
    if not config.enabled:
        return "telegram is disabled"
    return None


def live_person(db: Session, person_id: int) -> Person | None:
    return db.scalar(select(Person).where(Person.id == person_id, *live))


def user_id_for_person(db: Session, person_id: int) -> int | None:
    user = db.scalar(select(User).where(User.person_id == person_id, User.enabled.is_(True)))
    return user.id if user else None


def active_link(db: Session, person_id: int) -> TelegramPersonLink | None:
    return db.scalar(select(TelegramPersonLink).where(
        TelegramPersonLink.person_id == person_id,
        TelegramPersonLink.state == "active",
    ))


def linked_person_ids(db: Session, group_id: int, *, after=0, limit=50) -> list[int]:
    from src.app.departments.organisation import group_members

    rows = db.scalars(
        select(Person.id).where(
            Person.id.in_(group_members(group_id)),
            Person.id > after,
            *live,
            Person.id.in_(select(TelegramPersonLink.person_id).where(TelegramPersonLink.state == "active")),
        ).order_by(Person.id).limit(max(0, min(limit, 100)))
    )
    return list(rows)


def person_in_group(db: Session, group_id: int, person_id: int) -> bool:
    from src.app.departments.organisation import group_members
    from src.app.groups.models.database.models import GroupMembership

    return db.scalar(group_members(group_id).where(GroupMembership.person_id == person_id).limit(1)) is not None


def assignment_skip(db: Session, event, person_id: int | None) -> str | None:
    if not str(getattr(event, "event_type", "")).startswith(("roster.", "ministry_duty.")):
        return None
    assignment = db.get(DutyAssignment, event.entity_id)
    if assignment is None or assignment.state != "published":
        return "assignment is stale"
    if person_id is not None and assignment.person_id not in {None, person_id}:
        return "assignment is stale"
    return None


def dm_destination(db: Session, person_id: int, event) -> tuple[dict | None, str | None]:
    reason = skip_reason_for_config(db)
    if reason:
        return None, reason
    if live_person(db, person_id) is None:
        return None, "telegram recipient is missing"
    stale = assignment_skip(db, event, person_id)
    if stale:
        return None, stale
    link = db.scalar(select(TelegramPersonLink).where(TelegramPersonLink.person_id == person_id))
    if link is None or link.state == "revoked":
        return None, "telegram private link is missing"
    if link.state == "pending":
        return None, "telegram private link is waiting for approval"
    if link.state == "opted_out" or not link.notify:
        return None, "telegram notifications are stopped"
    if link.state == "blocked":
        return None, "telegram bot is blocked"
    if link.state != "active":
        return None, "telegram private link is missing"
    config = config_ready(db)
    return {
        "token": config.token_encrypted,
        "bot_id": config.bot_id,
        "config_version": config.config_version,
        "chat_id": int(link.private_chat_id),
        "user_id": int(link.telegram_user_id),
        "person_id": person_id,
        "thread_id": None,
    }, None


def chat_destination(db: Session, group_id: int, event) -> tuple[dict | None, str | None]:
    reason = skip_reason_for_config(db)
    if reason:
        return None, reason
    stale = assignment_skip(db, event, None)
    if stale:
        return None, stale
    mapping = db.scalar(select(TelegramGroupMap).where(
        TelegramGroupMap.group_id == group_id,
        TelegramGroupMap.state == "active",
    ).order_by(TelegramGroupMap.id))
    if mapping is None:
        return None, "telegram group mapping is missing"
    config = config_ready(db)
    return {
        "token": config.token_encrypted,
        "bot_id": config.bot_id,
        "config_version": config.config_version,
        "chat_id": int(mapping.chat_id),
        "user_id": None,
        "person_id": None,
        "thread_id": mapping.thread_id,
        "mapping_id": mapping.id,
        "group_id": group_id,
    }, None


def destination_key(destination):
    return sha256(f'{destination.get("bot_id")}:{destination["chat_id"]}:{destination.get("thread_id") or 0}'.encode()).hexdigest()


def notice_text(*, label: str, open_link: str | None, shared: bool, event_type: str, body: str | None = None) -> str:
    definition = CATALOG.get(event_type)
    confidential = bool(definition and definition.section in SHARED_SECTIONS)
    heading = MINIMAL if shared or confidential else (label or MINIMAL)
    # Rich summaries have already been access-filtered. Keep the escaped HTML
    # and intact link inside Telegram's limit, including unusually escaped input.
    from html import escape as escape_attribute
    link = f'<a href="{escape_attribute(open_link, quote=True)}">{tr("Open in Flocki")}</a>' if open_link else ""
    parts = (body if body is not None else heading).splitlines()
    lines = []
    used = len(link) + 1
    for index, line in enumerate(parts):
        rendered = escape(("Flocki: " if index == 0 else "") + line)
        if used + len(rendered) + 1 > 3900:
            lines.append("More details in Flocki.")
            break
        lines.append(rendered)
        used += len(rendered) + 1
    if link:
        lines.append(link)
    return "\n".join(lines)


def mark_unhealthy(db: Session, error: str):
    config = db.scalar(select(TelegramConfig).limit(1))
    if config is None:
        return
    config.status = "error"
    config.last_error = (error or "Telegram credentials were rejected")[:180]


def apply_chat_migration(db: Session, chat_id: int, new_chat_id: int, destination=None):
    from src.app.telegram.service import _now

    if destination is not None:
        config = db.scalar(select(TelegramConfig).limit(1))
        if not config or (config.bot_id, config.config_version) != (destination.get("bot_id"), destination.get("config_version")):
            return
    for mapping in db.scalars(select(TelegramGroupMap).where(TelegramGroupMap.chat_id == int(chat_id))):
        mapping.chat_id = int(new_chat_id)
        mapping.updated_at = _now()


def mark_chat_removed(db: Session, chat_id: int):
    from src.app.telegram.service import _now

    for mapping in db.scalars(select(TelegramGroupMap).where(
        TelegramGroupMap.chat_id == int(chat_id),
        TelegramGroupMap.state == "active",
    )):
        mapping.state = "removed"
        mapping.updated_at = _now()
