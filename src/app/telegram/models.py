"""Shared webhook registry and tenant-owned Telegram configuration."""
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.types import Uuid

from src.app.database import Base


def _utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


class TelegramIntegration(Base):
    """Control-plane webhook registry. No tokens or message content."""

    __tablename__ = "telegram_integrations"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id = Column(Uuid(as_uuid=True), nullable=False, unique=True, index=True)
    provider = Column(String(16), nullable=False, default="telegram")
    bot_id = Column(BigInteger, unique=True)
    secret_hash = Column(String(64), nullable=False)
    enabled = Column(Boolean, nullable=False, default=False)
    config_version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)


class TelegramConfig(Base):
    __tablename__ = "telegram_config"

    id = Column(Integer, primary_key=True)
    integration_id = Column(Uuid(as_uuid=True), nullable=False, unique=True)
    bot_id = Column(BigInteger)
    bot_username = Column(String(64))
    bot_display_name = Column(String(128))
    token_encrypted = Column(Text)
    enabled = Column(Boolean, nullable=False, default=False)
    status = Column(String(24), nullable=False, default="disconnected")
    verified_at = Column(DateTime)
    webhook_registered_at = Column(DateTime)
    webhook_url = Column(String(300))
    last_error = Column(String(180))
    config_version = Column(Integer, nullable=False, default=1)
    created_by = Column(Integer)
    updated_by = Column(Integer)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (UniqueConstraint("tenant_id", name="ux_telegram_config_tenant"),)


class TelegramUpdate(Base):
    __tablename__ = "telegram_updates"

    id = Column(Integer, primary_key=True)
    integration_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    update_id = Column(BigInteger, nullable=False)
    config_version = Column(Integer, nullable=False, default=0, server_default=text("0"))
    payload = Column(JSON, nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    received_at = Column(DateTime, nullable=False, default=_utcnow)
    processed_at = Column(DateTime)

    __table_args__ = (
        UniqueConstraint("tenant_id", "integration_id", "update_id", name="ux_telegram_updates_dedupe"),
    )


class TelegramPersonLink(Base):
    __tablename__ = "telegram_person_links"

    id = Column(Integer, primary_key=True)
    person_id = Column(Integer, nullable=False)
    telegram_user_id = Column(BigInteger, nullable=False)
    private_chat_id = Column(BigInteger, nullable=False)
    username = Column(String(64))
    display_name = Column(String(128))
    state = Column(String(24), nullable=False, default="pending")
    notify = Column(Boolean, nullable=False, default=True)
    bot_id = Column(BigInteger)
    config_version = Column(Integer, nullable=False, default=1)
    approved_by = Column(Integer)
    approved_at = Column(DateTime)
    approval_method = Column(String(24))
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("tenant_id", "person_id", name="ux_telegram_person_links_person"),
        Index(
            "ux_telegram_person_links_identity",
            "tenant_id",
            "telegram_user_id",
            unique=True,
            sqlite_where=text("state <> 'revoked'"),
            postgresql_where=text("state <> 'revoked'"),
        ),
    )


class TelegramChallenge(Base):
    __tablename__ = "telegram_challenges"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), nullable=False)
    purpose = Column(String(16), nullable=False)
    person_id = Column(Integer)
    group_id = Column(Integer)
    bot_id = Column(BigInteger)
    config_version = Column(Integer, nullable=False, default=1)
    initiated_by = Column(Integer)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime)
    revoked_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (UniqueConstraint("tenant_id", "token_hash", name="ux_telegram_challenges_hash"),)


class TelegramGroupMap(Base):
    __tablename__ = "telegram_group_maps"

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, nullable=False)
    chat_id = Column(BigInteger, nullable=False)
    thread_id = Column(BigInteger)
    chat_type = Column(String(16), nullable=False)
    title = Column(String(128))
    state = Column(String(16), nullable=False, default="active")
    bot_id = Column(BigInteger)
    config_version = Column(Integer, nullable=False, default=1)
    mapped_by = Column(Integer)
    verified_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index("ix_telegram_group_maps_chat", "chat_id"),
        Index("ux_telegram_group_maps_one_active", "tenant_id", "group_id", unique=True,
              sqlite_where=text("state = 'active'"), postgresql_where=text("state = 'active'")),
    )


class TelegramInteraction(Base):
    __tablename__ = "telegram_interactions"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), nullable=False)
    person_id = Column(Integer, nullable=False)
    assignment_id = Column(Integer)
    assignment_revision = Column(Integer)
    chat_id = Column(BigInteger)
    bot_id = Column(BigInteger)
    action = Column(String(16))
    message_id = Column(BigInteger)
    state = Column(String(16), nullable=False, default="open")
    expires_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (UniqueConstraint("tenant_id", "token_hash", name="ux_telegram_interactions_hash"),)
