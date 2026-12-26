"""Sanitised Trello sync audit history."""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from src.app.trello.mapping import _mapping
from src.app.trello.models import TrelloSyncAudit
from src.app.trello.service import _reject_demo

RETENTION = timedelta(days=90)
SAFE_DETAIL = 180
log = logging.getLogger(__name__)


def log_ids(event: str, **ids) -> None:
    parts = " ".join(f"{key}={value}" for key, value in ids.items() if value is not None)
    log.info("trello_sync event=%s %s", event, parts)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _safe(value) -> str | None:
    if value is None:
        return None
    text = str(value)
    lowered = text.lower()
    if any(token in lowered for token in ("token", "secret", "bearer ", "authorization")):
        return "redacted"
    return text[:SAFE_DETAIL]


def record(db: Session, *, kind: str, status: str = "done", mapping_id=None, connection_id=None,
           actor_id=None, job_id=None, conflict_id=None, task_id=None, card_id=None, detail=None) -> TrelloSyncAudit:
    prune(db)
    row = TrelloSyncAudit(
        board_mapping_id=mapping_id,
        connection_id=connection_id,
        kind=kind,
        status=status,
        actor_id=actor_id,
        job_id=job_id,
        conflict_id=conflict_id,
        task_id=task_id,
        trello_card_id=card_id,
        detail=_safe(detail),
    )
    db.add(row)
    return row


def prune(db: Session, at=None) -> int:
    cutoff = (at or _now()) - RETENTION
    result = db.execute(delete(TrelloSyncAudit).where(TrelloSyncAudit.created_at < cutoff))
    return result.rowcount or 0


def public_event(row: TrelloSyncAudit) -> dict:
    return {
        "id": row.id,
        "mapping_id": str(row.board_mapping_id) if row.board_mapping_id else None,
        "connection_id": str(row.connection_id) if row.connection_id else None,
        "kind": row.kind,
        "status": row.status,
        "actor_id": row.actor_id,
        "job_id": str(row.job_id) if row.job_id else None,
        "conflict_id": str(row.conflict_id) if row.conflict_id else None,
        "task_id": row.task_id,
        "trello_card_id": row.trello_card_id,
        "detail": row.detail,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def list_history(db: Session, mapping_id, *, limit: int = 100) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id)
    rows = list(db.scalars(select(TrelloSyncAudit).where(
        TrelloSyncAudit.board_mapping_id == mapping.id,
    ).order_by(TrelloSyncAudit.created_at.desc(), TrelloSyncAudit.id.desc()).limit(max(1, min(limit, 200)))))
    return {"items": [public_event(row) for row in rows]}
