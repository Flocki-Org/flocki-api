"""Tenant-owned Trello OAuth state and connection records."""
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, false, text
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


class TrelloBoardRegistry(Base):
    """Shared uniqueness registry. No tokens or task content."""

    __tablename__ = "trello_board_registry"

    trello_board_id = Column(String(64), primary_key=True)
    tenant_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    mapping_id = Column(Uuid(as_uuid=True), nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow)


class TrelloBoardMapping(Base):
    __tablename__ = "trello_board_mappings"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    connection_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    ministry_id = Column(Integer, nullable=False)
    trello_board_id = Column(String(64), nullable=False)
    trello_board_name = Column(String(160))
    trello_organization_id = Column(String(64))
    direction = Column(String(16), nullable=False, default="bidirectional")
    conflict_policy = Column(String(16), nullable=False, default="manual")
    mapping_revision = Column(Integer, nullable=False, default=1)
    status = Column(String(16), nullable=False, default="draft")
    initial_mode = Column(String(16))
    activation_cutoff = Column(DateTime)
    historical_card_ids = Column(JSON, nullable=False, default=list)
    excluded_card_ids = Column(JSON, nullable=False, default=list)
    last_incremental_at = Column(DateTime)
    last_full_at = Column(DateTime)
    created_by = Column(Integer)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index(
            "ux_trello_board_mappings_ministry",
            "tenant_id",
            "ministry_id",
            unique=True,
            sqlite_where=text("status <> 'unlinked'"),
            postgresql_where=text("status <> 'unlinked'"),
        ),
        Index(
            "ux_trello_board_mappings_board",
            "tenant_id",
            "trello_board_id",
            unique=True,
            sqlite_where=text("status <> 'unlinked'"),
            postgresql_where=text("status <> 'unlinked'"),
        ),
    )


class TrelloColumnMapping(Base):
    __tablename__ = "trello_column_mappings"

    id = Column(Integer, primary_key=True)
    board_mapping_id = Column(Uuid(as_uuid=True), ForeignKey("trello_board_mappings.id"), nullable=False, index=True)
    local_column_id = Column(Integer, nullable=False)
    trello_list_id = Column(String(64), nullable=False)
    inbound_enabled = Column(Boolean, nullable=False, default=True, server_default=false())
    outbound_enabled = Column(Boolean, nullable=False, default=False, server_default=false())
    default_outbound = Column(Boolean, nullable=False, default=False, server_default=false())
    active = Column(Boolean, nullable=False, default=True, server_default=false())
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index(
            "ux_trello_column_mappings_inbound_list",
            "tenant_id",
            "board_mapping_id",
            "trello_list_id",
            unique=True,
            sqlite_where=text("inbound_enabled AND active"),
            postgresql_where=text("inbound_enabled AND active"),
        ),
        Index(
            "ux_trello_column_mappings_default_outbound",
            "tenant_id",
            "board_mapping_id",
            "local_column_id",
            unique=True,
            sqlite_where=text("default_outbound AND active"),
            postgresql_where=text("default_outbound AND active"),
        ),
    )


class TrelloWebhookRegistration(Base):
    """Shared webhook registry. No tokens or task content."""

    __tablename__ = "trello_webhook_registrations"

    id = Column(Uuid(as_uuid=True), primary_key=True)
    tenant_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    connection_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    board_mapping_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    trello_board_id = Column(String(64), nullable=False)
    trello_webhook_id = Column(String(64))
    callback_url = Column(String(300), nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index(
            "ux_trello_webhook_registrations_mapping",
            "board_mapping_id",
            unique=True,
            sqlite_where=text("status <> 'disconnected'"),
            postgresql_where=text("status <> 'disconnected'"),
        ),
    )


class TrelloSyncOutbox(Base):
    __tablename__ = "trello_sync_outbox"

    id = Column(Integer, primary_key=True)
    board_mapping_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    task_id = Column(Integer, nullable=False, index=True)
    event_type = Column(String(32), nullable=False)
    local_version = Column(Integer, nullable=False, default=1)
    mapping_revision = Column(Integer, nullable=False, default=1)
    origin = Column(String(16), nullable=False, default="local")
    correlation_id = Column(String(32))
    payload = Column(JSON, nullable=False, default=dict)
    status = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt = Column(DateTime, nullable=False, default=_utcnow)
    claim_token = Column(String(32))
    lease_expires_at = Column(DateTime)
    last_error = Column(String(180))
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index("ix_trello_sync_outbox_claim", "status", "next_attempt", "id"),
        Index("ix_trello_sync_outbox_task", "board_mapping_id", "task_id", "status"),
    )


class TrelloSyncInbox(Base):
    __tablename__ = "trello_sync_inbox"

    id = Column(Integer, primary_key=True)
    registration_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    action_id = Column(String(64), nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    status = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt = Column(DateTime, nullable=False, default=_utcnow)
    claim_token = Column(String(32))
    lease_expires_at = Column(DateTime)
    last_error = Column(String(180))
    received_at = Column(DateTime, nullable=False, default=_utcnow)
    processed_at = Column(DateTime)

    __table_args__ = (
        UniqueConstraint("tenant_id", "registration_id", "action_id", name="ux_trello_sync_inbox_action"),
        Index("ix_trello_sync_inbox_claim", "status", "next_attempt", "id"),
    )


class TrelloTaskMapping(Base):
    """Persistent task-to-card mapping, including the actual external list."""

    __tablename__ = "trello_task_mappings"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    board_mapping_id = Column(Uuid(as_uuid=True), ForeignKey("trello_board_mappings.id"), nullable=False, index=True)
    task_id = Column(Integer, nullable=False, index=True)
    trello_card_id = Column(String(64))
    trello_list_id = Column(String(64))
    local_version = Column(Integer, nullable=False, default=1)
    external_version_hint = Column(String(64))
    snapshot = Column(JSON, nullable=False, default=dict)
    preserved_member_ids = Column(JSON, nullable=False, default=list)
    status = Column(String(24), nullable=False, default="linked")
    operation_id = Column(String(32))
    last_synced_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index(
            "ux_trello_task_mappings_task",
            "tenant_id",
            "board_mapping_id",
            "task_id",
            unique=True,
        ),
        Index(
            "ux_trello_task_mappings_card",
            "tenant_id",
            "board_mapping_id",
            "trello_card_id",
            unique=True,
            sqlite_where=text("trello_card_id IS NOT NULL"),
            postgresql_where=text("trello_card_id IS NOT NULL"),
        ),
        Index("ix_trello_task_mappings_status", "board_mapping_id", "status"),
    )


class TrelloSyncConflict(Base):
    __tablename__ = "trello_sync_conflicts"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    board_mapping_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    task_mapping_id = Column(Uuid(as_uuid=True), ForeignKey("trello_task_mappings.id"), nullable=False, index=True)
    field = Column(String(32), nullable=False)
    baseline = Column(JSON)
    local_value = Column(JSON)
    external_value = Column(JSON)
    local_version = Column(Integer)
    external_version_hint = Column(String(64))
    status = Column(String(16), nullable=False, default="open")
    resolution = Column(String(16))
    resolver = Column(Integer)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    resolved_at = Column(DateTime)

    __table_args__ = (
        Index(
            "ux_trello_sync_conflicts_open_field",
            "tenant_id",
            "task_mapping_id",
            "field",
            unique=True,
            sqlite_where=text("status = 'open'"),
            postgresql_where=text("status = 'open'"),
        ),
    )


class TrelloMemberMapping(Base):
    """Confirmed Flocki person to Trello member mapping. Names are never applied automatically."""

    __tablename__ = "trello_member_mappings"

    id = Column(Integer, primary_key=True)
    board_mapping_id = Column(Uuid(as_uuid=True), ForeignKey("trello_board_mappings.id"), nullable=False, index=True)
    person_id = Column(Integer, nullable=False)
    trello_member_id = Column(String(64), nullable=False)
    confirmed_by = Column(Integer)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index("ux_trello_member_mappings_person", "tenant_id", "board_mapping_id", "person_id", unique=True),
        Index("ux_trello_member_mappings_member", "tenant_id", "board_mapping_id", "trello_member_id", unique=True),
    )


class TrelloSyncRun(Base):
    """Resumable preview, import, and reconciliation job with pollable progress."""

    __tablename__ = "trello_sync_runs"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    board_mapping_id = Column(Uuid(as_uuid=True), ForeignKey("trello_board_mappings.id"), nullable=False, index=True)
    kind = Column(String(32), nullable=False)
    mode = Column(String(16))
    status = Column(String(16), nullable=False, default="pending")
    mapping_revision = Column(Integer, nullable=False, default=1)
    claim_token = Column(String(32))
    lease_expires_at = Column(DateTime)
    preview_fingerprint = Column(String(64))
    decisions = Column(JSON, nullable=False, default=dict)
    preview = Column(JSON, nullable=False, default=dict)
    checkpoint = Column(JSON, nullable=False, default=dict)
    progress = Column(JSON, nullable=False, default=dict)
    last_error = Column(String(180))
    created_by = Column(Integer)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index("ix_trello_sync_runs_mapping_status", "board_mapping_id", "status", "id"),
    )


class TrelloSyncAudit(Base):
    """Sanitised operation history. IDs only; no credentials or task content."""

    __tablename__ = "trello_sync_audit"

    id = Column(Integer, primary_key=True)
    board_mapping_id = Column(Uuid(as_uuid=True), index=True)
    connection_id = Column(Uuid(as_uuid=True), index=True)
    kind = Column(String(32), nullable=False)
    status = Column(String(16), nullable=False, default="done")
    actor_id = Column(Integer)
    job_id = Column(Uuid(as_uuid=True))
    conflict_id = Column(Uuid(as_uuid=True))
    task_id = Column(Integer)
    trello_card_id = Column(String(64))
    detail = Column(String(180))
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        Index("ix_trello_sync_audit_mapping_created", "board_mapping_id", "created_at", "id"),
    )


class TrelloCommentMapping(Base):
    """Append-only comment mapping. Edits and deletes stay independent."""

    __tablename__ = "trello_comment_mappings"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    board_mapping_id = Column(Uuid(as_uuid=True), nullable=False, index=True)
    task_mapping_id = Column(Uuid(as_uuid=True), ForeignKey("trello_task_mappings.id"), nullable=False, index=True)
    local_comment_id = Column(Integer, nullable=False)
    trello_action_id = Column(String(64))
    status = Column(String(24), nullable=False, default="linked")
    operation_id = Column(String(32))
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index("ux_trello_comment_mappings_local", "tenant_id", "board_mapping_id", "local_comment_id", unique=True),
        Index(
            "ux_trello_comment_mappings_action",
            "tenant_id",
            "board_mapping_id",
            "trello_action_id",
            unique=True,
            sqlite_where=text("trello_action_id IS NOT NULL"),
            postgresql_where=text("trello_action_id IS NOT NULL"),
        ),
    )
