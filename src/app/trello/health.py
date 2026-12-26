"""Operational health, metrics, and job retry for Trello task sync."""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.app.domain_events import outbox as leases
from src.app.trello.audit import log_ids, record
from src.app.trello.mapping import _mapping
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloCommentMapping,
    TrelloConnection,
    TrelloSyncConflict,
    TrelloSyncInbox,
    TrelloSyncOutbox,
    TrelloSyncRun,
    TrelloTaskMapping,
    TrelloWebhookRegistration,
)
from src.app.trello.service import _reject_demo, public_connection
from src.app.trello.worker import queue_snapshot

def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value):
    return value.isoformat() if value else None


def health_snapshot(db: Session) -> dict:
    _reject_demo()
    queue = queue_snapshot(db)
    connections = [
        public_connection(row, manage=True)
        for row in db.scalars(select(TrelloConnection).order_by(TrelloConnection.created_at.desc()))
    ]
    boards = []
    for mapping in db.scalars(select(TrelloBoardMapping).where(
        TrelloBoardMapping.status != "unlinked",
    ).order_by(TrelloBoardMapping.created_at.desc())):
        webhook = db.scalar(select(TrelloWebhookRegistration).where(
            TrelloWebhookRegistration.board_mapping_id == mapping.id,
            TrelloWebhookRegistration.status != "disconnected",
        ))
        last_sync = mapping.last_incremental_at or mapping.last_full_at
        boards.append({
            "id": str(mapping.id),
            "connection_id": str(mapping.connection_id),
            "ministry_id": mapping.ministry_id,
            "trello_board_id": mapping.trello_board_id,
            "status": mapping.status,
            "direction": mapping.direction,
            "last_sync": _iso(last_sync),
            "last_incremental_at": _iso(mapping.last_incremental_at),
            "last_full_at": _iso(mapping.last_full_at),
            "conflict_count": db.scalar(select(func.count()).select_from(TrelloSyncConflict).where(
                TrelloSyncConflict.board_mapping_id == mapping.id,
                TrelloSyncConflict.status == "open",
            )) or 0,
            "synced_task_count": db.scalar(select(func.count()).select_from(TrelloTaskMapping).where(
                TrelloTaskMapping.board_mapping_id == mapping.id,
                TrelloTaskMapping.trello_card_id.is_not(None),
            )) or 0,
            "webhook_status": webhook.status if webhook is not None else "disconnected",
            "paused": mapping.status == "paused",
            "can_pause": mapping.status == "active",
            "can_resume": mapping.status == "paused",
            "can_reconcile": mapping.status == "active",
        })
    counters = dict(leases.snapshot())
    metrics = {
        **queue,
        "open_conflicts": db.scalar(select(func.count()).select_from(TrelloSyncConflict).where(
            TrelloSyncConflict.status == "open",
        )) or 0,
        "uncertain_creates": (
            (db.scalar(select(func.count()).select_from(TrelloTaskMapping).where(
                TrelloTaskMapping.status == "uncertain_create",
            )) or 0)
            + (db.scalar(select(func.count()).select_from(TrelloCommentMapping).where(
                TrelloCommentMapping.status == "uncertain_create",
            )) or 0)
        ),
        "failed_runs": db.scalar(select(func.count()).select_from(TrelloSyncRun).where(
            TrelloSyncRun.status.in_(("pending", "running")),
            TrelloSyncRun.last_error.is_not(None),
        )) or 0,
        "signature_failures": counters.get("trello_signature_failures", 0),
        "refresh_failures": counters.get("trello_refresh_failures", 0),
        "provider_errors": counters.get("trello_provider_errors", 0),
        "rate_limits": counters.get("trello_rate_limits", 0),
        "reconciliation_missing": counters.get("trello_reconciliation_missing", 0),
    }
    retryable = []
    for row in db.scalars(select(TrelloSyncRun).where(
        TrelloSyncRun.status.in_(("pending", "running")),
        TrelloSyncRun.last_error.is_not(None),
    ).order_by(TrelloSyncRun.updated_at.desc()).limit(50)):
        retryable.append({"id": str(row.id), "kind": row.kind, "status": row.status, "last_error": row.last_error})
    for row in db.scalars(select(TrelloSyncOutbox).where(TrelloSyncOutbox.status.in_(("dead", "held"))).limit(50)):
        retryable.append({
            "id": str(row.id), "kind": "outbox", "status": row.status, "last_error": row.last_error,
            "mapping_id": str(row.board_mapping_id), "task_id": row.task_id,
        })
    for row in db.scalars(select(TrelloSyncInbox).where(TrelloSyncInbox.status.in_(("dead", "held"))).limit(50)):
        retryable.append({
            "id": str(row.id), "kind": "inbox", "status": row.status, "last_error": row.last_error,
        })
    return {
        "connections": connections,
        "boards": boards,
        "metrics": metrics,
        "retryable": retryable,
        "actions": {
            "pause": True,
            "resume": True,
            "reconnect": True,
            "disconnect": True,
            "reconcile": True,
        },
    }


def retry_job(db: Session, actor, job_id: str) -> dict:
    _reject_demo()
    at = _now()
    run = None
    try:
        ident = UUID(str(job_id))
        run = db.get(TrelloSyncRun, ident)
    except (TypeError, ValueError):
        ident = None
    if run is not None:
        if run.status == "running" and run.lease_expires_at and run.lease_expires_at > at:
            raise HTTPException(409, "This job is already running")
        if run.status == "done":
            raise HTTPException(409, "This job has already finished")
        run.status = "pending"
        run.claim_token = None
        run.lease_expires_at = None
        run.updated_at = at
        record(db, kind="job_retry", mapping_id=run.board_mapping_id, actor_id=getattr(actor, "id", None),
               job_id=run.id, detail=run.kind)
        db.commit()
        log_ids("job_retry", mapping_id=run.board_mapping_id, job_id=run.id, kind=run.kind)
        from src.app.trello.initial import public_run
        return public_run(run)
    if str(job_id).isdigit():
        numeric = int(job_id)
        outbox = db.get(TrelloSyncOutbox, numeric)
        if outbox is not None:
            return _retry_queue_row(db, actor, outbox, "outbox", at)
        inbox = db.get(TrelloSyncInbox, numeric)
        if inbox is not None:
            return _retry_queue_row(db, actor, inbox, "inbox", at)
    raise HTTPException(404, "Sync job unavailable")


def _retry_queue_row(db, actor, row, kind: str, at) -> dict:
    if row.last_error == "uncertain_create":
        raise HTTPException(409, "Uncertain creates stay paused for manual resolution")
    mapping_id = getattr(row, "board_mapping_id", None)
    if kind == "inbox":
        registration = db.get(TrelloWebhookRegistration, row.registration_id)
        mapping_id = registration.board_mapping_id if registration is not None else None
        if mapping_id is not None:
            _mapping(db, mapping_id)
    elif mapping_id is not None:
        _mapping(db, mapping_id)
    if row.status not in {"dead", "held", "pending"}:
        raise HTTPException(409, "This job cannot be retried")
    row.status = "pending"
    row.next_attempt = at
    row.lease_expires_at = None
    row.claim_token = None
    if hasattr(row, "updated_at"):
        row.updated_at = at
    record(db, kind="job_retry", mapping_id=mapping_id, actor_id=getattr(actor, "id", None),
           task_id=getattr(row, "task_id", None), detail=kind)
    db.commit()
    log_ids("job_retry", mapping_id=mapping_id, job_id=row.id, kind=kind)
    return {"id": str(row.id), "kind": kind, "status": row.status}
