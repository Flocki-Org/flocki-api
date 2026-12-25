"""Administrator challenges that map Flocki groups to Telegram chats."""
from __future__ import annotations

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.audit.daos.auditDAO import AuditDAO
from src.app.groups.models.database.models import Group
from src.app.telegram import client
from src.app.telegram.crypto import decrypt_token, hash_secret
from src.app.telegram.linking import TOKEN_ALPHABET, _new_token, consume_challenge
from src.app.telegram.models import TelegramChallenge, TelegramConfig, TelegramGroupMap
from src.app.telegram.service import _now, _require_config

MAP_TTL = timedelta(minutes=20)
ADMIN_STATUSES = frozenset({"creator", "administrator"})
SUPPORTED_CHATS = frozenset({"group", "supergroup"})


def _audit(db: Session, mapping_id: int, action: str, summary: dict, actor=None):
    AuditDAO(db).record("telegram_group_map", mapping_id, action, summary, getattr(actor, "id", None))


def public_map(row: TelegramGroupMap) -> dict:
    return dict(
        id=row.id,
        group_id=row.group_id,
        chat_id=row.chat_id,
        thread_id=row.thread_id,
        chat_type=row.chat_type,
        title=row.title,
        state=row.state,
        verified_at=row.verified_at.isoformat() if row.verified_at else None,
    )


def list_maps(db: Session) -> list[dict]:
    _revalidate_deleted_groups(db)
    rows = db.scalars(select(TelegramGroupMap).order_by(TelegramGroupMap.id))
    return [public_map(row) for row in rows]


def challenge(db: Session, actor, group_id: int) -> dict:
    config = _require_config(db)
    if not config.enabled:
        raise HTTPException(409, "Enable Telegram before mapping groups")
    group = db.get(Group, group_id)
    if group is None or getattr(group, "status", "active") == "archived":
        raise HTTPException(404, "Group not found")
    from src.app.telegram.linking import invalidate_outstanding
    invalidate_outstanding(db, reason="remap", purpose="map", group_id=group_id)
    token = _new_token()
    now = _now()
    db.add(TelegramChallenge(
        token_hash=hash_secret(token),
        purpose="map",
        group_id=group_id,
        bot_id=config.bot_id,
        config_version=config.config_version,
        initiated_by=getattr(actor, "id", None),
        expires_at=now + MAP_TTL,
        created_at=now,
    ))
    AuditDAO(db).record("telegram_group_map", group_id, "challenge",
                        {"group_id": group_id}, getattr(actor, "id", None))
    db.commit()
    return {
        "group_id": group_id,
        "command": f"/map {token}",
        "expires_at": (now + MAP_TTL).isoformat(),
        "instructions": "Add the bot to the Telegram group, then a Telegram administrator must send this command in that group.",
    }


def revoke_map(db: Session, actor, mapping_id: int) -> dict:
    row = db.get(TelegramGroupMap, mapping_id)
    if row is None:
        raise HTTPException(404, "Mapping not found")
    row.state = "revoked"
    row.updated_at = _now()
    _audit(db, row.id, "revoke", {"group_id": row.group_id, "chat_id": row.chat_id}, actor)
    db.commit()
    return public_map(row)


def _revalidate_deleted_groups(db: Session):
    changed = False
    for mapping in db.scalars(select(TelegramGroupMap).where(TelegramGroupMap.state == "active")):
        group = db.get(Group, mapping.group_id)
        if group is None or getattr(group, "status", "active") == "archived":
            mapping.state = "revoked"
            mapping.updated_at = _now()
            _audit(db, mapping.id, "revoke", {"reason": "group_unavailable"})
            changed = True
    if changed:
        db.commit()


def _command_token(text: str) -> str:
    raw = (text or "").strip()
    if raw.startswith("/"):
        head, _, rest = raw.partition(" ")
        name = head[1:].split("@", 1)[0].lower()
        if name == "map":
            return rest.strip()
        return ""
    if raw and all(char in TOKEN_ALPHABET for char in raw) and 16 <= len(raw) <= 64:
        return raw
    return ""


def handle_group_message(db: Session, config: TelegramConfig, message: dict, *, preverified=False) -> str | None:
    chat = message.get("chat") or {}
    chat_type = chat.get("type")
    if chat_type == "channel":
        return None
    if chat_type not in SUPPORTED_CHATS:
        return None
    token = _command_token(message.get("text") or "")
    if not token:
        _refresh_title(db, chat)
        return None
    sender = message.get("from") or {}
    if not sender.get("id") or sender.get("is_bot"):
        return "Only a Telegram administrator can map this group."
    return _activate_from_challenge(db, config, message, token, int(sender["id"]), preverified=preverified)


def _refresh_title(db: Session, chat: dict):
    chat_id = chat.get("id")
    title = chat.get("title")
    if not chat_id or not title:
        return
    changed = False
    for mapping in db.scalars(select(TelegramGroupMap).where(
        TelegramGroupMap.chat_id == int(chat_id),
        TelegramGroupMap.state == "active",
    )):
        if mapping.title != title:
            mapping.title = title[:128]
            mapping.updated_at = _now()
            changed = True
    return changed


def _activate_from_challenge(db: Session, config: TelegramConfig, message: dict, token: str, sender_id: int, *, preverified=False) -> str:
    chat = message.get("chat") or {}
    chat_id = int(chat["id"])
    try:
        if not preverified:
            _verify_admin_and_bot(config, chat_id, sender_id)
        challenge = consume_challenge(db, token, purpose="map", bot_id=config.bot_id,
                                      config_version=config.config_version)
    except HTTPException as exc:
        return str(exc.detail)
    group = db.get(Group, challenge.group_id)
    if group is None:
        return "That Flocki group is no longer available."
    thread_id = message.get("message_thread_id") if chat.get("is_forum") else None
    existing = db.scalar(select(TelegramGroupMap).where(
        TelegramGroupMap.group_id == challenge.group_id,
        TelegramGroupMap.chat_id == chat_id,
        TelegramGroupMap.thread_id == thread_id,
        TelegramGroupMap.state == "active",
    ))
    now = _now()
    for previous in db.scalars(select(TelegramGroupMap).where(
            TelegramGroupMap.group_id == challenge.group_id, TelegramGroupMap.state == "active")):
        if existing is None or previous.id != existing.id:
            previous.state = "revoked"
            previous.updated_at = now
            _audit(db, previous.id, "revoke", {"reason": "remapped"})
    db.flush()
    mapping = existing or TelegramGroupMap(
        group_id=challenge.group_id,
        chat_id=chat_id,
        thread_id=thread_id,
        chat_type=chat.get("type"),
        created_at=now,
    )
    if existing is None:
        db.add(mapping)
    mapping.title = (chat.get("title") or "")[:128]
    mapping.state = "active"
    mapping.bot_id = config.bot_id
    mapping.config_version = config.config_version
    mapping.mapped_by = challenge.initiated_by
    mapping.verified_at = now
    mapping.updated_at = now
    db.flush()
    _audit(db, mapping.id, "map", {"group_id": mapping.group_id, "chat_id": chat_id, "chat_type": mapping.chat_type})
    return "This Telegram group is mapped."


def _verify_admin_and_bot(config: TelegramConfig, chat_id: int, sender_id: int):
    token = decrypt_token(config.token_encrypted)
    member = client.call(token, "getChatMember", chat_id=chat_id, user_id=sender_id) or {}
    if member.get("status") not in ADMIN_STATUSES:
        raise HTTPException(403, "Only a Telegram administrator can map this group.")
    bot = client.call(token, "getChatMember", chat_id=chat_id, user_id=config.bot_id) or {}
    status = bot.get("status")
    can_post = status in ADMIN_STATUSES or (status == "member" and bot.get("can_send_messages", True))
    if not can_post:
        raise HTTPException(409, "The bot cannot post in this group.")


def handle_membership(db: Session, config: TelegramConfig, update: dict) -> None:
    payload = update.get("my_chat_member") or {}
    chat = payload.get("chat") or {}
    chat_id = chat.get("id")
    new = payload.get("new_chat_member") or {}
    if not chat_id:
        return
    status = new.get("status")
    user = new.get("user") or {}
    from src.app.telegram.linking import handle_blocked
    bot_member = bool(user.get("id") and config.bot_id and int(user["id"]) == int(config.bot_id))
    if chat.get("type") == "private" and status in {"kicked", "left"}:
        handle_blocked(db, int(chat_id))
        return
    if not bot_member:
        return
    if status in {"kicked", "left"}:
        _mark_chat(db, int(chat_id), "removed", "bot_removed")
        return
    can_post = status in ADMIN_STATUSES or (status in {"member", "restricted"} and new.get("can_send_messages", True))
    if not can_post:
        _mark_chat(db, int(chat_id), "removed", "bot_cannot_post")
        return
    if chat.get("title"):
        _refresh_title(db, chat)


def handle_migration(db: Session, message: dict):
    source = message.get("migrate_from_chat_id")
    dest = (message.get("chat") or {}).get("id")
    if not source or not dest:
        if message.get("migrate_to_chat_id") and (message.get("chat") or {}).get("id"):
            source = message["chat"]["id"]
            dest = message["migrate_to_chat_id"]
        else:
            return
    for mapping in db.scalars(select(TelegramGroupMap).where(TelegramGroupMap.chat_id == int(source))):
        mapping.chat_id = int(dest)
        mapping.updated_at = _now()
        _audit(db, mapping.id, "migrate", {"from": int(source), "to": int(dest)})


def _mark_chat(db: Session, chat_id: int, state: str, reason: str):
    for mapping in db.scalars(select(TelegramGroupMap).where(
        TelegramGroupMap.chat_id == chat_id,
        TelegramGroupMap.state == "active",
    )):
        mapping.state = state
        mapping.updated_at = _now()
        _audit(db, mapping.id, state, {"reason": reason, "chat_id": chat_id})
