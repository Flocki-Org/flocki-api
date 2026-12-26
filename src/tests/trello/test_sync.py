"""Transactional outbox, webhook inbox, leases, and Phase 3 worker holds."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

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
from src.app.model_registry import import_all_models
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.trello import client, mapping, oauth, service, webhooks, worker
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloConnection,
    TrelloSyncInbox,
    TrelloSyncOutbox,
    TrelloWebhookRegistration,
)
from src.app.trello.outbox import enqueue_task_event

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
OTHER = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "active")
ACTOR = SimpleNamespace(id=7)
BOARD = "board-1"
SECRET = "trello-secret"


@pytest.fixture
def db(monkeypatch):
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TRELLO_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_ID", "trello-client")
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", SECRET)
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
    monkeypatch.setattr(client, "create_webhook", lambda token, **kwargs: {"id": "hook-1"})
    monkeypatch.setattr(client, "delete_webhook", lambda token, webhook_id: None)
    with Session(engine) as session:
        session.add_all([
            Tenant(id=CITY.id, slug=CITY.slug, status="active"),
            Tenant(id=OTHER.id, slug=OTHER.slug, status="active"),
        ])
        session.commit()
        yield session
    engine.dispose()


def _connect(db):
    started = service.start_authorisation(db, ACTOR)
    from urllib.parse import parse_qs, urlparse
    state = parse_qs(urlparse(started["url"]).query)["state"][0]
    return service.complete_callback(db, code="ok", state=state)


def _mapped_board(db):
    connected = _connect(db)
    ministry = Department(name="Music", tasks_enabled=True, active=True)
    db.add(ministry)
    db.flush()
    column = TaskColumn(ministry_id=ministry.id, name="To Do", marks_completed=False, position=0)
    db.add(column)
    db.commit()
    created = mapping.create_mapping(db, ACTOR, {
        "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
    })
    return connected, ministry, column, created


def _card(db, ministry, column, title="Hymn"):
    card = TaskCard(ministry_id=ministry.id, column_id=column.id, title=title, description="",
                    position=0, created_by=1, version=1)
    db.add(card)
    db.flush()
    return card


def test_rollback_creates_no_outbox_event(db):
    with tenant_context(CITY):
        _connected, ministry, column, _mapping = _mapped_board(db)
        card = _card(db, ministry, column)
        enqueue_task_event(db, card, "TASK_CREATED")
        db.rollback()
        assert db.scalar(select(TrelloSyncOutbox)) is None


def test_mapped_task_change_enqueues_and_coalesces_updates(db):
    with tenant_context(CITY):
        _connected, ministry, column, created = _mapped_board(db)
        card = _card(db, ministry, column)
        enqueue_task_event(db, card, "TASK_CREATED")
        card.version = 2
        enqueue_task_event(db, card, "TASK_UPDATED")
        card.version = 3
        enqueue_task_event(db, card, "TASK_MOVED")
        enqueue_task_event(db, card, "TASK_COMMENT_ADDED", extra={"comment_id": 9})
        db.commit()
        rows = list(db.scalars(select(TrelloSyncOutbox).order_by(TrelloSyncOutbox.id)))
        assert [row.event_type for row in rows] == ["TASK_CREATED", "TASK_MOVED", "TASK_COMMENT_ADDED"]
        assert rows[1].local_version == 3
        assert rows[0].mapping_revision == created["mapping_revision"]
        assert "title" not in (rows[0].payload or {})


def test_unmapped_or_import_only_boards_do_not_enqueue(db):
    with tenant_context(CITY):
        ministry = Department(name="Youth", tasks_enabled=True, active=True)
        db.add(ministry)
        db.flush()
        column = TaskColumn(ministry_id=ministry.id, name="To Do", marks_completed=False, position=0)
        db.add(column)
        db.commit()
        card = _card(db, ministry, column)
        assert enqueue_task_event(db, card, "TASK_CREATED") is None
        connected = _connect(db)
        mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"], "ministry_id": ministry.id,
            "trello_board_id": BOARD, "direction": "import_only",
        })
        assert enqueue_task_event(db, card, "TASK_CREATED") is None


def test_webhook_signature_uses_raw_body_and_exact_callback(db, monkeypatch):
    body = b'{"action":{"id":"act-1","type":"updateCard","data":{"board":{"id":"board-1"},"card":{"id":"card-1"}}}}'
    callback = "https://flocki.test/webhooks/trello/abc"
    signature = webhooks.sign_webhook(body, callback, SECRET)
    assert webhooks.signatures_match(signature, body, callback)
    assert not webhooks.signatures_match(signature, body + b" ", callback)
    assert not webhooks.signatures_match(signature, body, callback + "/")
    registration = {
        "id": uuid4(),
        "tenant": CITY,
        "trello_board_id": BOARD,
        "callback_url": callback,
        "status": "active",
    }
    monkeypatch.setattr(webhooks, "SessionLocal", lambda: db)
    monkeypatch.setattr(webhooks, "bind_request_session", lambda session: None)
    monkeypatch.setattr(db, "close", lambda: None)
    first = webhooks.accept_webhook(registration, signature, body)
    second = webhooks.accept_webhook(registration, signature, body)
    assert first == {"ok": True, "duplicate": False}
    assert second == {"ok": True, "duplicate": True}
    assert db.scalar(select(TrelloSyncInbox)).action_id == "act-1"
    with pytest.raises(HTTPException) as bad:
        webhooks.accept_webhook(registration, "nope", body)
    assert bad.value.status_code == 401


def test_disconnected_registration_does_not_mutate_tasks(db):
    with tenant_context(CITY):
        connected, ministry, column, created = _mapped_board(db)
        card = _card(db, ministry, column)
        db.commit()
        registration = TrelloWebhookRegistration(
            id=uuid4(), tenant_id=CITY.id, connection_id=UUID(connected["id"]), board_mapping_id=UUID(created["id"]),
            trello_board_id=BOARD, callback_url="https://flocki.test/webhooks/trello/x", status="disconnected",
        )
        db.add(registration)
        db.flush()
        db.add(TrelloSyncInbox(registration_id=registration.id, action_id="act-2", payload={"card_id": "card-1"}, status="pending"))
        db.commit()
        assert worker.process_inbox_one(db) == "ignored"
        db.refresh(card)
        assert card.title == "Hymn"
        assert card.version == 1


def test_unmapped_outbound_create_is_skipped_without_a_default_list(db):
    with tenant_context(CITY):
        connected, ministry, column, created = _mapped_board(db)
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        mapping_row.status = "active"
        card = _card(db, ministry, column)
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        assert worker.process_outbox_one(db) == "skipped"
        row = db.scalar(select(TrelloSyncOutbox))
        assert row.status == "skipped"
        db.refresh(card)
        assert card.title == "Hymn"


def test_paused_jobs_are_not_dead_lettered(db):
    with tenant_context(CITY):
        connected, ministry, column, created = _mapped_board(db)
        mapping_row = db.get(TrelloBoardMapping, UUID(created["id"]))
        mapping_row.status = "paused"
        card = _card(db, ministry, column)
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        at = worker._now()
        for _ in range(leases.MAX_ATTEMPTS + 2):
            assert worker.process_outbox_one(db, at) == "held"
            row = db.scalar(select(TrelloSyncOutbox))
            assert row.status == "held"
            assert row.last_error == "paused"
            at = row.next_attempt


def test_held_lease_blocks_a_second_claim(db):
    with tenant_context(CITY):
        _connected, ministry, column, _created = _mapped_board(db)
        card = _card(db, ministry, column)
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        claimed = worker.claim_outbox(db)
        assert claimed is not None
        assert worker.claim_outbox(db) is None
        later = worker._now() + timedelta(seconds=leases.LEASE_SECONDS + 1)
        again = worker.claim_outbox(db, later)
        assert again is not None


def test_other_tenant_cannot_see_outbox_or_inbox(db):
    with tenant_context(CITY):
        _connected, ministry, column, _created = _mapped_board(db)
        card = _card(db, ministry, column)
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
    with tenant_context(OTHER):
        assert db.scalar(select(TrelloSyncOutbox)) is None
        assert db.scalar(select(TrelloSyncInbox)) is None
        assert db.scalar(select(TrelloBoardMapping)) is None
