"""Trello status for native ministry task payloads. Tokens are never included."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.ministry_tasks.models import TaskCard
from src.app.tenancy.context import current_tenant
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloColumnMapping,
    TrelloConnection,
    TrelloSyncConflict,
    TrelloSyncOutbox,
    TrelloTaskMapping,
)
from src.app.trello.sync import default_outbound_list, scope_allows
from src.app.trello.outbox import superseded_snapshot

LIVE_CONNECTIONS = frozenset({"connected", "degraded", "paused"})
OPEN_MAPPINGS = frozenset({"draft", "importing", "active", "paused"})
PENDING_OUTBOX = frozenset({"pending", "held"})
FAILED_LINKS = frozenset({"uncertain_create"})
CARD_URL = "https://trello.com/c/"


def _live_mapping(db: Session, ministry_id: int):
    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        return None, None, []
    mapping = db.scalar(select(TrelloBoardMapping).where(
        TrelloBoardMapping.ministry_id == ministry_id,
        TrelloBoardMapping.status.in_(OPEN_MAPPINGS),
    ))
    if mapping is None:
        return None, None, []
    connection = db.get(TrelloConnection, mapping.connection_id)
    if connection is None or connection.status not in LIVE_CONNECTIONS:
        return None, None, []
    maps = list(db.scalars(select(TrelloColumnMapping).where(
        TrelloColumnMapping.board_mapping_id == mapping.id,
        TrelloColumnMapping.active.is_(True),
    )))
    return mapping, connection, maps


def _column_in_scope(maps, column_id: int) -> bool:
    return any(
        item.local_column_id == column_id and (item.inbound_enabled or item.outbound_enabled)
        for item in maps
    )


def _card_url(card_id: str | None) -> str | None:
    if not card_id:
        return None
    return CARD_URL + card_id


def statuses_for_cards(db: Session, ministry_id: int, cards: list[TaskCard]) -> dict[int, dict]:
    mapping, _connection, maps = _live_mapping(db, ministry_id)
    if mapping is None or not cards:
        return {}
    task_ids = [card.id for card in cards]
    links = {
        row.task_id: row
        for row in db.scalars(select(TrelloTaskMapping).where(
            TrelloTaskMapping.board_mapping_id == mapping.id,
            TrelloTaskMapping.task_id.in_(task_ids),
        ))
    }
    conflicted = set()
    if links:
        conflicted = set(db.scalars(select(TrelloSyncConflict.task_mapping_id).where(
            TrelloSyncConflict.board_mapping_id == mapping.id,
            TrelloSyncConflict.status == "open",
            TrelloSyncConflict.task_mapping_id.in_([row.id for row in links.values()]),
        )))
    pending_tasks = set()
    failed_tasks = set()
    for row in db.scalars(select(TrelloSyncOutbox).where(
        TrelloSyncOutbox.board_mapping_id == mapping.id,
        TrelloSyncOutbox.task_id.in_(task_ids),
        TrelloSyncOutbox.status.in_(PENDING_OUTBOX | {"dead"}),
        ~superseded_snapshot(mapping.mapping_revision),
    )):
        if row.status == "dead" or row.last_error == "uncertain_create":
            failed_tasks.add(row.task_id)
        elif row.status in PENDING_OUTBOX:
            pending_tasks.add(row.task_id)
    found = {}
    for card in cards:
        extra = _status_for_card(mapping, maps, card, links.get(card.id), conflicted, pending_tasks, failed_tasks)
        if extra is not None:
            found[card.id] = extra
    return found


def _status_for_card(mapping, maps, card, link, conflicted, pending_tasks, failed_tasks) -> dict | None:
    in_scope = _column_in_scope(maps, card.column_id)
    if link is None:
        if mapping.direction == "import_only" or not in_scope or default_outbound_list(maps, card.column_id) is None:
            return None
        if card.id in failed_tasks:
            return {"status": "failed"}
        if card.id in pending_tasks or (
            mapping.status == "importing" and mapping.initial_mode in {"map", "export"}
        ):
            return {"status": "pending"}
        # An eligible but unqueued local task (e.g. skipped during activation)
        # is not awaiting delivery. Do not leave its badge polling forever.
        return None
    url = _card_url(link.trello_card_id)
    if link.id in conflicted or link.status == "conflict":
        status = "conflict"
    elif link.status in FAILED_LINKS or card.id in failed_tasks:
        status = "failed"
    elif link.status == "outside_scope" or not in_scope or (link.trello_list_id and not scope_allows(
        mapping, maps, card.column_id, {"idList": link.trello_list_id}
    )):
        status = "outside_scope"
    elif (
        mapping.status in {"draft", "importing"}
        or link.status == "creating"
        or not link.trello_card_id
        or card.id in pending_tasks
    ):
        status = "pending"
    else:
        status = "synced"
    payload = {"status": status}
    if url:
        payload["url"] = url
    return payload


def attach_card_payloads(db: Session, cards: list[TaskCard], payloads: list[dict]) -> list[dict]:
    by_ministry: dict[int, list[TaskCard]] = {}
    for card in cards:
        by_ministry.setdefault(card.ministry_id, []).append(card)
    found = {}
    for ministry_id, group in by_ministry.items():
        found.update(statuses_for_cards(db, ministry_id, group))
    for card, payload in zip(cards, payloads):
        extra = found.get(card.id)
        if extra is not None:
            payload["trello"] = extra
    return payloads


def attach_card_payload(db: Session, card: TaskCard, payload: dict) -> dict:
    attach_card_payloads(db, [card], [payload])
    return payload
