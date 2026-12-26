"""Phase 6 initial import preview, activation, checkpoints, and reconciliation."""
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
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
from src.app.trello import client, initial, mapping, oauth, service, worker
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloSyncInbox,
    TrelloSyncRun,
    TrelloTaskMapping,
    TrelloWebhookRegistration,
)

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
ACTOR = SimpleNamespace(id=7)
BOARD = "board-1"
LISTS = [
    {"id": "list-ideas", "name": "Ideas", "closed": False, "pos": 1},
    {"id": "list-ready", "name": "Ready", "closed": False, "pos": 2},
    {"id": "list-doing", "name": "Doing", "closed": False, "pos": 3},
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
    monkeypatch.setattr(client, "delete_webhook", lambda token, webhook_id: None)
    remote = {}
    creates = []
    hooks = []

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
        if "pos" in fields:
            card["pos"] = fields["pos"]
        return dict(card)

    def list_list_cards(token, list_id):
        return [dict(card) for card in remote.values() if card.get("idList") == list_id]

    def list_board_cards(token, board_id):
        return [dict(card) for card in remote.values()]

    def create_webhook(token, **kwargs):
        hooks.append(kwargs)
        return {"id": "hook-1"}

    monkeypatch.setattr(client, "get_card", get_card)
    monkeypatch.setattr(client, "create_card", create_card)
    monkeypatch.setattr(client, "update_card", update_card)
    monkeypatch.setattr(client, "list_list_cards", list_list_cards)
    monkeypatch.setattr(client, "list_board_cards", list_board_cards)
    monkeypatch.setattr(client, "create_webhook", create_webhook)
    with Session(engine) as session:
        session.add(Tenant(id=CITY.id, slug=CITY.slug, status="active"))
        session.commit()
        session.remote = remote
        session.creates = creates
        session.hooks = hooks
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
    db.add_all([todo, doing])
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
        ],
    })
    return ministry, todo, doing, created


def _remote_card(card_id, name, list_id="list-ready", closed=False):
    return {
        "id": card_id, "name": name, "desc": "", "due": None, "dueComplete": False,
        "idList": list_id, "idBoard": BOARD, "closed": closed, "pos": 10,
        "idMembers": [], "dateLastActivity": "2026-12-26T11:00:00.000Z",
    }


def _local_task(db, ministry, column, title):
    card = TaskCard(ministry_id=ministry.id, column_id=column.id, title=title, description="",
                    position=0, created_by=1, version=1)
    db.add(card)
    db.commit()
    return card


def _activate(db, created, preview):
    job = initial.activate_mapping(db, ACTOR, created["id"], {
        "preview_id": preview["preview_id"],
        "mapping_revision": preview["mapping_revision"],
    })
    assert job["status"] == "pending"
    assert worker.process_run_one(db) == "done"
    return initial.get_job(db, job["id"])


def test_preview_lists_duplicates_without_auto_linking(db):
    with tenant_context(CITY):
        ministry, todo, _doing, created = _ready_board(db)
        local = _local_task(db, ministry, todo, "Hymn")
        db.remote["card-hymn"] = _remote_card("card-hymn", "Hymn")
        db.remote["card-closed"] = _remote_card("card-closed", "Old", closed=True)
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "map", "baseline": "trello"})
        assert preview["duplicates"][0]["auto_link"] is False
        assert preview["duplicates"][0]["local_task_ids"] == [local.id]
        assert preview["duplicates"][0]["trello_card_id"] == "card-hymn"
        assert any(item.get("reason") == "archived" for item in preview["exclusions"])
        assert preview["privacy"]
        assert preview["creations"]
        assert db.scalar(select(TrelloTaskMapping)) is None
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        assert mapping_row.status == "draft"


def test_explicit_link_keep_both_and_exclude(db):
    with tenant_context(CITY):
        ministry, todo, _doing, created = _ready_board(db)
        hymn = _local_task(db, ministry, todo, "Hymn")
        carol = _local_task(db, ministry, todo, "Carol")
        db.remote["card-hymn"] = _remote_card("card-hymn", "Hymn from Trello")
        db.remote["card-carol"] = _remote_card("card-carol", "Carol")
        db.remote["card-skip"] = _remote_card("card-skip", "Skip me")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {
            "mode": "import",
            "baseline": "trello",
            "decisions": [
                {"trello_card_id": "card-hymn", "local_task_id": hymn.id, "action": "link", "baseline": "trello"},
                {"trello_card_id": "card-carol", "action": "keep_both"},
                {"trello_card_id": "card-skip", "action": "exclude"},
            ],
        })
        assert any(item.get("action") == "link" for item in preview["updates"])
        job = _activate(db, created, preview)
        assert job["status"] == "done"
        db.refresh(hymn)
        assert hymn.title == "Hymn from Trello"
        links = {row.trello_card_id: row.task_id for row in db.scalars(select(TrelloTaskMapping))}
        assert links["card-hymn"] == hymn.id
        assert "card-carol" in links
        assert links["card-carol"] != carol.id
        assert "card-skip" not in links
        assert db.scalar(select(func.count()).select_from(TaskCard).where(TaskCard.title == "Carol")) == 2
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        assert mapping_row.status == "active"
        assert "card-skip" in (mapping_row.excluded_card_ids or [])


def test_activation_revalidates_preview(db):
    with tenant_context(CITY):
        _ministry, _todo, _doing, created = _ready_board(db)
        db.remote["card-1"] = _remote_card("card-1", "One")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "import"})
        db.remote["card-2"] = _remote_card("card-2", "Two")
        with pytest.raises(HTTPException) as changed:
            initial.activate_mapping(db, ACTOR, created["id"], {"preview_id": preview["preview_id"]})
        assert changed.value.status_code == 409
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        assert mapping_row.status == "draft"


def test_webhook_registers_before_snapshot_and_buffers_events(db):
    with tenant_context(CITY):
        ministry, todo, _doing, created = _ready_board(db)
        db.remote["card-1"] = _remote_card("card-1", "Imported")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "import"})
        job = initial.activate_mapping(db, ACTOR, created["id"], {"preview_id": preview["preview_id"]})
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        assert mapping_row.status == "importing"
        assert db.hooks
        registration = db.scalar(select(TrelloWebhookRegistration))
        assert registration is not None
        assert registration.status == "active"
        db.remote["card-live"] = _remote_card("card-live", "During import")
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-live",
            payload={"action_type": "createCard", "card_id": "card-live"}, status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "held"
        inbox = db.scalar(select(TrelloSyncInbox))
        assert inbox.status == "held"
        assert inbox.last_error == "importing"
        assert db.scalar(select(TaskCard).where(TaskCard.title == "During import")) is None
        polled = initial.get_job(db, job["id"])
        assert polled["status"] in {"pending", "running"}
        assert "progress" in polled
        assert worker.process_run_one(db) == "done"
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        assert mapping_row.status == "active"
        assert db.scalar(select(TaskCard).where(TaskCard.title == "Imported")) is not None
        assert db.scalar(select(TaskCard).where(TaskCard.title == "During import")) is not None
        db.refresh(inbox)
        assert inbox.status == "done"
        done = initial.get_job(db, job["id"])
        assert done["status"] == "done"
        assert done["progress"]["done"] >= 1


def test_partial_import_resumes_without_duplicates(db, monkeypatch):
    with tenant_context(CITY):
        ministry, _todo, _doing, created = _ready_board(db)
        db.remote["card-a"] = _remote_card("card-a", "Alpha")
        db.remote["card-b"] = _remote_card("card-b", "Beta")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "import"})
        job = initial.activate_mapping(db, ACTOR, created["id"], {"preview_id": preview["preview_id"]})
        calls = {"n": 0}
        original = initial._import_card

        def flaky(db_session, mapping_row, card, preview_row, at):
            calls["n"] += 1
            if calls["n"] == 2:
                raise HTTPException(503, "Trello unavailable")
            return original(db_session, mapping_row, card, preview_row, at)

        monkeypatch.setattr(initial, "_import_card", flaky)
        assert worker.process_run_one(db) == "pending"
        run = db.get(TrelloSyncRun, UUID(job["id"]))
        assert run.status == "pending"
        assert run.checkpoint.get("done_cards")
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        assert mapping_row.status == "importing"
        first_count = db.scalar(select(func.count()).select_from(TaskCard))
        monkeypatch.setattr(initial, "_import_card", original)
        assert worker.process_run_one(db) == "done"
        assert db.scalar(select(func.count()).select_from(TaskCard)) == first_count + 1
        titles = sorted(db.scalars(select(TaskCard.title)))
        assert titles == ["Alpha", "Beta"]
        assert db.scalar(select(func.count()).select_from(TrelloTaskMapping)) == 2


def test_new_only_stores_cutoff_and_skips_historical_cards(db):
    with tenant_context(CITY):
        ministry, todo, _doing, created = _ready_board(db)
        db.remote["card-old"] = _remote_card("card-old", "Historical")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "new_only"})
        assert any(item.get("reason") == "new_only" for item in preview["exclusions"])
        _activate(db, created, preview)
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        assert mapping_row.status == "active"
        assert mapping_row.activation_cutoff is not None
        assert "card-old" in (mapping_row.historical_card_ids or [])
        assert db.scalar(select(TaskCard).where(TaskCard.title == "Historical")) is None
        db.remote["card-new"] = _remote_card("card-new", "Fresh")
        job = initial.request_reconcile(db, ACTOR, created["id"], {"full": True})
        assert job["status"] == "pending"
        assert worker.process_run_one(db) == "done"
        assert db.scalar(select(TaskCard).where(TaskCard.title == "Historical")) is None
        assert db.scalar(select(TaskCard).where(TaskCard.title == "Fresh")) is not None
        registration = db.scalar(select(TrelloWebhookRegistration))
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-old",
            payload={"action_type": "updateCard", "card_id": "card-old"}, status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "ignored"
        assert db.scalar(select(TaskCard).where(TaskCard.title == "Historical")) is None


def test_incomplete_fetch_does_not_delete_mapped_tasks(db, monkeypatch):
    with tenant_context(CITY):
        ministry, todo, _doing, created = _ready_board(db)
        db.remote["card-1"] = _remote_card("card-1", "Keep")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "import"})
        _activate(db, created, preview)
        card = db.scalar(select(TaskCard).where(TaskCard.title == "Keep"))
        assert card is not None

        def boom(token, board_id):
            raise HTTPException(503, "Trello unavailable")

        monkeypatch.setattr(client, "list_board_cards", boom)
        job = initial.request_reconcile(db, ACTOR, created["id"], {"full": True})
        assert worker.process_run_one(db) == "pending"
        db.refresh(card)
        assert card.title == "Keep"
        assert db.scalar(select(TrelloTaskMapping).where(TrelloTaskMapping.trello_card_id == "card-1")) is not None
        run = db.get(TrelloSyncRun, UUID(job["id"]))
        assert run.status == "pending"
        assert "unchanged" in (run.last_error or "")


def test_permission_loss_does_not_delete_mapped_tasks(db, monkeypatch):
    with tenant_context(CITY):
        _ministry, _todo, _doing, created = _ready_board(db)
        db.remote["card-1"] = _remote_card("card-1", "Keep")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "import"})
        _activate(db, created, preview)
        card = db.scalar(select(TaskCard).where(TaskCard.title == "Keep"))

        def denied(token, board_id):
            raise HTTPException(409, "Reauthorise Trello")

        monkeypatch.setattr(client, "list_board_cards", denied)
        initial.request_reconcile(db, ACTOR, created["id"], {"full": False})
        assert worker.process_run_one(db) == "pending"
        db.refresh(card)
        assert card.title == "Keep"
        assert db.get(TaskCard, card.id) is not None


def test_missing_card_after_complete_fetch_is_not_deleted(db):
    with tenant_context(CITY):
        _ministry, _todo, _doing, created = _ready_board(db)
        db.remote["card-1"] = _remote_card("card-1", "Keep")
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "import"})
        _activate(db, created, preview)
        card = db.scalar(select(TaskCard).where(TaskCard.title == "Keep"))
        db.remote.pop("card-1")
        job = initial.request_reconcile(db, ACTOR, created["id"], {"full": True})
        assert worker.process_run_one(db) == "done"
        db.refresh(card)
        assert card.title == "Keep"
        done = initial.get_job(db, job["id"])
        assert done["progress"]["missing"] == 1
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        paused = initial.pause_mapping(db, created["id"])
        assert paused["status"] == "paused"
        resumed = initial.resume_mapping(db, created["id"])
        assert resumed["status"] == "active"
        assert mapping_row.id == UUID(created["id"])

def test_paused_reconciliation_not_claimed_and_running_job_has_lease(db):
    with tenant_context(CITY):
        _ministry, _todo, _doing, created = _ready_board(db)
        preview = initial.preview_mapping(db, ACTOR, created["id"], {"mode": "import"})
        _activate(db, created, preview)
        job = initial.request_reconcile(db, ACTOR, created["id"], {"full": True})
        initial.pause_mapping(db, created["id"])
        assert initial.claim_run(db) is None
        initial.resume_mapping(db, created["id"])
        claimed = initial.claim_run(db)
        assert str(claimed.id) == job["id"]
        assert claimed.claim_token
        assert initial.claim_run(db) is None
        assert initial.process_run(db, claimed) == "done"
