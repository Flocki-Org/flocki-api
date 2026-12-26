"""Tenant-owned Trello OAuth state and connection records."""
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Column, DateTime, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.types import Uuid

from src.app.database import Base


def _utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


class TrelloOAuthState(Base):
    """Short-lived single-use callback state. The verifier is stored encrypted."""

    __tablename__ = "trello_oauth_states"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    state_hash = Column(String(64), nullable=False)
    initiated_by = Column(Integer, nullable=False)
    connection_id = Column(Uuid(as_uuid=True))
    code_verifier_encrypted = Column(Text, nullable=False)
    key_version = Column(Integer, nullable=False, default=1)
    redirect_uri = Column(String(300), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        UniqueConstraint("tenant_id", "state_hash", name="ux_trello_oauth_states_hash"),
        Index("ix_trello_oauth_states_expires", "expires_at"),
    )


class TrelloConnection(Base):
    __tablename__ = "trello_connections"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    status = Column(String(32), nullable=False, default="pending")
    trello_member_id = Column(String(64))
    trello_username = Column(String(128))
    trello_display_name = Column(String(128))
    access_token_encrypted = Column(Text)
    refresh_token_encrypted = Column(Text)
    key_version = Column(Integer, nullable=False, default=1)
    access_expires_at = Column(DateTime)
    refresh_expires_at = Column(DateTime)
    scopes = Column(String(300))
    created_by = Column(Integer)
    last_error = Column(String(180))
    last_refreshed_at = Column(DateTime)
    paused_at = Column(DateTime)
    disconnected_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index(
            "ux_trello_connections_member",
            "tenant_id",
            "trello_member_id",
            unique=True,
            sqlite_where=text("status <> 'disconnected' AND trello_member_id IS NOT NULL"),
            postgresql_where=text("status <> 'disconnected' AND trello_member_id IS NOT NULL"),
        ),
        Index("ix_trello_connections_status", "status"),
    )
