"""Phase 7 health, conflict revalidation, retry, audit, and hardening."""
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.database import Base
from src.app.departments.models.database.models import Department
from src.app.domain_events import outbox as leases
from src.app.ministry_tasks.models import TaskCard, TaskColumn
from src.app.ministry_tasks.service import card_view
from src.app.trello.task_status import attach_card_payloads
from src.app.model_registry import import_all_models
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.trello import audit, client, health, initial, mapping, oauth, service, sync, worker
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloConnection,
    TrelloSyncAudit,
    TrelloSyncConflict,
    TrelloSyncOutbox,
    TrelloTaskMapping,
)
from src.app.trello.outbox import enqueue_task_event

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
OTHER = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "active")
DEMO = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active", True)
ACTOR = SimpleNamespace(id=7)
BOARD = "board-1"
LISTS = [
    {"id": "list-ideas", "name": "Ideas", "closed": False, "pos": 1},
    {"id": "list-ready", "name": "Ready", "closed": False, "pos": 2},
    {"id": "list-doing", "name": "Doing", "closed": False, "pos": 3},
    {"id": "list-done", "name": "Done", "closed": False, "pos": 5},
]


@pytest.fixture
def db(monkeypatch):
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TRELLO_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_ID", "trello-client")
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", "trello-secret")
    monkeypatch.setenv("FLOCKI_DEV_API_ORIGIN", "https://flocki.test")
    monkeypatch.setattr(leases, "JITTER", False)
    monkeypatch.setattr(oauth, "exchange_code", lambda **kwargs: {
        "access_token": "trello-access-token-value", "refresh_token": "trello-refresh-token-value",
        "expires_in": 3600, "scope": "read:board:trello write:board:trello offline_access",
    })
    monkeypatch.setattr(oauth, "fetch_member", lambda token: {"id": "member-1", "username": "church", "fullName": "Church"})
    monkeypatch.setattr(client, "get_board", lambda token, board_id: {
        "id": board_id, "name": "Ops", "closed": False, "idOrganization": "org-1",
    })
    monkeypatch.setattr(client, "list_board_lists", lambda token, board_id: list(LISTS))
    monkeypatch.setattr(client, "create_webhook", lambda token, **kwargs: {"id": "hook-1"})
    remote = {}
    creates = []

    def get_card(token, card_id):
        return dict(remote[card_id]) if card_id in remote else None

    def create_card(token, **kwargs):
        creates.append(kwargs)
        card_id = f"card-{len(creates)}"
        remote[card_id] = {
            "id": card_id, "name": kwargs["name"], "desc": kwargs.get("desc") or "",
            "due": kwargs.get("due"), "dueComplete": kwargs.get("due_complete"),
            "idList": kwargs["list_id"], "idBoard": BOARD, "closed": False, "pos": 16384,
            "idMembers": [], "dateLastActivity": "2026-12-26T10:00:00.000Z",
        }
        return dict(remote[card_id])

    def update_card(token, card_id, **fields):
        card = remote[card_id]
        if "name" in fields:
            card["name"] = fields["name"]
        if "desc" in fields:
            card["desc"] = fields["desc"]
        if "due" in fields:
            card["due"] = fields["due"]
        if "dueComplete" in fields:
            card["dueComplete"] = fields["dueComplete"]
        if "idList" in fields:
            card["idList"] = fields["idList"]
        return dict(card)

    def list_list_cards(token, list_id):
        return [dict(card) for card in remote.values() if card.get("idList") == list_id]

    def list_board_cards(token, board_id):
        return [dict(card) for card in remote.values()]

    monkeypatch.setattr(client, "get_card", get_card)
    monkeypatch.setattr(client, "create_card", create_card)
    monkeypatch.setattr(client, "update_card", update_card)
    monkeypatch.setattr(client, "list_list_cards", list_list_cards)
    monkeypatch.setattr(client, "list_board_cards", list_board_cards)
    with Session(engine) as session:
        session.add_all([
            Tenant(id=CITY.id, slug=CITY.slug, status="active"),
            Tenant(id=OTHER.id, slug=OTHER.slug, status="active"),
        ])
        session.commit()
        session.remote = remote
        yield session
    engine.dispose()


def _connect(db):
    started = service.start_authorisation(db, ACTOR)
    from urllib.parse import parse_qs, urlparse
    state = parse_qs(urlparse(started["url"]).query)["state"][0]
    return service.complete_callback(db, code="ok", state=state)


def _ready_board(db):
    connected = _connect(db)
    ministry = Department(name="Music", tasks_enabled=True, active=True)
    db.add(ministry)
    db.flush()
    todo = TaskColumn(ministry_id=ministry.id, name="To Do", marks_completed=False, position=0)
    doing = TaskColumn(ministry_id=ministry.id, name="In Progress", marks_completed=False, position=1)
    done = TaskColumn(ministry_id=ministry.id, name="Done", marks_completed=True, position=2)
    db.add_all([todo, doing, done])
    db.commit()
    created = mapping.create_mapping(db, ACTOR, {
        "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
    })
    mapping.save_column_mappings(db, created["id"], {
        "mapping_revision": 1,
        "mappings": [
            {"trello_list_id": "list-ideas", "local_column_id": todo.id, "inbound_enabled": True, "outbound_enabled": False},
            {"trello_list_id": "list-ready", "local_column_id": todo.id, "inbound_enabled": True, "outbound_enabled": True, "default_outbound": True},
            {"trello_list_id": "list-doing", "local_column_id": doing.id, "inbound_enabled": True, "outbound_enabled": True, "default_outbound": True},
            {"trello_list_id": "list-done", "local_column_id": done.id, "inbound_enabled": True, "outbound_enabled": True, "default_outbound": True},
        ],
    })
    row = db.get(TrelloBoardMapping, UUID(created["id"]))
    row.status = "active"
    db.commit()
    return ministry, todo, created


def _conflicted_task(db, ministry, todo):
    card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                    due_on=date(2026, 12, 27), position=0, created_by=1, version=1)
    db.add(card)
    db.flush()
    enqueue_task_event(db, card, "TASK_CREATED")
    db.commit()
    worker.process_outbox_one(db)
    link = db.scalar(select(TrelloTaskMapping))
    card.title = "Local title"
    card.version = 2
    db.remote[link.trello_card_id]["name"] = "Trello title"
    enqueue_task_event(db, card, "TASK_UPDATED")
    db.commit()
    assert worker.process_outbox_one(db) == "held"
    return card, db.scalar(select(TrelloSyncConflict))


def test_health_reports_last_sync_conflicts_and_actions(db):
    with tenant_context(CITY):
        ministry, todo, created = _ready_board(db)
        _conflicted_task(db, ministry, todo)
        snapshot = health.health_snapshot(db)
        board = next(item for item in snapshot["boards"] if item["id"] == created["id"])
        assert board["conflict_count"] == 1
        assert board["synced_task_count"] == 1
        assert board["can_pause"] is True
        assert snapshot["metrics"]["open_conflicts"] == 1
        assert snapshot["actions"]["reconnect"] is True
        assert snapshot["actions"]["disconnect"] is True
        assert snapshot["actions"]["reconcile"] is True
        assert "token" not in str(snapshot).lower()
        paused = initial.pause_mapping(db, created["id"])
        assert paused["status"] == "paused"
        resumed = initial.resume_mapping(db, created["id"])
        assert resumed["status"] == "active"
        job = initial.request_reconcile(db, ACTOR, created["id"], {"full": False})
        assert job["status"] == "pending"


def test_conflict_resolve_revalidates_before_apply(db):
    with tenant_context(CITY):
        ministry, todo, created = _ready_board(db)
        card, conflict = _conflicted_task(db, ministry, todo)
        listed = sync.list_conflicts(db, created["id"])
        assert listed["items"][0]["id"] == str(conflict.id)
        card.title = "Changed again"
        card.version = 3
        db.commit()
        with pytest.raises(HTTPException) as stale:
            sync.resolve_conflict(db, ACTOR, conflict.id, "external")
        assert stale.value.status_code == 409
        db.refresh(card)
        assert card.title == "Changed again"
        card.title = "Local title"
        card.version = 4
        db.commit()
        resolved = sync.resolve_conflict(db, ACTOR, conflict.id, "local")
        assert resolved["status"] == "resolved"
        link = db.scalar(select(TrelloTaskMapping))
        assert db.remote[link.trello_card_id]["name"] == "Local title"
        history = audit.list_history(db, created["id"])
        assert any(item["kind"] == "conflict_resolve" for item in history["items"])
        assert "Local title" not in str(history)
        assert "Trello title" not in str(history)


def test_dead_letter_retry_and_uncertain_create_stays_paused(db):
    with tenant_context(CITY):
        ministry, todo, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        row = db.scalar(select(TrelloSyncOutbox))
        row.status = "dead"
        row.last_error = "TimeoutError"
        db.commit()
        retried = health.retry_job(db, ACTOR, str(row.id))
        assert retried["status"] == "pending"
        row.last_error = "uncertain_create"
        row.status = "held"
        db.commit()
        with pytest.raises(HTTPException) as blocked:
            health.retry_job(db, ACTOR, str(row.id))
        assert blocked.value.status_code == 409


def test_audit_history_is_sanitised_and_tenant_scoped(db):
    with tenant_context(CITY):
        _ministry, _todo, created = _ready_board(db)
        initial.pause_mapping(db, created["id"])
        history = audit.list_history(db, created["id"])
        assert history["items"][0]["kind"] == "pause"
        assert "token" not in str(history).lower()
        stored = db.scalar(select(TrelloConnection))
        assert stored.access_token_encrypted
        assert "trello-access-token-value" not in (stored.access_token_encrypted or "")
        status = service.list_status(db, manage=True)
        assert "trello-access-token-value" not in str(status)
    with tenant_context(OTHER):
        assert db.scalar(select(TrelloSyncAudit)) is None
        assert db.scalar(select(TrelloBoardMapping)) is None


def test_demo_tenant_cannot_read_health_or_history(db):
    with tenant_context(CITY):
        _ministry, _todo, created = _ready_board(db)
    with tenant_context(DEMO):
        with pytest.raises(HTTPException) as health_blocked:
            health.health_snapshot(db)
        assert health_blocked.value.status_code == 409
        with pytest.raises(HTTPException) as history_blocked:
            audit.list_history(db, created["id"])
        assert history_blocked.value.status_code == 409
        with pytest.raises(HTTPException) as retry_blocked:
            health.retry_job(db, ACTOR, "1")
        assert retry_blocked.value.status_code == 409


def test_archive_webhook_still_does_not_change_local_task(db):
    with tenant_context(CITY):
        ministry, todo, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.commit()
        from src.app.trello.models import TrelloSyncInbox, TrelloWebhookRegistration
        registration = TrelloWebhookRegistration(
            id=UUID(created["id"]), tenant_id=CITY.id, connection_id=UUID(created["connection_id"]),
            board_mapping_id=UUID(created["id"]), trello_board_id=BOARD,
            callback_url="https://flocki.test/webhooks/trello/x", status="active",
        )
        db.add(registration)
        db.flush()
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-arch",
            payload={"action_type": "deleteCard", "card_id": "card-1"}, status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "ignored"
        db.refresh(card)
        assert card.title == "Hymn"


def _native_card(db, ministry, column, title="Hymn"):
    card = TaskCard(ministry_id=ministry.id, column_id=column.id, title=title, description="",
                    position=0, created_by=1, version=1)
    db.add(card)
    db.commit()
    return card


def test_native_payloads_omit_trello_when_unmapped_or_disconnected(db):
    with tenant_context(CITY):
        ministry = Department(name="Music", tasks_enabled=True, active=True)
        db.add(ministry)
        db.flush()
        todo = TaskColumn(ministry_id=ministry.id, name="To Do", marks_completed=False, position=0)
        db.add(todo)
        db.commit()
        card = _native_card(db, ministry, todo)
        view = card_view(db, card)
        assert "trello" not in view
        ministry, todo, created = _ready_board(db)
        card = _native_card(db, ministry, todo, title="Mapped")
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        worker.process_outbox_one(db)
        mapped = card_view(db, card)
        assert mapped["trello"]["status"] == "synced"
        assert mapped["trello"]["url"] == "https://trello.com/c/" + db.scalar(select(TrelloTaskMapping)).trello_card_id
        assert "token" not in str(mapped).lower()
        service.disconnect_connection(db, ACTOR, created["connection_id"])
        disconnected = card_view(db, card)
        assert "trello" not in disconnected
        assert disconnected["title"] == "Mapped"


def test_native_payloads_distinguish_pending_conflict_failed_and_outside_scope(db):
    with tenant_context(CITY):
        ministry, todo, created = _ready_board(db)
        pending = _native_card(db, ministry, todo, title="Pending")
        enqueue_task_event(db, pending, "TASK_CREATED")
        db.commit()
        assert card_view(db, pending)["trello"] == {"status": "pending"}
        assert worker.process_outbox_one(db) == "done"
        conflicted = _native_card(db, ministry, todo, title="Hymn")
        enqueue_task_event(db, conflicted, "TASK_CREATED")
        db.commit()
        assert worker.process_outbox_one(db) == "done"
        link = db.scalar(select(TrelloTaskMapping).where(TrelloTaskMapping.task_id == conflicted.id))
        conflicted.title = "Local title"
        conflicted.version = 2
        db.remote[link.trello_card_id]["name"] = "Trello title"
        enqueue_task_event(db, conflicted, "TASK_UPDATED")
        db.commit()
        assert worker.process_outbox_one(db) == "held"
        conflict_view = card_view(db, conflicted)
        assert conflict_view["trello"]["status"] == "conflict"
        assert conflict_view["trello"]["url"].startswith("https://trello.com/c/")
        failed = _native_card(db, ministry, todo, title="Failed")
        enqueue_task_event(db, failed, "TASK_CREATED")
        db.commit()
        row = db.scalar(select(TrelloSyncOutbox).where(TrelloSyncOutbox.task_id == failed.id))
        row.status = "held"
        row.last_error = "uncertain_create"
        db.commit()
        link = db.scalar(select(TrelloTaskMapping).where(TrelloTaskMapping.task_id == failed.id))
        if link is None:
            from uuid import uuid4
            db.add(TrelloTaskMapping(
                id=uuid4(), board_mapping_id=UUID(created["id"]), task_id=failed.id,
                status="uncertain_create",
            ))
            db.commit()
        assert card_view(db, failed)["trello"]["status"] == "failed"
        waiting = TaskColumn(ministry_id=ministry.id, name="Waiting", marks_completed=False, position=3)
        db.add(waiting)
        db.commit()
        local_only = _native_card(db, ministry, waiting, title="Local only")
        assert "trello" not in card_view(db, local_only)
        pending.column_id = waiting.id
        db.commit()
        outside = card_view(db, pending)
        assert outside["trello"]["status"] == "outside_scope"
        assert outside["trello"]["url"].startswith("https://trello.com/c/")
        mine = attach_card_payloads(db, [pending], [dict(
            id=pending.id, ministry_id=ministry.id, ministry=ministry.name,
            column=waiting.name, title=pending.title, due=pending.due_on,
        )])
        assert mine[0]["trello"]["status"] == "outside_scope"
        assert "token" not in str(mine).lower()


def test_successful_new_move_retires_older_held_snapshot_and_keeps_comments(db):
    with tenant_context(CITY):
        ministry, todo, created = _ready_board(db)
        card = _native_card(db, ministry, todo)
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        assert worker.process_outbox_one(db) == "done"

        waiting = TaskColumn(ministry_id=ministry.id, name="Private", marks_completed=False, position=3)
        db.add(waiting)
        db.flush()
        card.column_id = waiting.id
        card.version = 2
        older = enqueue_task_event(db, card, "TASK_MOVED")
        db.commit()
        assert worker.process_outbox_one(db) == "held"
        assert older.last_error == "outside_scope"

        # A comment has its own delivery semantics and cannot be replaced by a card snapshot.
        comment = enqueue_task_event(db, card, "TASK_COMMENT_ADDED", extra={"comment_id": 1})
        comment.next_attempt = worker._now() + timedelta(hours=1)
        card.column_id = todo.id
        card.version = 3
        current = enqueue_task_event(db, card, "TASK_MOVED")
        db.commit()
        assert worker.process_outbox_one(db) == "done"
        assert current.status == "done"
        assert older.status == "skipped"
        assert older.last_error == "superseded"
        assert comment.status == "pending"
        assert card_view(db, card)["trello"]["status"] == "pending"

        comment.status = "done"
        db.commit()
        assert card_view(db, card)["trello"]["status"] == "synced"

        # Simulate the stale job already present in production before the fix.
        older.status = "held"
        older.last_error = "outside_scope"
        older.next_attempt = worker._now() - timedelta(seconds=1)
        db.commit()
        assert card_view(db, card)["trello"]["status"] == "synced"
        assert worker.process_outbox_one(db) == "skipped"
        assert older.last_error == "superseded"

        # A newer revision without a successful snapshot still requires sync.
        board = db.get(TrelloBoardMapping, UUID(created["id"]))
        board.mapping_revision += 1
        older.status = "held"
        older.last_error = "outside_scope"
        db.commit()
        assert card_view(db, card)["trello"]["status"] == "pending"


def test_eligible_unlinked_task_without_delivery_job_is_not_pending(db):
    with tenant_context(CITY):
        ministry, todo, _created = _ready_board(db)
        card = _native_card(db, ministry, todo)
        assert "trello" not in card_view(db, card)
        job = enqueue_task_event(db, card, "TASK_UPDATED")
        db.commit()
        assert card_view(db, card)["trello"]["status"] == "pending"
        job.status = "dead"
        job.last_error = "TimeoutError"
        db.commit()
        assert card_view(db, card)["trello"]["status"] == "failed"
