"""Initial import preview, resumable activation, and ongoing reconciliation."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from src.app.ministry_tasks.models import TaskCard, TaskColumn
from src.app.trello import client, registrations, sync
from src.app.trello.audit import log_ids, record
from src.app.domain_events import outbox as leases
from src.app.domain_events.outbox import count
from src.app.trello.mapping import _mapping, _require_live_connection
from src.app.trello.models import TrelloBoardMapping, TrelloConnection, TrelloSyncInbox, TrelloSyncRun, TrelloTaskMapping
from src.app.trello.outbox import restore_notifications, suppress_notifications
from src.app.trello.service import _reject_demo, access_token_for

MODES = frozenset({"import", "export", "map", "new_only"})
ACTIONS = frozenset({"link", "keep_both", "exclude"})
BASELINES = frozenset({"trello", "flocki"})
INCREMENTAL_EVERY = timedelta(minutes=15)
FULL_EVERY = timedelta(hours=24)
PRIVACY = [
    "Trello board members can edit cards that sync into this ministry board.",
    "Imported comments keep the Trello author name and do not create Flocki accounts.",
    "People mappings are confirmed separately and never inferred from names or emails.",
    "Flocki adds a sync identifier to newly created Trello cards and comments to recover safely after network failures. It is not imported into Flocki.",
]


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _run(db: Session, run_id) -> TrelloSyncRun:
    try:
        ident = run_id if isinstance(run_id, UUID) else UUID(str(run_id))
    except (TypeError, ValueError):
        raise HTTPException(404, "Sync job unavailable") from None
    row = db.get(TrelloSyncRun, ident)
    if row is None:
        raise HTTPException(404, "Sync job unavailable")
    return row


def public_run(row: TrelloSyncRun) -> dict:
    progress = dict(row.progress or {})
    return {
        "id": str(row.id),
        "mapping_id": str(row.board_mapping_id),
        "kind": row.kind,
        "mode": row.mode,
        "status": row.status,
        "mapping_revision": row.mapping_revision,
        "preview_fingerprint": row.preview_fingerprint,
        "progress": progress,
        "last_error": row.last_error,
        "preview": row.preview if row.kind == "preview" else None,
    }


def _fingerprint(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _local_tasks(db: Session, ministry_id: int) -> list[TaskCard]:
    return list(db.scalars(select(TaskCard).where(TaskCard.ministry_id == ministry_id).order_by(TaskCard.id)))


def _links(db: Session, mapping_id):
    return list(db.scalars(select(TrelloTaskMapping).where(TrelloTaskMapping.board_mapping_id == mapping_id)))


def _decision_for(decisions: dict, *, card_id=None, task_id=None) -> dict:
    for item in decisions.get("items") or []:
        if card_id and item.get("trello_card_id") == card_id:
            return item
        if task_id is not None and item.get("local_task_id") == task_id and not item.get("trello_card_id"):
            return item
    return {}


def build_preview(db: Session, mapping: TrelloBoardMapping, payload: dict) -> dict:
    mode = payload.get("mode") or "map"
    if mode not in MODES:
        raise HTTPException(422, "Choose an initial sync mode")
    if mapping.direction == "import_only" and mode == "export":
        raise HTTPException(422, "Import-only mappings cannot export")
    if mapping.direction == "export_only" and mode == "import":
        raise HTTPException(422, "Export-only mappings cannot import")
    baseline = payload.get("baseline") or ("trello" if mapping.direction != "export_only" else "flocki")
    if baseline not in BASELINES:
        raise HTTPException(422, "Choose the initial baseline")
    maps = sync._column_maps(db, mapping.id)
    token = access_token_for(db, mapping.connection_id)
    db.commit()
    try:
        remote_cards = client.list_board_cards(token, mapping.trello_board_id)
    except HTTPException:
        raise
    local_tasks = _local_tasks(db, mapping.ministry_id)
    links = _links(db, mapping.id)
    linked_cards = {row.trello_card_id for row in links if row.trello_card_id}
    linked_tasks = {row.task_id for row in links}
    decisions = {"baseline": baseline, "items": list(payload.get("decisions") or [])}
    inbound_lists = {item.trello_list_id for item in maps if item.inbound_enabled}
    outbound_columns = {item.local_column_id for item in maps if item.outbound_enabled}
    creations, updates, duplicates, exclusions = [], [], [], []
    local_by_title = {}
    for task in local_tasks:
        local_by_title.setdefault((task.title or "").strip().casefold(), []).append(task)
    for card in remote_cards:
        card_id = card.get("id")
        decision = _decision_for(decisions, card_id=card_id)
        action = decision.get("action")
        if action and action not in ACTIONS:
            raise HTTPException(422, "Choose link, keep both, or exclude")
        if card.get("closed"):
            exclusions.append({"trello_card_id": card_id, "reason": "archived"})
            continue
        if card.get("idList") not in inbound_lists:
            exclusions.append({"trello_card_id": card_id, "reason": "unmapped_list"})
            continue
        if card_id in linked_cards:
            updates.append({"trello_card_id": card_id, "action": "reconcile"})
            continue
        title_matches = [
            task.id for task in local_by_title.get((card.get("name") or "").strip().casefold(), [])
            if task.id not in linked_tasks
        ]
        if title_matches:
            duplicates.append({
                "trello_card_id": card_id,
                "title": card.get("name"),
                "local_task_ids": title_matches,
                "local_tasks": [
                    {"id": task.id, "title": task.title,
                     "column": db.get(TaskColumn, task.column_id).name if db.get(TaskColumn, task.column_id) else None,
                     "due_on": task.due_on.isoformat() if task.due_on else None}
                    for task in local_tasks if task.id in title_matches
                ],
                "auto_link": False,
            })
        if action == "exclude" or mode == "new_only":
            exclusions.append({
                "trello_card_id": card_id,
                "reason": "excluded" if action == "exclude" else "new_only",
            })
            continue
        if action == "link":
            task_id = decision.get("local_task_id")
            if not task_id or int(task_id) not in {task.id for task in local_tasks}:
                raise HTTPException(422, "Link an existing local task by ID")
            updates.append({
                "trello_card_id": card_id,
                "local_task_id": int(task_id),
                "action": "link",
                "baseline": decision.get("baseline") or baseline,
            })
            continue
        if mapping.direction != "export_only":
            creations.append({
                "side": "flocki",
                "trello_card_id": card_id,
                "title": card.get("name"),
                "action": "keep_both" if action == "keep_both" or title_matches else "create",
            })
    for task in local_tasks:
        decision = _decision_for(decisions, task_id=task.id)
        action = decision.get("action")
        if task.id in linked_tasks:
            continue
        if task.column_id not in outbound_columns:
            exclusions.append({"local_task_id": task.id, "reason": "unmapped_column"})
            continue
        if action == "exclude" or mode in {"import", "new_only"} or mapping.direction == "import_only":
            exclusions.append({
                "local_task_id": task.id,
                "reason": "excluded" if action == "exclude" else "not_exported",
            })
            continue
        creations.append({
            "side": "trello",
            "local_task_id": task.id,
            "title": task.title,
            "action": "create",
        })
    snapshot = {
        "mode": mode,
        "baseline": baseline,
        "mapping_revision": mapping.mapping_revision,
        "remote_card_ids": sorted(card.get("id") for card in remote_cards if card.get("id")),
        "remote_card_versions": sorted(
            [{"id": card.get("id"), "name": card.get("name"), "desc": card.get("desc"),
              "list": card.get("idList"), "closed": card.get("closed"), "due": card.get("due"),
              "members": sorted(card.get("idMembers") or [])} for card in remote_cards if card.get("id")],
            key=lambda card: card["id"],
        ),
        "local_tasks": [{"id": task.id, "version": task.version, "title": task.title} for task in local_tasks],
        "decisions": decisions,
    }
    return {
        "mode": mode,
        "baseline": baseline,
        "mapping_revision": mapping.mapping_revision,
        "creations": creations,
        "updates": updates,
        "duplicates": duplicates,
        "exclusions": exclusions,
        "privacy": PRIVACY,
        "decisions": decisions,
        "fingerprint": _fingerprint(snapshot),
        "remote_card_ids": snapshot["remote_card_ids"],
    }


def preview_mapping(db: Session, actor, mapping_id, payload: dict) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id)
    _require_live_connection(db, mapping.connection_id)
    preview = build_preview(db, mapping, payload or {})
    row = TrelloSyncRun(
        board_mapping_id=mapping.id,
        kind="preview",
        mode=preview["mode"],
        status="done",
        mapping_revision=mapping.mapping_revision,
        preview_fingerprint=preview["fingerprint"],
        decisions=preview["decisions"],
        preview=preview,
        progress={"total": 0, "done": 0},
        created_by=getattr(actor, "id", None),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"job": public_run(row), **preview, "preview_id": str(row.id)}


def activate_mapping(db: Session, actor, mapping_id, payload: dict) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id, lock=True)
    _require_live_connection(db, mapping.connection_id)
    if mapping.status == "importing":
        existing = db.scalar(select(TrelloSyncRun).where(
            TrelloSyncRun.board_mapping_id == mapping.id,
            TrelloSyncRun.kind == "import",
            TrelloSyncRun.status.in_(("pending", "running")),
        ).order_by(TrelloSyncRun.created_at.desc()).limit(1))
        if existing is not None:
            return public_run(existing)
    if mapping.status == "active":
        raise HTTPException(409, "This mapping is already active")
    if mapping.status not in {"draft", "importing"}:
        raise HTTPException(409, "Activate a draft mapping")
    preview_id = payload.get("preview_id")
    if not preview_id:
        raise HTTPException(422, "Preview the import before activation")
    preview_row = _run(db, preview_id)
    if preview_row.board_mapping_id != mapping.id or preview_row.kind != "preview":
        raise HTTPException(422, "Preview the import before activation")
    current = build_preview(db, mapping, {
        "mode": preview_row.mode,
        "baseline": (preview_row.decisions or {}).get("baseline"),
        "decisions": (preview_row.decisions or {}).get("items") or [],
    })
    if current["fingerprint"] != preview_row.preview_fingerprint:
        raise HTTPException(409, "Preview changed; review it again before activation")
    if payload.get("mapping_revision") is not None and int(payload["mapping_revision"]) != mapping.mapping_revision:
        raise HTTPException(409, "Mapping changed; reload and try again")
    registrations.register_webhook(db, mapping.id)
    mapping = _mapping(db, mapping.id, lock=True)
    mapping.status = "importing"
    mapping.initial_mode = preview_row.mode
    mapping.excluded_card_ids = [
        item.get("trello_card_id")
        for item in (preview_row.decisions or {}).get("items") or []
        if item.get("action") == "exclude" and item.get("trello_card_id")
    ]
    mapping.updated_at = _now()
    run = TrelloSyncRun(
        board_mapping_id=mapping.id,
        kind="import",
        mode=preview_row.mode,
        status="pending",
        mapping_revision=mapping.mapping_revision,
        preview_fingerprint=preview_row.preview_fingerprint,
        decisions=preview_row.decisions,
        preview=current,
        checkpoint={"phase": "snapshot", "done_cards": [], "done_tasks": []},
        progress={"total": 0, "done": 0, "created": 0, "linked": 0, "excluded": 0},
        created_by=getattr(actor, "id", None),
    )
    db.add(run)
    record(db, kind="activate", mapping_id=mapping.id, connection_id=mapping.connection_id,
           actor_id=getattr(actor, "id", None), job_id=run.id, detail=preview_row.mode)
    db.commit()
    db.refresh(run)
    log_ids("activate", mapping_id=mapping.id, job_id=run.id)
    return public_run(run)


def request_reconcile(db: Session, actor, mapping_id, payload: dict | None = None) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id)
    if mapping.status != "active":
        raise HTTPException(409, "Resume the mapping before reconciliation")
    sync.check_sync(db, mapping)
    kind = "reconcile_full" if (payload or {}).get("full") else "reconcile_incremental"
    run = TrelloSyncRun(
        board_mapping_id=mapping.id,
        kind=kind,
        mode=mapping.initial_mode,
        status="pending",
        mapping_revision=mapping.mapping_revision,
        checkpoint={"phase": "fetch", "done_cards": []},
        progress={"total": 0, "done": 0, "updated": 0, "missing": 0},
        created_by=getattr(actor, "id", None),
    )
    db.add(run)
    record(db, kind="reconcile", mapping_id=mapping.id, connection_id=mapping.connection_id,
           actor_id=getattr(actor, "id", None), job_id=run.id, detail=kind)
    db.commit()
    db.refresh(run)
    log_ids("reconcile", mapping_id=mapping.id, job_id=run.id, kind=kind)
    return public_run(run)


def get_job(db: Session, job_id) -> dict:
    return public_run(_run(db, job_id))


def pause_mapping(db: Session, mapping_id) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id, lock=True)
    if mapping.status not in {"active", "paused"}:
        raise HTTPException(409, "Only an active mapping can be paused")
    mapping.status = "paused"
    record(db, kind="pause", mapping_id=mapping.id, connection_id=mapping.connection_id)
    db.commit()
    from src.app.trello.mapping import public_mapping
    return public_mapping(db, mapping)


def resume_mapping(db: Session, mapping_id) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id, lock=True)
    if mapping.status != "paused":
        raise HTTPException(409, "Only a paused mapping can be resumed")
    mapping.status = "active"
    record(db, kind="resume", mapping_id=mapping.id, connection_id=mapping.connection_id)
    db.commit()
    from src.app.trello.mapping import public_mapping
    return public_mapping(db, mapping)


def _save_progress(db, run, mapping, *, phase, done, total, **counts):
    run.checkpoint = {**(run.checkpoint or {}), "phase": phase}
    progress = dict(run.progress or {})
    progress.update({"done": done, "total": total, **counts})
    run.progress = progress
    run.updated_at = _now()
    run.lease_expires_at = leases.lease_until(run.updated_at)
    mapping.updated_at = run.updated_at
    db.commit()


def _import_card(db, mapping, card, preview, at):
    if mapping.direction == "export_only":
        return "excluded"
    sync.check_sync(db, mapping, direction="in", importing=True)
    card_id = card.get("id")
    if sync._task_mapping(db, mapping.id, card_id=card_id) is not None:
        return "skipped"
    decision = _decision_for(preview.get("decisions") or {}, card_id=card_id)
    historical = set(mapping.historical_card_ids or [])
    excluded_ids = set(mapping.excluded_card_ids or [])
    if decision.get("action") == "exclude" or card_id in excluded_ids:
        return "excluded"
    if mapping.initial_mode == "new_only" and card_id in historical:
        return "excluded"
    maps = sync._column_maps(db, mapping.id)
    recovered, uncertain = sync.recover_created_card(db, mapping, card, maps, at)
    if recovered:
        return "linked"
    if uncertain:
        return "held"
    if card.get("closed") or sync.inbound_column(maps, card.get("idList")) is None:
        return "excluded"
    token = suppress_notifications()
    try:
        if decision.get("action") == "link":
            task = db.get(TaskCard, int(decision["local_task_id"]))
            if task is None or task.ministry_id != mapping.ministry_id:
                return "excluded"
            if sync._task_mapping(db, mapping.id, task_id=task.id) is not None:
                return "skipped"
            link = TrelloTaskMapping(board_mapping_id=mapping.id, task_id=task.id, status="linked")
            db.add(link)
            db.flush()
            baseline = decision.get("baseline") or preview.get("baseline") or "trello"
            if baseline == "trello":
                sync._apply_local(db, mapping, task, {
                    "title": card.get("name") or task.title,
                    "description": card.get("desc") or "",
                    "column_id": sync.inbound_column(maps, card.get("idList")) or task.column_id,
                })
                task = db.get(TaskCard, task.id)
            elif mapping.direction != "import_only":
                access = access_token_for(db, mapping.connection_id)
                db.commit()
                remote = client.update_card(
                    access, card_id, name=task.title, desc=task.description or "",
                )
                card = {**card, **remote} if isinstance(remote, dict) else card
            sync._store_link(link, task, card, maps, at)
            db.commit()
            return "linked"
        created = sync._inbound_create(db, mapping, card, maps, at)
        if created == "done":
            link = sync._task_mapping(db, mapping.id, card_id=card_id)
            local = db.get(TaskCard, link.task_id) if link is not None else None
            if local is not None and link is not None:
                sync._sync_members_in(db, mapping, local, link, card)
            return "created"
        return created
    finally:
        restore_notifications(token)


def _export_task(db, mapping, task, at):
    sync.check_sync(db, mapping, direction="out", importing=True)
    if sync._task_mapping(db, mapping.id, task_id=task.id) is not None:
        return "skipped"
    maps = sync._column_maps(db, mapping.id)
    token = access_token_for(db, mapping.connection_id)
    db.commit()
    return sync._outbound_create(db, mapping, task, maps, token, at)


def _replay_inbox(db, mapping, at):
    if mapping.direction == "export_only":
        return 0
    sync.check_sync(db, mapping, direction="in", importing=True)
    rows = list(db.scalars(select(TrelloSyncInbox).where(
        TrelloSyncInbox.status.in_(("pending", "held")),
    ).order_by(TrelloSyncInbox.id)))
    replayed = 0
    token = suppress_notifications()
    try:
        for row in rows:
            registration_id = row.registration_id
            from src.app.trello.models import TrelloWebhookRegistration
            registration = db.get(TrelloWebhookRegistration, registration_id)
            if registration is None or registration.board_mapping_id != mapping.id or registration.status == "disconnected":
                continue
            sync.check_sync(db, mapping, direction="in", importing=True)
            result = sync.apply_inbox(db, row, mapping, at)
            row.status = "done" if result in {"done", "ignored", "skipped"} else row.status
            row.processed_at = at
            replayed += 1
        db.commit()
    finally:
        restore_notifications(token)
    return replayed


def process_run(db: Session, run: TrelloSyncRun, at=None) -> str:
    at = at or _now()
    mapping = db.get(TrelloBoardMapping, run.board_mapping_id)
    if mapping is None or mapping.status == "unlinked":
        run.status = "failed"
        run.last_error = "mapping unlinked"
        db.commit()
        return "failed"
    try:
        if run.kind != "import" and run.mapping_revision != mapping.mapping_revision:
            run.mapping_revision = mapping.mapping_revision
            db.commit()
        sync.check_sync(db, mapping, revision=run.mapping_revision, importing=run.kind == "import")
        if run.kind == "import":
            return _run_import(db, mapping, run, at)
        if run.kind in {"reconcile_incremental", "reconcile_full"}:
            return _run_reconcile(db, mapping, run, at, full=run.kind == "reconcile_full")
        run.status = "done"
        db.commit()
        return "done"
    except HTTPException as exc:
        db.rollback()
        run = db.get(TrelloSyncRun, run.id)
        run.status = "pending"
        run.last_error = str(exc.detail)[:180]
        db.commit()
        return "pending"
    finally:
        # The tenant worker lock prevents a second worker during long network calls.
        # This durable lease also prevents duplicate claims and is recoverable on crash.
        run = db.get(TrelloSyncRun, run.id)
        if run is not None:
            run.claim_token = None
            run.lease_expires_at = None
            db.commit()


def _run_import(db, mapping, run, at) -> str:
    token = access_token_for(db, mapping.connection_id)
    db.commit()
    cards = client.list_board_cards(token, mapping.trello_board_id)
    preview = run.preview or {}
    checkpoint = dict(run.checkpoint or {})
    done_cards = set(checkpoint.get("done_cards") or [])
    done_tasks = set(checkpoint.get("done_tasks") or [])
    if mapping.initial_mode == "new_only" and mapping.activation_cutoff is None:
        mapping.historical_card_ids = [card.get("id") for card in cards if card.get("id")]
        mapping.activation_cutoff = at
        db.commit()
    total = len(cards) + len(_local_tasks(db, mapping.ministry_id))
    created = linked = excluded = 0
    for card in cards:
        sync.check_sync(db, mapping, revision=run.mapping_revision, importing=True)
        card_id = card.get("id")
        if not card_id or card_id in done_cards:
            continue
        result = _import_card(db, mapping, card, preview, at)
        if result == "held":
            continue
        done_cards.add(card_id)
        if result == "created":
            created += 1
        elif result == "linked":
            linked += 1
        elif result == "excluded":
            excluded += 1
        checkpoint["done_cards"] = sorted(done_cards)
        run.checkpoint = checkpoint
        _save_progress(db, run, mapping, phase="import", done=len(done_cards) + len(done_tasks), total=total,
                       created=created, linked=linked, excluded=excluded)
        run = db.get(TrelloSyncRun, run.id)
        mapping = db.get(TrelloBoardMapping, mapping.id)
    if mapping.initial_mode != "new_only" and mapping.direction != "import_only" and mapping.initial_mode != "import":
        for task in _local_tasks(db, mapping.ministry_id):
            sync.check_sync(db, mapping, revision=run.mapping_revision, importing=True)
            if task.id in done_tasks:
                continue
            decision = _decision_for(preview.get("decisions") or {}, task_id=task.id)
            if decision.get("action") != "exclude":
                _export_task(db, mapping, task, at)
            done_tasks.add(task.id)
            checkpoint["done_tasks"] = sorted(done_tasks)
            run.checkpoint = checkpoint
            _save_progress(db, run, mapping, phase="export", done=len(done_cards) + len(done_tasks), total=total,
                           created=created, linked=linked, excluded=excluded)
            run = db.get(TrelloSyncRun, run.id)
            mapping = db.get(TrelloBoardMapping, mapping.id)
    sync.check_sync(db, mapping, revision=run.mapping_revision, importing=True)
    _replay_inbox(db, mapping, at)
    _run_reconcile(db, mapping, run, at, full=True, activate=False)
    mapping = db.get(TrelloBoardMapping, mapping.id)
    run = db.get(TrelloSyncRun, run.id)
    sync.check_sync(db, mapping, revision=run.mapping_revision, importing=True)
    mapping.status = "active"
    mapping.last_incremental_at = at
    mapping.last_full_at = at
    run.status = "done"
    run.checkpoint = {**(run.checkpoint or {}), "phase": "active"}
    db.commit()
    return "done"


def _complete_card_fetch(db, mapping):
    token = access_token_for(db, mapping.connection_id)
    db.commit()
    try:
        cards = client.list_board_cards(token, mapping.trello_board_id)
    except HTTPException as exc:
        raise HTTPException(exc.status_code, "Trello fetch failed; mappings were left unchanged") from None
    return token, {card["id"]: card for card in cards if card.get("id")}


def _run_reconcile(db, mapping, run, at, *, full: bool, activate: bool = True) -> str:
    sync.check_sync(db, mapping, revision=run.mapping_revision, importing=not activate)
    token, remote = _complete_card_fetch(db, mapping)
    historical = set(mapping.historical_card_ids or [])
    excluded = set(mapping.excluded_card_ids or [])
    links = _links(db, mapping.id)
    missing = 0
    updated = 0
    maps = sync._column_maps(db, mapping.id)
    done = 0
    total = len(links) + len(remote)
    for link in links:
        sync.check_sync(db, mapping, revision=run.mapping_revision, importing=not activate)
        if not link.trello_card_id:
            continue
        card = remote.get(link.trello_card_id)
        if card is None:
            # A complete fetch that omits a card is still not treated as deletion.
            missing += 1
            count("trello_reconciliation_missing")
            done += 1
            continue
        if card.get("closed"):
            done += 1
            continue
        local = db.get(TaskCard, link.task_id)
        if local is None:
            done += 1
            continue
        result = sync._reconcile_pair(db, mapping, local, link, card, maps, token, at, source="external")
        if result == "done":
            updated += 1
        done += 1
        _save_progress(db, run, mapping, phase="reconcile", done=done, total=total, updated=updated, missing=missing)
        run = db.get(TrelloSyncRun, run.id)
        mapping = db.get(TrelloBoardMapping, mapping.id)
    # Resolve a known correlation in either direction; no unrelated imports in export-only.
    for card_id, remote_card in remote.items():
        if sync._task_mapping(db, mapping.id, card_id=card_id) is None:
            sync.check_sync(db, mapping, revision=run.mapping_revision, importing=not activate)
            sync.recover_created_card(db, mapping, remote_card, maps, at)
    if mapping.direction != "export_only":
        preview = {"baseline": "trello", "decisions": {"items": []}}
        for card_id, card in remote.items():
            sync.check_sync(db, mapping, revision=run.mapping_revision, importing=not activate)
            if sync._task_mapping(db, mapping.id, card_id=card_id) is not None:
                continue
            if card_id in excluded:
                continue
            if mapping.initial_mode == "new_only" and card_id in historical:
                continue
            notify = suppress_notifications()
            try:
                _import_card(db, mapping, card, preview, at)
            finally:
                restore_notifications(notify)
            done += 1
    sync.check_sync(db, mapping, revision=run.mapping_revision, importing=not activate)
    if full:
        mapping.last_full_at = at
    mapping.last_incremental_at = at
    if activate:
        run.status = "done"
        run.progress = {**(run.progress or {}), "done": done, "total": total, "updated": updated, "missing": missing}
        db.commit()
        return "done"
    db.commit()
    return "done"


def enqueue_due_reconcile(db: Session, at=None) -> int:
    at = at or _now()
    created = 0
    rows = list(db.scalars(select(TrelloBoardMapping).where(TrelloBoardMapping.status == "active")))
    for mapping in rows:
        pending = db.scalar(select(TrelloSyncRun.id).where(
            TrelloSyncRun.board_mapping_id == mapping.id,
            TrelloSyncRun.status.in_(("pending", "running")),
            TrelloSyncRun.kind.in_(("import", "reconcile_incremental", "reconcile_full")),
        ).limit(1))
        if pending is not None:
            continue
        kind = None
        if mapping.last_full_at is None or at - mapping.last_full_at >= FULL_EVERY:
            kind = "reconcile_full"
        elif mapping.last_incremental_at is None or at - mapping.last_incremental_at >= INCREMENTAL_EVERY:
            kind = "reconcile_incremental"
        if kind is None:
            continue
        db.add(TrelloSyncRun(
            board_mapping_id=mapping.id,
            kind=kind,
            mode=mapping.initial_mode,
            status="pending",
            mapping_revision=mapping.mapping_revision,
            checkpoint={"phase": "fetch"},
            progress={"total": 0, "done": 0},
        ))
        created += 1
    if created:
        db.commit()
    return created


def claim_run(db: Session, at=None) -> TrelloSyncRun | None:
    at = at or _now()
    query = select(TrelloSyncRun).join(
        TrelloBoardMapping, TrelloBoardMapping.id == TrelloSyncRun.board_mapping_id,
    ).join(TrelloConnection, TrelloConnection.id == TrelloBoardMapping.connection_id).where(
        TrelloSyncRun.status.in_(("pending", "running")),
        TrelloSyncRun.kind.in_(("import", "reconcile_incremental", "reconcile_full")),
        TrelloBoardMapping.status.in_(("active", "importing")),
        TrelloConnection.status.in_(("connected", "degraded")),
        or_(TrelloSyncRun.lease_expires_at.is_(None), TrelloSyncRun.lease_expires_at <= at),
    ).order_by(TrelloSyncRun.created_at, TrelloSyncRun.id).limit(1)
    if db.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(of=TrelloSyncRun, skip_locked=True)
    row = db.scalar(query)
    if row is None:
        return None
    row.status = "running"
    row.claim_token = leases.new_claim_token()
    row.lease_expires_at = leases.lease_until(at)
    row.updated_at = at
    db.commit()
    return row
