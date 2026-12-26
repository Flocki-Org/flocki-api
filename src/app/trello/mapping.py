"""Board and column mapping for Trello. Permanent IDs only; names are suggestions."""
from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.ministry_tasks.models import TaskColumn
from src.app.ministry_tasks.service import ensure_board, ministry_or_404
from src.app.tenancy.context import require_tenant
from src.app.trello import client
from src.app.trello.models import TrelloBoardMapping, TrelloBoardRegistry, TrelloColumnMapping, TrelloConnection
from src.app.trello.service import _connection, _reject_demo, access_token_for

DIRECTIONS = frozenset({"bidirectional", "import_only", "export_only"})
ACTIVE_MAPPING = frozenset({"draft", "importing", "active", "paused"})
TOKEN_STATES = frozenset({"connected", "degraded", "paused"})


def _mapping(db: Session, mapping_id, *, lock=False) -> TrelloBoardMapping:
    try:
        ident = mapping_id if isinstance(mapping_id, UUID) else UUID(str(mapping_id))
    except (TypeError, ValueError):
        raise HTTPException(404, "Board mapping unavailable") from None
    query = select(TrelloBoardMapping).where(TrelloBoardMapping.id == ident)
    if lock:
        query = query.with_for_update()
    row = db.scalar(query)
    if row is None or row.status == "unlinked":
        raise HTTPException(404, "Board mapping unavailable")
    return row


def _require_live_connection(db: Session, connection_id) -> TrelloConnection:
    connection = _connection(db, connection_id)
    if connection.status not in TOKEN_STATES or not connection.access_token_encrypted:
        raise HTTPException(409, "Connect Trello first")
    return connection


def public_mapping(db: Session, row: TrelloBoardMapping) -> dict:
    columns = list(db.scalars(select(TrelloColumnMapping).where(
        TrelloColumnMapping.board_mapping_id == row.id,
        TrelloColumnMapping.active.is_(True),
    ).order_by(TrelloColumnMapping.id)))
    return {
        "id": str(row.id),
        "connection_id": str(row.connection_id),
        "ministry_id": row.ministry_id,
        "trello_board_id": row.trello_board_id,
        "trello_board_name": row.trello_board_name,
        "trello_organization_id": row.trello_organization_id,
        "direction": row.direction,
        "conflict_policy": row.conflict_policy or "manual",
        "mapping_revision": row.mapping_revision,
        "status": row.status,
        "initial_mode": row.initial_mode,
        "activation_cutoff": row.activation_cutoff.isoformat() if row.activation_cutoff else None,
        "last_incremental_at": row.last_incremental_at.isoformat() if row.last_incremental_at else None,
        "last_full_at": row.last_full_at.isoformat() if row.last_full_at else None,
        "last_sync": (row.last_incremental_at or row.last_full_at).isoformat() if (row.last_incremental_at or row.last_full_at) else None,
        "columns": [
            {
                "id": item.id,
                "local_column_id": item.local_column_id,
                "trello_list_id": item.trello_list_id,
                "inbound_enabled": bool(item.inbound_enabled),
                "outbound_enabled": bool(item.outbound_enabled),
                "default_outbound": bool(item.default_outbound),
            }
            for item in columns
        ],
    }


def list_mappings(db: Session) -> dict:
    rows = list(db.scalars(select(TrelloBoardMapping).where(
        TrelloBoardMapping.status != "unlinked",
    ).order_by(TrelloBoardMapping.created_at.desc())))
    return {"items": [public_mapping(db, row) for row in rows]}


def list_connection_boards(db: Session, connection_id) -> dict:
    _reject_demo()
    _require_live_connection(db, connection_id)
    token = access_token_for(db, connection_id)
    boards = [client.public_board(row) for row in client.list_member_boards(token) if row.get("id") and not row.get("closed")]
    workspaces = {}
    for board in boards:
        org_id = board.get("organization_id")
        if not org_id:
            continue
        workspaces.setdefault(org_id, {"id": org_id, "name": board.get("organization_name"), "boards": []})
        if board.get("organization_name") and not workspaces[org_id]["name"]:
            workspaces[org_id]["name"] = board["organization_name"]
        workspaces[org_id]["boards"].append(board["id"])
    return {"boards": boards, "workspaces": list(workspaces.values())}


def list_connection_board_lists(db: Session, connection_id, board_id: str) -> dict:
    _reject_demo()
    _require_live_connection(db, connection_id)
    token = access_token_for(db, connection_id)
    board = client.get_board(token, board_id)
    lists = [client.public_list(row) for row in client.list_board_lists(token, board_id) if row.get("id")]
    return {"board": client.public_board(board), "lists": lists}


def _claim_board(db: Session, board_id: str, mapping_id) -> None:
    tenant = require_tenant()
    existing = db.get(TrelloBoardRegistry, board_id)
    if existing is not None and (existing.tenant_id != tenant.id or existing.mapping_id != mapping_id):
        raise HTTPException(409, "This Trello board is already connected")
    if existing is None:
        db.add(TrelloBoardRegistry(trello_board_id=board_id, tenant_id=tenant.id, mapping_id=mapping_id))


def create_mapping(db: Session, actor, payload: dict) -> dict:
    _reject_demo()
    connection = _require_live_connection(db, payload.get("connection_id"))
    ministry = ministry_or_404(db, int(payload.get("ministry_id") or 0))
    direction = payload.get("direction") or "bidirectional"
    if direction not in DIRECTIONS:
        raise HTTPException(422, "Choose a valid sync direction")
    board_id = str(payload.get("trello_board_id") or "").strip()
    if not board_id:
        raise HTTPException(422, "Choose a Trello board")
    taken_local = db.scalar(select(TrelloBoardMapping).where(
        TrelloBoardMapping.ministry_id == ministry.id,
        TrelloBoardMapping.status != "unlinked",
    ))
    if taken_local is not None:
        raise HTTPException(409, "This ministry board is already mapped")
    token = access_token_for(db, connection.id)
    board = client.get_board(token, board_id)
    if board.get("closed"):
        raise HTTPException(422, "Choose an open Trello board")
    ensure_board(db, ministry.id)
    row = TrelloBoardMapping(
        connection_id=connection.id,
        ministry_id=ministry.id,
        trello_board_id=str(board["id"]),
        trello_board_name=(board.get("name") or "")[:160] or None,
        trello_organization_id=board.get("idOrganization"),
        direction=direction,
        mapping_revision=1,
        status="draft",
        historical_card_ids=[],
        excluded_card_ids=[],
        created_by=getattr(actor, "id", None),
    )
    db.add(row)
    db.flush()
    try:
        _claim_board(db, row.trello_board_id, row.id)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "This Trello board is already connected") from None
    return public_mapping(db, row)


def get_mapping(db: Session, mapping_id) -> dict:
    return public_mapping(db, _mapping(db, mapping_id))


CONFLICT_POLICIES = frozenset({"manual", "prefer_flocki", "prefer_trello"})


def update_mapping(db: Session, mapping_id, payload: dict) -> dict:
    _reject_demo()
    row = _mapping(db, mapping_id, lock=True)
    policy = payload.get("conflict_policy")
    if policy is not None:
        if policy not in CONFLICT_POLICIES:
            raise HTTPException(422, "Choose a valid conflict policy")
        row.conflict_policy = policy
    direction = payload.get("direction")
    if direction is not None:
        if direction not in DIRECTIONS:
            raise HTTPException(422, "Choose a valid sync direction")
        if direction != row.direction:
            existing = list(db.scalars(select(TrelloColumnMapping).where(
                TrelloColumnMapping.board_mapping_id == row.id,
                TrelloColumnMapping.active.is_(True),
            )))
            if existing:
                _require_live_connection(db, row.connection_id)
                token = access_token_for(db, row.connection_id)
                lists = [client.public_list(item) for item in client.list_board_lists(token, row.trello_board_id) if item.get("id")]
                columns = _local_columns(db, row.ministry_id)
                items = [
                    {
                        "local_column_id": item.local_column_id,
                        "trello_list_id": item.trello_list_id,
                        "inbound_enabled": bool(item.inbound_enabled),
                        "outbound_enabled": bool(item.outbound_enabled),
                        "default_outbound": bool(item.default_outbound),
                    }
                    for item in existing
                ]
                validate_column_mappings(SimpleNamespace(direction=direction), items, lists, columns)
            row.direction = direction
            row.mapping_revision += 1
    db.commit()
    return public_mapping(db, row)


def delete_mapping(db: Session, mapping_id) -> dict:
    _reject_demo()
    row = _mapping(db, mapping_id, lock=True)
    registry = db.get(TrelloBoardRegistry, row.trello_board_id)
    if registry is not None and registry.mapping_id == row.id:
        db.delete(registry)
    for item in db.scalars(select(TrelloColumnMapping).where(TrelloColumnMapping.board_mapping_id == row.id)):
        item.active = False
    row.status = "unlinked"
    row.mapping_revision += 1
    from src.app.trello.registrations import disconnect_mapping_webhooks
    disconnect_mapping_webhooks(db, row.id)
    db.commit()
    return {"id": str(row.id), "status": "unlinked"}


def _local_columns(db: Session, ministry_id: int) -> list[TaskColumn]:
    ensure_board(db, ministry_id)
    return list(db.scalars(select(TaskColumn).where(TaskColumn.ministry_id == ministry_id).order_by(
        TaskColumn.position, TaskColumn.id,
    )))


def mapping_workspace(db: Session, mapping_id) -> dict:
    row = _mapping(db, mapping_id)
    _require_live_connection(db, row.connection_id)
    token = access_token_for(db, row.connection_id)
    lists = [client.public_list(item) for item in client.list_board_lists(token, row.trello_board_id) if item.get("id")]
    columns = _local_columns(db, row.ministry_id)
    current = public_mapping(db, row)
    mapped_lists = {item["trello_list_id"] for item in current["columns"]}
    mapped_columns = {item["local_column_id"] for item in current["columns"]}
    suggestions = []
    for column in columns:
        for item in lists:
            if item.get("closed"):
                continue
            if (column.name or "").strip().casefold() == (item.get("name") or "").strip().casefold():
                suggestions.append({
                    "local_column_id": column.id,
                    "trello_list_id": item["id"],
                    "reason": "name",
                })
    return {
        **current,
        "local_columns": [
            {"id": column.id, "name": column.name, "marks_completed": bool(column.marks_completed), "position": column.position}
            for column in columns
        ],
        "trello_lists": lists,
        "unmapped_lists": [item for item in lists if item["id"] not in mapped_lists],
        "unmapped_columns": [
            {"id": column.id, "name": column.name, "marks_completed": bool(column.marks_completed)}
            for column in columns if column.id not in mapped_columns
        ],
        "suggestions": suggestions,
    }


def validate_column_mappings(mapping: TrelloBoardMapping, items: list[dict], lists: list[dict], columns: list[TaskColumn]) -> list[dict]:
    lists_by_id = {str(item["id"]): item for item in lists if item.get("id")}
    columns_by_id = {column.id: column for column in columns}
    cleaned = []
    inbound_lists = set()
    defaults = {}
    outbound_columns = set()
    for raw in items:
        list_id = str(raw.get("trello_list_id") or "").strip()
        column_id = raw.get("local_column_id")
        inbound = bool(raw.get("inbound_enabled", True))
        outbound = bool(raw.get("outbound_enabled", False))
        default = bool(raw.get("default_outbound", False))
        if not list_id or column_id is None:
            raise HTTPException(422, "Map permanent list and column IDs")
        try:
            column_id = int(column_id)
        except (TypeError, ValueError):
            raise HTTPException(422, "Map permanent list and column IDs") from None
        if list_id not in lists_by_id:
            raise HTTPException(422, "Choose a list on the mapped Trello board")
        if column_id not in columns_by_id:
            raise HTTPException(422, "Choose a column on this ministry board")
        trello_list = lists_by_id[list_id]
        if mapping.direction == "import_only" and (outbound or default):
            raise HTTPException(422, "Import-only mappings cannot write to Trello")
        if mapping.direction == "export_only" and inbound:
            raise HTTPException(422, "Export-only mappings cannot import from Trello")
        if inbound:
            if list_id in inbound_lists:
                raise HTTPException(422, "Each Trello list can map inbound to only one column")
            inbound_lists.add(list_id)
        if default and not outbound:
            raise HTTPException(422, "A default outbound list must be outbound-enabled")
        if outbound:
            if trello_list.get("closed"):
                raise HTTPException(422, "Choose an open Trello list for outbound writes")
            outbound_columns.add(column_id)
            if default:
                if column_id in defaults:
                    raise HTTPException(422, "Each outbound column needs exactly one default list")
                defaults[column_id] = list_id
        cleaned.append({
            "local_column_id": column_id,
            "trello_list_id": list_id,
            "inbound_enabled": inbound,
            "outbound_enabled": outbound,
            "default_outbound": default,
        })
    missing_defaults = sorted(column_id for column_id in outbound_columns if column_id not in defaults)
    if missing_defaults:
        raise HTTPException(422, "Each outbound column needs exactly one default list")
    if mapping.direction in {"bidirectional", "export_only"}:
        completed = [column.id for column in columns if column.marks_completed]
        if completed and not any(item["local_column_id"] in completed and item["default_outbound"] for item in cleaned):
            raise HTTPException(422, "Map a default outbound list for a completed column")
    return cleaned


def save_column_mappings(db: Session, mapping_id, payload: dict) -> dict:
    _reject_demo()
    row = _mapping(db, mapping_id, lock=True)
    expected = payload.get("mapping_revision")
    if expected is not None and int(expected) != row.mapping_revision:
        raise HTTPException(409, "Mapping changed; reload and try again")
    _require_live_connection(db, row.connection_id)
    token = access_token_for(db, row.connection_id)
    lists = [client.public_list(item) for item in client.list_board_lists(token, row.trello_board_id) if item.get("id")]
    columns = _local_columns(db, row.ministry_id)
    items = payload.get("mappings")
    if not isinstance(items, list):
        raise HTTPException(422, "Provide column mappings")
    cleaned = validate_column_mappings(row, items, lists, columns)
    existing = list(db.scalars(select(TrelloColumnMapping).where(TrelloColumnMapping.board_mapping_id == row.id)))
    for item in existing:
        item.active = False
        item.inbound_enabled = False
        item.outbound_enabled = False
        item.default_outbound = False
    db.flush()
    for item in cleaned:
        db.add(TrelloColumnMapping(board_mapping_id=row.id, active=True, **item))
    row.mapping_revision += 1
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(422, "Column mapping is invalid") from None
    return mapping_workspace(db, row.id)
