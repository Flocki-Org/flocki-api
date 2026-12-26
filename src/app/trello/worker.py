"""Claim and revalidate task-sync jobs. Phase 3 does not apply sync writes."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from src.app.database import SessionLocal
from src.app.domain_events import outbox as leases
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.tenancy.session import bind_registry_session, bind_request_session
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloConnection,
    TrelloSyncInbox,
    TrelloSyncOutbox,
    TrelloWebhookRegistration,
)

log = logging.getLogger(__name__)
POLL_SECONDS = 5
BATCH = 20
SYNC_HOLD = "sync_not_enabled"


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _claimable(model, at):
    return (
        model.status.in_(("pending", "held")),
        model.next_attempt <= at,
        or_(model.lease_expires_at.is_(None), model.lease_expires_at <= at),
    )


def _task_busy(db: Session, row: TrelloSyncOutbox, at) -> bool:
    other = db.scalar(select(TrelloSyncOutbox.id).where(
        TrelloSyncOutbox.board_mapping_id == row.board_mapping_id,
        TrelloSyncOutbox.task_id == row.task_id,
        TrelloSyncOutbox.id != row.id,
        TrelloSyncOutbox.claim_token.is_not(None),
        TrelloSyncOutbox.lease_expires_at.is_not(None),
        TrelloSyncOutbox.lease_expires_at > at,
    ).limit(1))
    return other is not None


def claim_outbox(db: Session, at=None) -> TrelloSyncOutbox | None:
    at = at or _now()
    query = select(TrelloSyncOutbox).where(*_claimable(TrelloSyncOutbox, at)).order_by(
        TrelloSyncOutbox.next_attempt, TrelloSyncOutbox.id,
    ).limit(1)
    if db.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    row = db.scalar(query)
    if row is None:
        return None
    if _task_busy(db, row, at):
        db.rollback()
        return None
    leases.stamp_claim(row, at)
    row.status = "pending"
    row.attempts += 1
    db.commit()
    return row


def claim_inbox(db: Session, at=None) -> TrelloSyncInbox | None:
    at = at or _now()
    query = select(TrelloSyncInbox).where(*_claimable(TrelloSyncInbox, at)).order_by(
        TrelloSyncInbox.next_attempt, TrelloSyncInbox.id,
    ).limit(1)
    if db.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    row = db.scalar(query)
    if row is None:
        return None
    leases.stamp_claim(row, at)
    row.status = "pending"
    row.attempts += 1
    db.commit()
    return row


def _hold(row, at, reason: str) -> None:
    leases.clear_claim(row)
    row.status = "held"
    row.last_error = reason
    row.next_attempt = at + timedelta(seconds=leases.retry_delay(row.attempts, jitter=False))
    if hasattr(row, "updated_at"):
        row.updated_at = at


def _finish(row, at, status: str, error: str | None = None) -> None:
    leases.clear_claim(row)
    row.status = status
    row.last_error = error
    if hasattr(row, "processed_at"):
        row.processed_at = at
    if hasattr(row, "updated_at"):
        row.updated_at = at


def revalidate_outbox(db: Session, row: TrelloSyncOutbox, at=None) -> str:
    at = at or _now()
    mapping = db.get(TrelloBoardMapping, row.board_mapping_id)
    if mapping is None or mapping.status == "unlinked":
        _finish(row, at, "cancelled", "mapping unlinked")
        return "cancelled"
    connection = db.get(TrelloConnection, mapping.connection_id)
    if connection is None or connection.status in {"disconnected", "reauthorisation_required"}:
        _finish(row, at, "cancelled", "connection unavailable")
        return "cancelled"
    if mapping.direction == "import_only":
        _finish(row, at, "cancelled", "import only")
        return "cancelled"
    if mapping.status == "paused" or connection.status == "paused":
        _hold(row, at, "paused")
        return "held"
    if row.mapping_revision != mapping.mapping_revision:
        row.mapping_revision = mapping.mapping_revision
    # Phase 3 holds ready jobs until sync writes are enabled. Holding is not a
    # delivery failure, so it must not consume the retry budget or dead-letter.
    _hold(row, at, SYNC_HOLD)
    return "held"


def revalidate_inbox(db: Session, row: TrelloSyncInbox, at=None) -> str:
    at = at or _now()
    registration = db.get(TrelloWebhookRegistration, row.registration_id)
    if registration is None or registration.status == "disconnected":
        _finish(row, at, "ignored", "registration disconnected")
        return "ignored"
    mapping = db.get(TrelloBoardMapping, registration.board_mapping_id)
    if mapping is None or mapping.status == "unlinked":
        _finish(row, at, "ignored", "mapping unlinked")
        return "ignored"
    connection = db.get(TrelloConnection, mapping.connection_id)
    if connection is None or connection.status in {"disconnected", "reauthorisation_required"}:
        _finish(row, at, "ignored", "connection unavailable")
        return "ignored"
    if mapping.direction == "export_only":
        _finish(row, at, "ignored", "export only")
        return "ignored"
    if mapping.status == "paused" or connection.status == "paused":
        _hold(row, at, "paused")
        return "held"
    _hold(row, at, SYNC_HOLD)
    return "held"


def process_outbox_one(db: Session, at=None) -> str | None:
    row = claim_outbox(db, at)
    if row is None:
        return None
    row = db.get(TrelloSyncOutbox, row.id)
    result = revalidate_outbox(db, row, at)
    db.commit()
    return result


def process_inbox_one(db: Session, at=None) -> str | None:
    row = claim_inbox(db, at)
    if row is None:
        return None
    row = db.get(TrelloSyncInbox, row.id)
    result = revalidate_inbox(db, row, at)
    db.commit()
    return result


def process_pending(db: Session, limit: int = BATCH) -> int:
    processed = 0
    for _ in range(limit):
        if process_inbox_one(db) is None and process_outbox_one(db) is None:
            break
        processed += 1
    return processed


def queue_snapshot(db: Session) -> dict:
    at = _now()
    outbox_pending = db.scalar(select(TrelloSyncOutbox.id).where(TrelloSyncOutbox.status.in_(("pending", "held"))).limit(1))
    inbox_pending = db.scalar(select(TrelloSyncInbox.id).where(TrelloSyncInbox.status.in_(("pending", "held"))).limit(1))
    oldest_outbox = db.scalar(select(TrelloSyncOutbox.created_at).where(
        TrelloSyncOutbox.status.in_(("pending", "held")),
    ).order_by(TrelloSyncOutbox.created_at))
    oldest_inbox = db.scalar(select(TrelloSyncInbox.received_at).where(
        TrelloSyncInbox.status.in_(("pending", "held")),
    ).order_by(TrelloSyncInbox.received_at))
    return {
        "outbox_pending": len(list(db.scalars(select(TrelloSyncOutbox.id).where(TrelloSyncOutbox.status.in_(("pending", "held")))))),
        "inbox_pending": len(list(db.scalars(select(TrelloSyncInbox.id).where(TrelloSyncInbox.status.in_(("pending", "held")))))),
        "outbox_dead": len(list(db.scalars(select(TrelloSyncOutbox.id).where(TrelloSyncOutbox.status == "dead")))),
        "inbox_dead": len(list(db.scalars(select(TrelloSyncInbox.id).where(TrelloSyncInbox.status == "dead")))),
        "oldest_outbox_age_seconds": int((at - oldest_outbox).total_seconds()) if oldest_outbox else 0,
        "oldest_inbox_age_seconds": int((at - oldest_inbox).total_seconds()) if oldest_inbox else 0,
        "has_pending": bool(outbox_pending or inbox_pending),
        "counters": leases.snapshot(),
    }


def list_sync_tenants():
    db = SessionLocal()
    try:
        bind_registry_session(db)
        rows = db.execute(select(Tenant.id, Tenant.slug, Tenant.status, Tenant.is_demo).where(
            Tenant.status == "active", Tenant.is_demo.is_(False),
        )).all()
        return [TenantContext(id=row.id, slug=row.slug, status=row.status, is_demo=row.is_demo) for row in rows]
    finally:
        db.close()


def _process_tenant(tenant) -> None:
    with tenant_context(tenant):
        db = SessionLocal()
        try:
            bind_request_session(db)
            process_pending(db)
        finally:
            db.close()


async def run(stop: asyncio.Event):
    while not stop.is_set():
        try:
            tenants = leases.rotate_tenants(await asyncio.to_thread(list_sync_tenants))
            for tenant in tenants:
                if stop.is_set():
                    break
                await asyncio.to_thread(_process_tenant, tenant)
        except Exception:
            log.warning("Trello task-sync worker failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except asyncio.TimeoutError:
            continue
