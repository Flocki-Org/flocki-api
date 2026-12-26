"""Claim, revalidate, and apply task-sync jobs."""
from __future__ import annotations

import asyncio
import logging
import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from src.app.database import SessionLocal
from src.app.domain_events import outbox as leases
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.tenancy.session import bind_registry_session, bind_request_session
from src.app.domain_events.outbox import count
from src.app.trello.audit import log_ids
from src.app.trello.initial import claim_run, enqueue_due_reconcile, process_run
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloCommentMapping,
    TrelloConnection,
    TrelloSyncInbox,
    TrelloSyncOutbox,
    TrelloTaskMapping,
    TrelloWebhookRegistration,
)
from src.app.trello.outbox import SNAPSHOT_EVENTS, superseded_snapshot
from src.app.trello.sync import apply_inbox, apply_outbox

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
    if connection is None or connection.status == "disconnected":
        _finish(row, at, "cancelled", "connection unavailable")
        return "cancelled"
    if connection.status == "reauthorisation_required":
        _hold(row, at, "reauthorisation_required")
        return "held"
    if mapping.direction == "import_only":
        _finish(row, at, "cancelled", "import only")
        return "cancelled"
    if mapping.status == "paused" or connection.status == "paused":
        _hold(row, at, "paused")
        return "held"
    if mapping.status != "active":
        _hold(row, at, "not_active")
        return "held"
    if db.scalar(select(TrelloSyncOutbox.id).where(
        TrelloSyncOutbox.id == row.id,
        superseded_snapshot(mapping.mapping_revision),
    )) is not None:
        _finish(row, at, "skipped", "superseded")
        return "skipped"
    if row.mapping_revision != mapping.mapping_revision:
        row.mapping_revision = mapping.mapping_revision
    return "ready"


def _finish_superseded_snapshots(db: Session, row: TrelloSyncOutbox, at) -> None:
    if row.event_type not in SNAPSHOT_EVENTS or row.status != "done":
        return
    db.flush()
    query = select(TrelloSyncOutbox).where(
        TrelloSyncOutbox.board_mapping_id == row.board_mapping_id,
        TrelloSyncOutbox.task_id == row.task_id,
        TrelloSyncOutbox.status.in_(("pending", "held", "dead")),
        TrelloSyncOutbox.claim_token.is_(None),
        superseded_snapshot(row.mapping_revision),
    )
    if db.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    for obsolete in db.scalars(query):
        _finish(obsolete, at, "skipped", "superseded")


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
    if connection is None or connection.status == "disconnected":
        _finish(row, at, "ignored", "connection unavailable")
        return "ignored"
    if connection.status == "reauthorisation_required":
        _hold(row, at, "reauthorisation_required")
        return "held"
    if mapping.direction == "export_only":
        _finish(row, at, "ignored", "export only")
        return "ignored"
    if mapping.status == "paused" or connection.status == "paused":
        _hold(row, at, "paused")
        return "held"
    if mapping.status != "active":
        _hold(row, at, "importing" if mapping.status == "importing" else "not_active")
        return "held"
    return "ready"


def _retry_or_dead(row, at, error: str) -> str:
    if row.attempts >= leases.MAX_ATTEMPTS:
        _finish(row, at, "dead", error)
        count("trello_dead_letters")
        log_ids("dead_letter", job_id=getattr(row, "id", None), error=error)
        return "dead"
    leases.clear_claim(row)
    row.status = "pending"
    row.last_error = error
    row.next_attempt = at + timedelta(seconds=leases.retry_delay(row.attempts, jitter=False))
    if hasattr(row, "updated_at"):
        row.updated_at = at
    return "pending"


def process_outbox_one(db: Session, at=None) -> str | None:
    row = claim_outbox(db, at)
    if row is None:
        return None
    row = db.get(TrelloSyncOutbox, row.id)
    result = revalidate_outbox(db, row, at)
    if result != "ready":
        db.commit()
        return result
    try:
        applied = apply_outbox(db, row, at)
    except Exception as exc:
        db.rollback()
        row = db.get(TrelloSyncOutbox, row.id)
        result = _retry_or_dead(row, at or _now(), type(exc).__name__)
        db.commit()
        return result
    row = db.get(TrelloSyncOutbox, row.id)
    if applied == "held":
        mapping_row = db.scalar(select(TrelloTaskMapping).where(
            TrelloTaskMapping.board_mapping_id == row.board_mapping_id,
            TrelloTaskMapping.task_id == row.task_id,
        ))
        comment_row = None
        if mapping_row is not None:
            comment_row = db.scalar(select(TrelloCommentMapping).where(
                TrelloCommentMapping.task_mapping_id == mapping_row.id,
                TrelloCommentMapping.status == "uncertain_create",
            ).limit(1))
        reason = "uncertain_create" if (
            (mapping_row is not None and mapping_row.status == "uncertain_create") or comment_row is not None
        ) else "outside_scope" if mapping_row is not None and mapping_row.status == "outside_scope" else "conflict"
        _hold(row, at or _now(), reason)
        db.commit()
        return "held"
    _finish(row, at or _now(), "done" if applied == "done" else applied)
    _finish_superseded_snapshots(db, row, at or _now())
    db.commit()
    log_ids("outbox", mapping_id=row.board_mapping_id, task_id=row.task_id, job_id=row.id, result=applied)
    return applied


def process_inbox_one(db: Session, at=None) -> str | None:
    row = claim_inbox(db, at)
    if row is None:
        return None
    row = db.get(TrelloSyncInbox, row.id)
    result = revalidate_inbox(db, row, at)
    if result != "ready":
        db.commit()
        return result
    registration = db.get(TrelloWebhookRegistration, row.registration_id)
    mapping = db.get(TrelloBoardMapping, registration.board_mapping_id) if registration is not None else None
    try:
        applied = apply_inbox(db, row, mapping, at) if mapping is not None else "ignored"
    except Exception as exc:
        db.rollback()
        row = db.get(TrelloSyncInbox, row.id)
        result = _retry_or_dead(row, at or _now(), type(exc).__name__)
        db.commit()
        return result
    row = db.get(TrelloSyncInbox, row.id)
    if applied == "held":
        _hold(row, at or _now(), "conflict")
        db.commit()
        return "held"
    _finish(row, at or _now(), "done" if applied == "done" else applied)
    db.commit()
    log_ids("inbox", job_id=row.id, registration_id=row.registration_id, result=applied)
    return applied


def process_run_one(db: Session, at=None) -> str | None:
    row = claim_run(db, at)
    if row is None:
        return None
    return process_run(db, row, at)


def process_pending(db: Session, limit: int = BATCH) -> int:
    processed = 0
    enqueue_due_reconcile(db)
    for _ in range(limit):
        if process_run_one(db) is None and process_inbox_one(db) is None and process_outbox_one(db) is None:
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
            engine = db.get_bind()
            # Session-level advisory lock on a dedicated connection serialises all
            # three worker queues for this tenant across API replicas. The worker's
            # ORM transactions still commit independently; a crashed connection
            # automatically releases the lock.
            if engine.dialect.name == "postgresql":
                key = int.from_bytes(hashlib.sha256(f"trello-worker:{tenant.id}".encode()).digest()[:8], "big", signed=True)
                with engine.connect() as lock_conn:
                    locked = lock_conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
                    lock_conn.commit()
                    if not locked:
                        return
                    try:
                        bind_request_session(db)
                        process_pending(db)
                    finally:
                        db.close()
                        try:
                            lock_conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                            lock_conn.commit()
                        except Exception:
                            lock_conn.invalidate()
                            raise
            else:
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
