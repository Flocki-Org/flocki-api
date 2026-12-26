"""Core bidirectional Trello sync, people, append-only comments, and field conflicts."""
from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.ministry_tasks.models import TaskCard, TaskColumn, TaskComment
from src.app.ministry_tasks.service import add_comment, create_task, update_task
from src.app.trello import client, people
from src.app.trello.client import UncertainTrelloResult
from src.app.trello.mapping import _mapping
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloColumnMapping,
    TrelloCommentMapping,
    TrelloSyncConflict,
    TrelloTaskMapping,
)
from src.app.domain_events.outbox import count
from src.app.trello.audit import record
from src.app.trello.outbox import (
    notifications_enabled,
    restore_origin,
    suppress_enqueue,
)
from src.app.trello.service import access_token_for

ZONE = ZoneInfo("Africa/Johannesburg")
SYNC_FIELDS = ("title", "description", "due_on", "column_id", "position", "due_complete")
INBOUND_ACTIONS = frozenset({
    "createCard", "updateCard", "moveCardToBoard", "copyCard", "emailCard",
    "updateCardDue", "moveCardFromBoard",
    "commentCard", "addMemberToCard", "removeMemberFromCard",
})
IGNORED_ACTIONS = frozenset({
    "deleteCard", "archiveCard", "unarchiveCard",
    "updateComment", "deleteComment",
    "addLabelToCard", "removeLabelFromCard",
})


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def due_to_trello(due_on: date | None) -> str | None:
    if due_on is None:
        return None
    local = datetime(due_on.year, due_on.month, due_on.day, 0, 0, tzinfo=ZONE)
    return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def due_from_trello(value) -> str | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(ZONE).date().isoformat()


def _column_maps(db: Session, mapping_id):
    return list(db.scalars(select(TrelloColumnMapping).where(
        TrelloColumnMapping.board_mapping_id == mapping_id,
        TrelloColumnMapping.active.is_(True),
    )))


def inbound_column(maps, list_id: str | None):
    if not list_id:
        return None
    for item in maps:
        if item.trello_list_id == list_id and item.inbound_enabled:
            return item.local_column_id
    return None


def default_outbound_list(maps, column_id: int) -> str | None:
    for item in maps:
        if item.local_column_id == column_id and item.default_outbound and item.outbound_enabled:
            return item.trello_list_id
    return None


def list_maps_to_column(maps, list_id: str | None, column_id: int) -> bool:
    if not list_id:
        return False
    return any(
        item.trello_list_id == list_id and item.local_column_id == column_id and item.inbound_enabled
        for item in maps
    )


def outbound_list_for(maps, column_id: int, actual_list_id: str | None) -> str | None:
    if actual_list_id and list_maps_to_column(maps, actual_list_id, column_id):
        return actual_list_id
    return default_outbound_list(maps, column_id)


def local_snapshot(db: Session, card: TaskCard, list_id: str | None) -> dict:
    column = db.get(TaskColumn, card.column_id)
    return {
        "title": card.title,
        "description": card.description or "",
        "due_on": card.due_on.isoformat() if card.due_on else None,
        "column_id": card.column_id,
        "position": card.position,
        "due_complete": bool(column.marks_completed) if column is not None else False,
        "trello_list_id": list_id,
        "assignee_person_id": card.assignee_person_id,
    }


def external_snapshot(card: dict, maps) -> dict:
    list_id = card.get("idList")
    return {
        "title": (card.get("name") or "")[:160],
        "description": card.get("desc") or "",
        "due_on": due_from_trello(card.get("due")),
        "column_id": inbound_column(maps, list_id),
        "position": card.get("pos"),
        "due_complete": bool(card.get("dueComplete")),
        "trello_list_id": list_id,
        "closed": bool(card.get("closed")),
        "idMembers": list(card.get("idMembers") or []),
    }


def _task_mapping(db: Session, board_mapping_id, *, task_id=None, card_id=None) -> TrelloTaskMapping | None:
    query = select(TrelloTaskMapping).where(TrelloTaskMapping.board_mapping_id == board_mapping_id)
    if task_id is not None:
        query = query.where(TrelloTaskMapping.task_id == task_id)
    if card_id is not None:
        query = query.where(TrelloTaskMapping.trello_card_id == card_id)
    return db.scalar(query)


def _open_conflict(db: Session, task_mapping: TrelloTaskMapping, field: str, baseline, local, external) -> None:
    existing = db.scalar(select(TrelloSyncConflict).where(
        TrelloSyncConflict.task_mapping_id == task_mapping.id,
        TrelloSyncConflict.field == field,
        TrelloSyncConflict.status == "open",
    ))
    if existing is None:
        db.add(TrelloSyncConflict(
            board_mapping_id=task_mapping.board_mapping_id,
            task_mapping_id=task_mapping.id,
            field=field,
            baseline=baseline,
            local_value=local,
            external_value=external,
            local_version=task_mapping.local_version,
            external_version_hint=task_mapping.external_version_hint,
            status="open",
        ))
    else:
        existing.baseline = baseline
        existing.local_value = local
        existing.external_value = external
        existing.local_version = task_mapping.local_version
        existing.external_version_hint = task_mapping.external_version_hint
    count("trello_conflicts")
    task_mapping.status = "conflict"


def decide_field(baseline, local, external, policy: str) -> str:
    if local == external:
        return "converge"
    local_changed = local != baseline
    external_changed = external != baseline
    if local_changed and not external_changed:
        return "push"
    if external_changed and not local_changed:
        return "pull"
    if not local_changed and not external_changed:
        return "noop"
    if policy == "prefer_flocki":
        return "push"
    if policy == "prefer_trello":
        return "pull"
    return "conflict"


def _neighbour_pos(cards: list[dict], card_id: str | None, before_id: str | None, after_id: str | None) -> float:
    by_id = {item.get("id"): item for item in cards if item.get("id") and item.get("id") != card_id}
    before = by_id.get(before_id) if before_id else None
    after = by_id.get(after_id) if after_id else None
    if before and after:
        return (float(before.get("pos") or 0) + float(after.get("pos") or 0)) / 2
    if after:
        return float(after.get("pos") or 16384) / 2
    if before:
        return float(before.get("pos") or 0) + 16384
    return 16384


def _mapped_neighbours(db: Session, mapping: TrelloBoardMapping, card: TaskCard, list_id: str):
    siblings = list(db.scalars(select(TaskCard).where(
        TaskCard.ministry_id == card.ministry_id,
        TaskCard.column_id == card.column_id,
    ).order_by(TaskCard.position, TaskCard.id)))
    mapped = []
    for sibling in siblings:
        row = _task_mapping(db, mapping.id, task_id=sibling.id)
        if row is None or row.trello_list_id != list_id or not row.trello_card_id:
            continue
        mapped.append((sibling, row))
    ids = [item[0].id for item in mapped]
    if card.id not in ids:
        return None, None
    index = ids.index(card.id)
    before = mapped[index - 1][1].trello_card_id if index > 0 else None
    after = mapped[index + 1][1].trello_card_id if index + 1 < len(mapped) else None
    return before, after


def _apply_local(db: Session, mapping: TrelloBoardMapping, card: TaskCard, changes: dict) -> TaskCard:
    token = suppress_enqueue()
    try:
        created_by = mapping.created_by or 1
        return update_task(
            db,
            ministry_id=mapping.ministry_id,
            card_id=card.id,
            version=card.version,
            changes=changes,
            actor_id=created_by if created_by > 0 else None,
            notify=notifications_enabled(),
            commit=False,
        )
    finally:
        restore_origin(token)


def _store_link(row: TrelloTaskMapping, card: TaskCard, remote: dict, maps, at) -> None:
    snap = local_snapshot_from_remote(remote, maps, card)
    row.trello_card_id = remote.get("id")
    row.trello_list_id = remote.get("idList")
    row.local_version = card.version
    row.external_version_hint = str(remote.get("dateLastActivity") or "")[:64] or None
    row.snapshot = snap
    row.preserved_member_ids = list(remote.get("idMembers") or [])
    row.status = "linked"
    row.last_synced_at = at
    row.updated_at = at


def local_snapshot_from_remote(remote: dict, maps, card: TaskCard) -> dict:
    column_id = inbound_column(maps, remote.get("idList")) or card.column_id
    return {
        "title": card.title,
        "description": card.description or "",
        "due_on": card.due_on.isoformat() if card.due_on else None,
        "column_id": column_id,
        "position": card.position,
        "due_complete": bool(remote.get("dueComplete")),
        "trello_list_id": remote.get("idList"),
        "assignee_person_id": card.assignee_person_id,
    }


def apply_outbox(db: Session, row, at=None) -> str:
    at = at or _now()
    mapping = db.get(TrelloBoardMapping, row.board_mapping_id)
    card = db.get(TaskCard, row.task_id)
    if mapping is None or card is None:
        return "cancelled"
    maps = _column_maps(db, mapping.id)
    token = access_token_for(db, mapping.connection_id)
    db.commit()
    link = _task_mapping(db, mapping.id, task_id=card.id)
    if row.event_type == "TASK_COMMENT_ADDED":
        return _outbound_comment(db, mapping, card, link, token, row, at)
    if row.event_type == "TASK_CREATED" or link is None:
        created = _outbound_create(db, mapping, card, maps, token, at)
        if created == "done":
            link = _task_mapping(db, mapping.id, task_id=card.id)
            if link is not None and link.trello_card_id:
                _sync_members_out(db, mapping, card, link, token)
        return created
    if link.status in {"creating", "uncertain_create"}:
        link.status = "uncertain_create"
        db.commit()
        return "held"
    if not link.trello_card_id:
        return "held"
    remote = client.get_card(token, link.trello_card_id)
    if remote is None or remote.get("closed"):
        return "skipped"
    result = _reconcile_pair(db, mapping, card, link, remote, maps, token, at, source="local")
    if result == "done" and mapping.direction != "import_only":
        card = db.get(TaskCard, card.id)
        link = db.get(TrelloTaskMapping, link.id)
        _sync_members_out(db, mapping, card, link, token)
    return result


def _outbound_create(db: Session, mapping, card, maps, token, at) -> str:
    link = _task_mapping(db, mapping.id, task_id=card.id)
    if link is not None and link.status in {"creating", "uncertain_create"} and not link.trello_card_id:
        link.status = "uncertain_create"
        db.commit()
        return "held"
    if link is not None and link.trello_card_id:
        remote = client.get_card(token, link.trello_card_id)
        if remote is None:
            return "skipped"
        return _reconcile_pair(db, mapping, card, link, remote, maps, token, at, source="local")
    list_id = default_outbound_list(maps, card.column_id)
    if not list_id:
        return "skipped"
    from src.app.domain_events.outbox import new_correlation_id
    link = TrelloTaskMapping(
        board_mapping_id=mapping.id,
        task_id=card.id,
        trello_list_id=list_id,
        local_version=card.version,
        snapshot={},
        status="creating",
        operation_id=new_correlation_id(),
    )
    db.add(link)
    db.commit()
    column = db.get(TaskColumn, card.column_id)
    try:
        remote = client.create_card(
            token,
            list_id=list_id,
            name=card.title,
            desc=card.description or "",
            due=due_to_trello(card.due_on),
            due_complete=bool(column.marks_completed) if column is not None else False,
        )
    except UncertainTrelloResult:
        link = _task_mapping(db, mapping.id, task_id=card.id)
        if link is not None:
            link.status = "uncertain_create"
            db.commit()
        return "held"
    link = _task_mapping(db, mapping.id, task_id=card.id)
    card = db.get(TaskCard, card.id)
    _store_link(link, card, remote, maps, at)
    db.commit()
    return "done"


def apply_inbox(db: Session, row, mapping: TrelloBoardMapping, at=None) -> str:
    at = at or _now()
    payload = row.payload or {}
    action = payload.get("action_type")
    if action in IGNORED_ACTIONS or (action and action not in INBOUND_ACTIONS):
        return "ignored"
    card_id = payload.get("card_id")
    if not card_id:
        return "ignored"
    maps = _column_maps(db, mapping.id)
    token = access_token_for(db, mapping.connection_id)
    db.commit()
    remote = client.get_card(token, card_id)
    if remote is None or remote.get("closed"):
        return "ignored"
    if remote.get("idBoard") and remote.get("idBoard") != mapping.trello_board_id:
        return "ignored"
    link = _task_mapping(db, mapping.id, card_id=card_id)
    historical = set(mapping.historical_card_ids or [])
    excluded = set(mapping.excluded_card_ids or [])
    if link is None and card_id in excluded:
        return "ignored"
    if mapping.initial_mode == "new_only" and card_id in historical and link is None:
        return "ignored"
    if action == "commentCard":
        if link is None:
            created = _inbound_create(db, mapping, remote, maps, at)
            if created != "done":
                return created
            link = _task_mapping(db, mapping.id, card_id=card_id)
            card = db.get(TaskCard, link.task_id) if link is not None else None
            if card is not None and link is not None:
                _sync_members_in(db, mapping, card, link, remote)
        return _inbound_comment(db, mapping, link, token, payload, at)
    if link is None:
        created = _inbound_create(db, mapping, remote, maps, at, token=token)
        if created == "done":
            link = _task_mapping(db, mapping.id, card_id=card_id)
            card = db.get(TaskCard, link.task_id) if link is not None else None
            if card is not None and link is not None:
                _sync_members_in(db, mapping, card, link, remote)
        return created
    card = db.get(TaskCard, link.task_id)
    if card is None:
        return "ignored"
    result = _reconcile_pair(db, mapping, card, link, remote, maps, token, at, source="external")
    if result == "done":
        card = db.get(TaskCard, card.id)
        link = db.get(TrelloTaskMapping, link.id)
        _sync_members_in(db, mapping, card, link, remote)
    return result


def _eligible_assignee(db, mapping, person_id):
    if not person_id:
        return False
    from src.app.ministry_tasks.service import check_assignee
    try:
        check_assignee(db, mapping.ministry_id, person_id)
        return True
    except HTTPException:
        return False


def _inbound_assignee(db, mapping, remote, current=None):
    mapped = []
    for member_id in remote.get("idMembers") or []:
        person_id = people.person_for_member(db, mapping.id, member_id)
        if person_id and _eligible_assignee(db, mapping, person_id):
            mapped.append(person_id)
    mapped = list(dict.fromkeys(mapped))
    mapped_people = people.mapped_person_ids(db, mapping.id)
    if current and current not in mapped_people:
        return current
    if current and current in mapped:
        return current
    if len(mapped) == 1:
        return mapped[0]
    if current and current in mapped_people and not mapped:
        return None
    return current


def _inbound_create(db: Session, mapping, remote, maps, at, token=None) -> str:
    column_id = inbound_column(maps, remote.get("idList"))
    if column_id is None:
        return "ignored"
    created_by = mapping.created_by or 1
    due_text = due_from_trello(remote.get("due"))
    due_on = date.fromisoformat(due_text) if due_text else None
    assignee = _inbound_assignee(db, mapping, remote)
    origin = suppress_enqueue()
    try:
        card = create_task(
            db,
            ministry_id=mapping.ministry_id,
            title=remote.get("name") or "Untitled",
            description=remote.get("desc") or "",
            due_on=due_on,
            column_id=column_id,
            assignee_person_id=assignee,
            created_by=created_by,
            actor_id=created_by if created_by > 0 else None,
            notify=notifications_enabled(),
            commit=False,
        )
    finally:
        restore_origin(origin)
    link = TrelloTaskMapping(board_mapping_id=mapping.id, task_id=card.id, status="linked")
    db.add(link)
    db.flush()
    _store_link(link, card, remote, maps, at)
    db.commit()
    return "done"


def _reconcile_pair(db, mapping, card, link, remote, maps, token, at, *, source: str) -> str:
    policy = mapping.conflict_policy or "manual"
    if mapping.direction == "import_only":
        policy = "prefer_trello"
    elif mapping.direction == "export_only":
        policy = "prefer_flocki"
    baseline = link.snapshot or {}
    local = local_snapshot(db, card, link.trello_list_id)
    external = external_snapshot(remote, maps)
    push = {}
    pull = {}
    conflicted = False
    for field in ("title", "description", "due_on"):
        action = decide_field(baseline.get(field), local.get(field), external.get(field), policy)
        if action == "push":
            push[field] = local.get(field)
        elif action == "pull":
            pull[field] = external.get(field)
        elif action == "conflict":
            _open_conflict(db, link, field, baseline.get(field), local.get(field), external.get(field))
            conflicted = True
    local_column = local.get("column_id")
    external_column = external.get("column_id")
    baseline_column = baseline.get("column_id")
    column_action = decide_field(baseline_column, local_column, external_column, policy)
    target_list = link.trello_list_id
    if column_action == "push":
        target_list = outbound_list_for(maps, local_column, link.trello_list_id)
        if target_list and target_list != remote.get("idList"):
            push["idList"] = target_list
        column = db.get(TaskColumn, local_column)
        push["dueComplete"] = bool(column.marks_completed) if column is not None else False
    elif column_action == "pull":
        if external_column is None:
            return "held"
        pull["column_id"] = external_column
        target_list = external.get("trello_list_id")
    elif column_action == "conflict":
        _open_conflict(db, link, "column_id", baseline_column, local_column, external_column)
        conflicted = True
    else:
        # Title or field edits must keep a card on its actual non-default list.
        target_list = remote.get("idList") or link.trello_list_id
        column = db.get(TaskColumn, card.column_id)
        local_complete = bool(column.marks_completed) if column is not None else False
        if mapping.direction != "import_only" and bool(remote.get("dueComplete")) != local_complete:
            complete_action = decide_field(
                baseline.get("due_complete"), local_complete, bool(remote.get("dueComplete")), policy,
            )
            if complete_action == "push":
                push["dueComplete"] = local_complete
            elif complete_action in {"pull", "conflict"}:
                _open_conflict(db, link, "due_complete", baseline.get("due_complete"), local_complete, bool(remote.get("dueComplete")))
                conflicted = True
    if "position" in baseline or source:
        pos_action = decide_field(baseline.get("position"), local.get("position"), remote.get("pos"), policy)
        if pos_action == "push" and "idList" not in push:
            cards = client.list_list_cards(token, target_list or remote.get("idList"))
            before, after = _mapped_neighbours(db, mapping, card, target_list or remote.get("idList"))
            push["pos"] = _neighbour_pos(cards, link.trello_card_id, before, after)
        elif pos_action == "pull":
            pull["position"] = _local_position_from_remote(db, mapping, card, remote, maps, token)
    if pull:
        changes = {}
        if "title" in pull:
            changes["title"] = pull["title"]
        if "description" in pull:
            changes["description"] = pull["description"]
        if "due_on" in pull:
            changes["due_on"] = date.fromisoformat(pull["due_on"]) if pull["due_on"] else None
        if "column_id" in pull:
            changes["column_id"] = pull["column_id"]
        if "position" in pull and pull["position"] is not None:
            changes["position"] = pull["position"]
        if changes:
            card = _apply_local(db, mapping, card, changes)
    if push and mapping.direction != "import_only":
        payload = {}
        if "title" in push:
            payload["name"] = push["title"]
        if "description" in push:
            payload["desc"] = push["description"]
        if "due_on" in push:
            payload["due"] = due_to_trello(date.fromisoformat(push["due_on"]) if push["due_on"] else None)
        if "idList" in push:
            payload["idList"] = push["idList"]
        if "dueComplete" in push:
            payload["dueComplete"] = push["dueComplete"]
        if "pos" in push:
            payload["pos"] = push["pos"]
        if payload:
            db.commit()
            remote = client.update_card(token, link.trello_card_id, **payload)
            verified = client.get_card(token, link.trello_card_id) or remote
            remote = verified
    card = db.get(TaskCard, card.id)
    link = db.get(TrelloTaskMapping, link.id)
    if not conflicted:
        _store_link(link, card, remote, maps, at)
        if target_list:
            link.trello_list_id = remote.get("idList") or target_list
    else:
        link.trello_list_id = remote.get("idList") or link.trello_list_id
        link.preserved_member_ids = list(remote.get("idMembers") or link.preserved_member_ids or [])
    db.commit()
    return "held" if conflicted else "done"


def _local_position_from_remote(db, mapping, card, remote, maps, token) -> int:
    list_id = remote.get("idList")
    remote_cards = client.list_list_cards(token, list_id) if list_id else []
    ordered = sorted(remote_cards, key=lambda item: (float(item.get("pos") or 0), item.get("id") or ""))
    mapped_ids = []
    for item in ordered:
        link = _task_mapping(db, mapping.id, card_id=item.get("id"))
        if link is not None:
            mapped_ids.append(link.task_id)
    if card.id in mapped_ids:
        return mapped_ids.index(card.id)
    return card.position


def _comment_mapping(db, mapping_id, *, local_comment_id=None, action_id=None):
    query = select(TrelloCommentMapping).where(TrelloCommentMapping.board_mapping_id == mapping_id)
    if local_comment_id is not None:
        query = query.where(TrelloCommentMapping.local_comment_id == local_comment_id)
    if action_id is not None:
        query = query.where(TrelloCommentMapping.trello_action_id == action_id)
    return db.scalar(query)


def _outbound_comment(db, mapping, card, link, token, row, at) -> str:
    if mapping.direction == "import_only":
        return "skipped"
    comment_id = (row.payload or {}).get("comment_id")
    comment = db.get(TaskComment, comment_id) if comment_id else None
    if comment is None:
        return "skipped"
    if link is None or not link.trello_card_id:
        maps = _column_maps(db, mapping.id)
        created = _outbound_create(db, mapping, card, maps, token, at)
        if created != "done":
            return created
        link = _task_mapping(db, mapping.id, task_id=card.id)
    existing = _comment_mapping(db, mapping.id, local_comment_id=comment.id)
    if existing is not None and existing.status in {"creating", "uncertain_create"} and not existing.trello_action_id:
        existing.status = "uncertain_create"
        db.commit()
        return "held"
    if existing is not None and existing.trello_action_id:
        return "done"
    from src.app.domain_events.outbox import new_correlation_id
    mapping_row = TrelloCommentMapping(
        board_mapping_id=mapping.id,
        task_mapping_id=link.id,
        local_comment_id=comment.id,
        status="creating",
        operation_id=new_correlation_id(),
    )
    db.add(mapping_row)
    db.commit()
    text = f"{comment.author}: {comment.body}"
    try:
        remote = client.add_card_comment(token, link.trello_card_id, text)
    except UncertainTrelloResult:
        mapping_row = _comment_mapping(db, mapping.id, local_comment_id=comment.id)
        if mapping_row is not None:
            mapping_row.status = "uncertain_create"
            db.commit()
        return "held"
    mapping_row = _comment_mapping(db, mapping.id, local_comment_id=comment.id)
    mapping_row.trello_action_id = remote.get("id")
    mapping_row.status = "linked"
    mapping_row.updated_at = at
    db.commit()
    return "done"


def _inbound_comment(db, mapping, link, token, payload, at) -> str:
    if mapping.direction == "export_only" or link is None:
        return "ignored"
    action_id = payload.get("comment_id") or payload.get("action_id")
    if not action_id:
        return "ignored"
    existing = _comment_mapping(db, mapping.id, action_id=action_id)
    if existing is not None:
        return "done"
    comments = client.list_card_comments(token, link.trello_card_id)
    remote = next((item for item in comments if item.get("id") == action_id), None)
    if remote is None:
        return "ignored"
    data = remote.get("data") if isinstance(remote.get("data"), dict) else {}
    creator = remote.get("memberCreator") if isinstance(remote.get("memberCreator"), dict) else {}
    author = creator.get("fullName") or creator.get("username") or "Trello"
    body = (data.get("text") or "").strip()
    if not body:
        return "ignored"
    created_by = mapping.created_by or 1
    origin = suppress_enqueue()
    try:
        comment = add_comment(
            db,
            task_id=link.task_id,
            actor_id=created_by,
            author=f"{author} (Trello)",
            body=body,
            commit=False,
        )
    finally:
        restore_origin(origin)
    db.add(TrelloCommentMapping(
        board_mapping_id=mapping.id,
        task_mapping_id=link.id,
        local_comment_id=comment.id,
        trello_action_id=action_id,
        status="linked",
    ))
    db.commit()
    return "done"


def _sync_members_out(db, mapping, card, link, token) -> None:
    if mapping.direction == "import_only" or card is None or link is None or not link.trello_card_id:
        return
    if card.assignee_person_id and not people.member_for_person(db, mapping.id, card.assignee_person_id):
        return
    remote = client.get_card(token, link.trello_card_id) or {}
    current = list(remote.get("idMembers") or [])
    mapped_members = people.mapped_member_ids(db, mapping.id)
    desired = people.member_for_person(db, mapping.id, card.assignee_person_id)
    db.commit()
    for member_id in current:
        if member_id in mapped_members and member_id != desired:
            client.remove_card_member(token, link.trello_card_id, member_id)
    if desired and desired not in current:
        client.add_card_member(token, link.trello_card_id, desired)
    verified = client.get_card(token, link.trello_card_id) or remote
    link = db.get(TrelloTaskMapping, link.id)
    link.preserved_member_ids = [
        member_id for member_id in (verified.get("idMembers") or []) if member_id not in mapped_members
    ]
    db.commit()


def _sync_members_in(db, mapping, card, link, remote) -> None:
    if mapping.direction == "export_only" or card is None:
        return
    assignee = _inbound_assignee(db, mapping, remote, current=card.assignee_person_id)
    if assignee == card.assignee_person_id:
        link.preserved_member_ids = [
            member_id for member_id in (remote.get("idMembers") or [])
            if not people.person_for_member(db, mapping.id, member_id)
        ]
        db.commit()
        return
    origin = suppress_enqueue()
    try:
        update_task(
            db,
            ministry_id=mapping.ministry_id,
            card_id=card.id,
            version=card.version,
            changes={"assignee_person_id": assignee},
            actor_id=(mapping.created_by or 1) if (mapping.created_by or 1) > 0 else None,
            notify=False,
            commit=False,
        )
    finally:
        restore_origin(origin)
    link.preserved_member_ids = [
        member_id for member_id in (remote.get("idMembers") or [])
        if not people.person_for_member(db, mapping.id, member_id)
    ]
    db.commit()


def list_conflicts(db: Session, mapping_id) -> dict:
    mapping = _mapping(db, mapping_id)
    rows = list(db.scalars(select(TrelloSyncConflict).where(
        TrelloSyncConflict.board_mapping_id == mapping.id,
        TrelloSyncConflict.status == "open",
    ).order_by(TrelloSyncConflict.created_at, TrelloSyncConflict.field)))
    return {"items": [_public_conflict(row) for row in rows]}


def _public_conflict(row: TrelloSyncConflict) -> dict:
    return {
        "id": str(row.id),
        "task_mapping_id": str(row.task_mapping_id),
        "field": row.field,
        "baseline": row.baseline,
        "local_value": row.local_value,
        "external_value": row.external_value,
        "local_version": row.local_version,
        "status": row.status,
    }


def _conflict_values_match(stored, current) -> bool:
    if stored == current:
        return True
    if stored is None or current is None:
        return stored in {None, ""} and current in {None, ""}
    return str(stored) == str(current)


def resolve_conflict(db: Session, actor, conflict_id, choice: str) -> dict:
    if choice not in {"local", "external"}:
        raise HTTPException(422, "Choose the local or external value")
    try:
        ident = conflict_id if isinstance(conflict_id, UUID) else UUID(str(conflict_id))
    except (TypeError, ValueError):
        raise HTTPException(404, "Conflict unavailable") from None
    row = db.get(TrelloSyncConflict, ident)
    if row is None or row.status != "open":
        raise HTTPException(404, "Conflict unavailable")
    mapping = _mapping(db, row.board_mapping_id)
    if mapping.direction == "import_only" and choice == "local":
        raise HTTPException(409, "Import-only mappings cannot write to Trello")
    if mapping.direction == "export_only" and choice == "external":
        raise HTTPException(409, "Export-only mappings cannot import")
    link = db.get(TrelloTaskMapping, row.task_mapping_id)
    card = db.get(TaskCard, link.task_id) if link is not None else None
    if link is None or card is None:
        raise HTTPException(404, "Conflict unavailable")
    maps = _column_maps(db, mapping.id)
    token = access_token_for(db, mapping.connection_id)
    db.commit()
    remote = client.get_card(token, link.trello_card_id) if link.trello_card_id else None
    if remote is None or remote.get("closed"):
        raise HTTPException(409, "Trello card is unavailable")
    field = row.field
    local = local_snapshot(db, card, link.trello_list_id)
    external = external_snapshot(remote, maps)
    if not _conflict_values_match(row.local_value, local.get(field)) or not _conflict_values_match(row.external_value, external.get(field)):
        raise HTTPException(409, "Conflict changed; reload and try again")
    if choice == "external":
        changes = {}
        if field == "title":
            changes["title"] = remote.get("name")
        elif field == "description":
            changes["description"] = remote.get("desc") or ""
        elif field == "due_on":
            due_text = due_from_trello(remote.get("due"))
            changes["due_on"] = date.fromisoformat(due_text) if due_text else None
        elif field == "column_id":
            column_id = inbound_column(maps, remote.get("idList"))
            if column_id is None:
                raise HTTPException(409, "Trello list is unmapped")
            changes["column_id"] = column_id
        if changes:
            card = _apply_local(db, mapping, card, changes)
    else:
        payload = {}
        if field == "title":
            payload["name"] = card.title
        elif field == "description":
            payload["desc"] = card.description or ""
        elif field == "due_on":
            payload["due"] = due_to_trello(card.due_on)
        elif field == "column_id":
            list_id = outbound_list_for(maps, card.column_id, link.trello_list_id)
            if not list_id:
                raise HTTPException(409, "Column has no outbound list")
            payload["idList"] = list_id
        elif field == "due_complete":
            column = db.get(TaskColumn, card.column_id)
            payload["dueComplete"] = bool(column.marks_completed) if column is not None else False
        if payload:
            client.update_card(token, link.trello_card_id, **payload)
            remote = client.get_card(token, link.trello_card_id) or remote
    row = db.get(TrelloSyncConflict, ident)
    link = db.get(TrelloTaskMapping, link.id)
    card = db.get(TaskCard, card.id)
    row.status = "resolved"
    row.resolution = choice
    row.resolver = getattr(actor, "id", None)
    row.resolved_at = _now()
    remaining = db.scalar(select(TrelloSyncConflict.id).where(
        TrelloSyncConflict.task_mapping_id == link.id,
        TrelloSyncConflict.status == "open",
        TrelloSyncConflict.id != row.id,
    ).limit(1))
    if remaining is None:
        _store_link(link, card, remote, maps, _now())
        link.status = "linked"
    record(
        db, kind="conflict_resolve", mapping_id=mapping.id, connection_id=mapping.connection_id,
        actor_id=getattr(actor, "id", None), conflict_id=row.id, task_id=card.id,
        card_id=link.trello_card_id, detail=f"{field}:{choice}",
    )
    db.commit()
    return _public_conflict(row)
