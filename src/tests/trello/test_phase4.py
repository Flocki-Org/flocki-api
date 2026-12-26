"""Phase 4 bidirectional sync, due dates, list retention, conflicts, and uncertain creates."""
from datetime import date
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.database import Base
from src.app.departments.models.database.models import Department
from src.app.domain_events import outbox as leases
from src.app.ministry_tasks.models import TaskCard, TaskColumn
from src.app.model_registry import import_all_models
from src.app.tenancy.classification import CITYCHURCH_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.trello import client, mapping, oauth, service, sync, worker
from src.app.trello.client import UncertainTrelloResult
from src.app.trello.models import TrelloSyncConflict, TrelloSyncInbox, TrelloSyncOutbox, TrelloTaskMapping
from src.app.trello.outbox import enqueue_task_event

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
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
            "idMembers": ["unmapped-member"], "dateLastActivity": "2026-12-26T10:00:00.000Z",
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
        if "pos" in fields:
            card["pos"] = fields["pos"]
        return dict(card)

    def list_list_cards(token, list_id):
        return [dict(card) for card in remote.values() if card.get("idList") == list_id]

    monkeypatch.setattr(client, "get_card", get_card)
    monkeypatch.setattr(client, "create_card", create_card)
    monkeypatch.setattr(client, "update_card", update_card)
    monkeypatch.setattr(client, "list_list_cards", list_list_cards)
    with Session(engine) as session:
        session.add(Tenant(id=CITY.id, slug=CITY.slug, status="active"))
        session.commit()
        session.remote = remote
        session.creates = creates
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
    from src.app.trello.models import TrelloBoardMapping
    row = db.get(TrelloBoardMapping, UUID(created["id"]))
    row.status = "active"
    db.commit()
    return ministry, todo, doing, done, created


def test_due_dates_use_johannesburg_calendar_day():
    assert sync.due_to_trello(date(2026, 12, 27)) == "2026-12-26T22:00:00.000Z"
    assert sync.due_from_trello("2026-12-26T22:00:00.000Z") == "2026-12-27"
    assert sync.due_from_trello("2026-12-26T21:59:00.000Z") == "2026-12-26"


def test_outbound_create_maps_card_and_preserves_members(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="Sing",
                        due_on=date(2026, 12, 27), position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        assert worker.process_outbox_one(db) == "done"
        link = db.scalar(select(TrelloTaskMapping))
        assert link.trello_card_id == "card-1"
        assert link.trello_list_id == "list-ready"
        assert link.preserved_member_ids == ["unmapped-member"]
        assert db.creates[0]["due"] == "2026-12-26T22:00:00.000Z"
        assert "idMembers" not in db.creates[0]


def test_title_edit_keeps_card_on_non_default_list(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        worker.process_outbox_one(db)
        link = db.scalar(select(TrelloTaskMapping))
        db.remote[link.trello_card_id]["idList"] = "list-ideas"
        link.trello_list_id = "list-ideas"
        link.snapshot = {**(link.snapshot or {}), "trello_list_id": "list-ideas", "title": "Hymn"}
        card.title = "Carol"
        card.version = 2
        enqueue_task_event(db, card, "TASK_UPDATED")
        db.commit()
        assert worker.process_outbox_one(db) == "done"
        assert db.remote[link.trello_card_id]["name"] == "Carol"
        assert db.remote[link.trello_card_id]["idList"] == "list-ideas"
        db.refresh(link)
        assert link.trello_list_id == "list-ideas"


def test_inbound_create_uses_ministry_task_service(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        db.remote["card-in"] = {
            "id": "card-in", "name": "Imported", "desc": "From Trello", "due": "2026-12-26T22:00:00.000Z",
            "dueComplete": False, "idList": "list-ideas", "idBoard": BOARD, "closed": False, "pos": 10,
            "idMembers": ["keep-me"], "dateLastActivity": "2026-12-26T11:00:00.000Z",
        }
        from src.app.trello.models import TrelloWebhookRegistration
        registration = TrelloWebhookRegistration(
            id=UUID(created["id"]), tenant_id=CITY.id, connection_id=UUID(created["connection_id"]),
            board_mapping_id=UUID(created["id"]), trello_board_id=BOARD,
            callback_url="https://flocki.test/webhooks/trello/x", status="active",
        )
        db.add(registration)
        db.flush()
        db.add(TrelloSyncInbox(
            registration_id=registration.id,
            action_id="act-in",
            payload={"action_type": "createCard", "card_id": "card-in"},
            status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "done"
        card = db.scalar(select(TaskCard).where(TaskCard.title == "Imported"))
        assert card is not None
        assert card.column_id == todo.id
        assert card.due_on == date(2026, 12, 27)
        assert card.assignee_person_id is None
        link = db.scalar(select(TrelloTaskMapping).where(TrelloTaskMapping.trello_card_id == "card-in"))
        assert link.preserved_member_ids == ["keep-me"]
        assert db.scalar(select(TrelloSyncOutbox)) is None


def test_conflicting_titles_stay_unresolved_under_manual_policy(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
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
        conflict = db.scalar(select(TrelloSyncConflict))
        assert conflict.field == "title"
        assert conflict.local_value == "Local title"
        assert conflict.external_value == "Trello title"
        db.refresh(card)
        assert card.title == "Local title"


def test_uncertain_create_pauses_and_is_not_retried(db, monkeypatch):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        calls = {"n": 0}

        def boom(*args, **kwargs):
            calls["n"] += 1
            raise UncertainTrelloResult("unknown")

        monkeypatch.setattr(client, "create_card", boom)
        assert worker.process_outbox_one(db) == "held"
        link = db.scalar(select(TrelloTaskMapping))
        assert link.status == "uncertain_create"
        assert link.trello_card_id is None
        row = db.scalar(select(TrelloSyncOutbox))
        row.status = "pending"
        row.next_attempt = worker._now()
        row.lease_expires_at = None
        db.commit()
        assert worker.process_outbox_one(db) == "held"
        assert calls["n"] == 1
        assert db.scalar(select(TrelloTaskMapping)).trello_card_id is None


def test_archive_webhook_does_not_change_local_task(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.commit()
        from src.app.trello.models import TrelloWebhookRegistration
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
        assert card.version == 1

def _export_one(db, ministry, todo):
    card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                    position=0, created_by=1, version=1)
    db.add(card)
    db.flush()
    enqueue_task_event(db, card, "TASK_CREATED")
    db.commit()
    assert worker.process_outbox_one(db) == "done"
    return card, db.scalar(select(TrelloTaskMapping).where(TrelloTaskMapping.task_id == card.id))


@pytest.mark.parametrize("direction", ["import_only", "export_only"])
def test_one_way_reconciliation_enforces_source(db, direction):
    from src.app.trello.models import TrelloBoardMapping
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card, link = _export_one(db, ministry, todo)
        board = db.get(TrelloBoardMapping, UUID(created["id"]))
        board.direction = direction
        db.remote[link.trello_card_id]["name"] = "External edit"
        card.description = "Local edit"
        db.commit()
        remote = db.remote[link.trello_card_id]
        assert sync._reconcile_pair(db, board, card, link, dict(remote), sync._column_maps(db, board.id),
                                    "token", worker._now(), source="external") == "done"
        if direction == "export_only":
            assert card.title == "Hymn"
            assert remote["name"] == "Hymn"
            assert remote["desc"] == "Local edit"
        else:
            assert card.title == "External edit"
            assert card.description == ""
            assert sync.without_marker(remote["desc"]) == ""


def test_unmapped_column_holds_all_fields_and_recovers(db):
    from src.app.trello.models import TrelloBoardMapping
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card, link = _export_one(db, ministry, todo)
        board = db.get(TrelloBoardMapping, UUID(created["id"]))
        outside = TaskColumn(ministry_id=ministry.id, name="Private", position=4, marks_completed=True)
        db.add(outside)
        db.flush()
        card.column_id = outside.id
        card.title = "Private title"
        db.commit()
        maps = sync._column_maps(db, board.id)
        remote = db.remote[link.trello_card_id]
        assert sync._reconcile_pair(db, board, card, link, dict(remote), maps, "token", worker._now(), source="local") == "held"
        assert remote["name"] == "Hymn"
        assert remote["dueComplete"] is False
        assert link.status == "outside_scope"
        card.column_id = todo.id
        db.commit()
        assert sync._reconcile_pair(db, board, card, link, dict(remote), maps, "token", worker._now(), source="local") == "done"
        assert remote["name"] == "Private title"


def test_remote_creation_timeout_webhook_recovers_original_task(db, monkeypatch):
    from src.app.trello.models import TrelloBoardMapping
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        original = client.create_card

        def timeout_after_create(*args, **kwargs):
            original(*args, **kwargs)
            raise UncertainTrelloResult("unknown")

        monkeypatch.setattr(client, "create_card", timeout_after_create)
        assert worker.process_outbox_one(db) == "held"
        board = db.get(TrelloBoardMapping, UUID(created["id"]))
        inbox = SimpleNamespace(payload={"action_type": "createCard", "card_id": "card-1"})
        assert sync.apply_inbox(db, inbox, board) == "done"
        link = db.scalar(select(TrelloTaskMapping))
        assert link.task_id == card.id
        assert link.trello_card_id == "card-1"
        assert len(list(db.scalars(select(TaskCard)))) == 1
        assert card.description == ""


def test_unchanged_remote_position_does_not_increment_version(db):
    from src.app.trello.models import TrelloBoardMapping
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created = _ready_board(db)
        card, link = _export_one(db, ministry, todo)
        board = db.get(TrelloBoardMapping, UUID(created["id"]))
        version = card.version
        for _ in range(2):
            assert sync._reconcile_pair(db, board, card, link, dict(db.remote[link.trello_card_id]),
                                        sync._column_maps(db, board.id), "token", worker._now(), source="external") == "done"
        assert card.version == version
