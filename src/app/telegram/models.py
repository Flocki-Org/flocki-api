"""Shared webhook registry and tenant-owned Telegram configuration."""
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, Integer, String, Text, UniqueConstraint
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
    payload = Column(JSON, nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    received_at = Column(DateTime, nullable=False, default=_utcnow)
    processed_at = Column(DateTime)

    __table_args__ = (
        UniqueConstraint("tenant_id", "integration_id", "update_id", name="ux_telegram_updates_dedupe"),
    )
