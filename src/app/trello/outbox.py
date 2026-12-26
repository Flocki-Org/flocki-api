"""Transactional task-sync outbox. Separate from notification, Slack, and Telegram queues."""
from __future__ import annotations

from contextvars import ContextVar

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, aliased

from src.app.domain_events.outbox import new_correlation_id
from src.app.ministry_tasks.models import TaskCard
from src.app.trello.models import TrelloBoardMapping, TrelloConnection, TrelloSyncOutbox

OUTBOUND_EVENTS = frozenset({
    "TASK_CREATED",
    "TASK_UPDATED",
    "TASK_MOVED",
    "TASK_REORDERED",
    "TASK_ASSIGNEES_CHANGED",
    "TASK_COMMENT_ADDED",
})
COALESCE_EVENTS = frozenset({
    "TASK_UPDATED",
    "TASK_MOVED",
    "TASK_REORDERED",
    "TASK_ASSIGNEES_CHANGED",
})
SNAPSHOT_EVENTS = COALESCE_EVENTS | {"TASK_CREATED"}
LIVE_CONNECTIONS = frozenset({"connected", "degraded", "paused", "reauthorisation_required"})
OPEN_MAPPINGS = frozenset({"draft", "importing", "active", "paused"})
_ORIGIN = ContextVar("trello_sync_origin", default="local")
_NOTIFY = ContextVar("trello_sync_notify", default=True)


def superseded_snapshot(mapping_revision: int):
    """A later successful snapshot covers older task-state writes, never comments."""
    newer = aliased(TrelloSyncOutbox)
    return and_(
        TrelloSyncOutbox.event_type.in_(SNAPSHOT_EVENTS),
        or_(TrelloSyncOutbox.last_error.is_(None), TrelloSyncOutbox.last_error != "uncertain_create"),
        select(newer.id).where(
            newer.tenant_id == TrelloSyncOutbox.tenant_id,
            newer.board_mapping_id == TrelloSyncOutbox.board_mapping_id,
            newer.task_id == TrelloSyncOutbox.task_id,
            newer.id > TrelloSyncOutbox.id,
            newer.local_version >= TrelloSyncOutbox.local_version,
            newer.mapping_revision == mapping_revision,
            newer.event_type.in_(SNAPSHOT_EVENTS),
            newer.status == "done",
        ).exists(),
    )


def current_origin() -> str:
    return _ORIGIN.get()


def suppress_enqueue():
    return _ORIGIN.set("inbound")


def restore_origin(token) -> None:
    _ORIGIN.reset(token)


def notifications_enabled() -> bool:
    return _NOTIFY.get()


def suppress_notifications():
    return _NOTIFY.set(False)


def restore_notifications(token) -> None:
    _NOTIFY.reset(token)


def _mapping_for_ministry(db: Session, ministry_id: int) -> TrelloBoardMapping | None:
    return db.scalar(select(TrelloBoardMapping).where(
        TrelloBoardMapping.ministry_id == ministry_id,
        TrelloBoardMapping.status.in_(OPEN_MAPPINGS),
    ))


def enqueue_task_event(db: Session, card: TaskCard, event_type: str, *, extra: dict | None = None) -> TrelloSyncOutbox | None:
    """Record an outgoing event in the same transaction as the local task change."""
    if event_type not in OUTBOUND_EVENTS or current_origin() != "local":
        return None
    mapping = _mapping_for_ministry(db, card.ministry_id)
    if mapping is None or mapping.direction == "import_only":
        return None
    connection = db.get(TrelloConnection, mapping.connection_id)
    if connection is None or connection.status not in LIVE_CONNECTIONS:
        return None
    payload = {
        "task_id": card.id,
        "ministry_id": card.ministry_id,
        "column_id": card.column_id,
        "version": card.version,
        **(extra or {}),
    }
    if event_type in COALESCE_EVENTS:
        existing = db.scalar(select(TrelloSyncOutbox).where(
            TrelloSyncOutbox.board_mapping_id == mapping.id,
            TrelloSyncOutbox.task_id == card.id,
            TrelloSyncOutbox.status == "pending",
            TrelloSyncOutbox.claim_token.is_(None),
            TrelloSyncOutbox.event_type.in_(COALESCE_EVENTS),
            TrelloSyncOutbox.origin == "local",
        ).order_by(TrelloSyncOutbox.id))
        if existing is not None:
            existing.event_type = event_type if event_type != "TASK_UPDATED" or existing.event_type == "TASK_UPDATED" else existing.event_type
            if event_type == "TASK_MOVED":
                existing.event_type = "TASK_MOVED"
            existing.local_version = card.version
            existing.mapping_revision = mapping.mapping_revision
            existing.payload = payload
            return existing
    row = TrelloSyncOutbox(
        board_mapping_id=mapping.id,
        task_id=card.id,
        event_type=event_type,
        local_version=card.version,
        mapping_revision=mapping.mapping_revision,
        origin="local",
        correlation_id=new_correlation_id(),
        payload=payload,
        status="pending",
    )
    db.add(row)
    return row
