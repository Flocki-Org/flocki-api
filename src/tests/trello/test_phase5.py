"""Phase 5 people mappings, append-only comments, and notification behaviour."""
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.database import Base
from src.app.departments.models.database.models import Department, DepartmentPerson
from src.app.domain_events import outbox as leases
from src.app.domain_events.column_rules import ENTER
from src.app.domain_events.models import DomainEvent
from src.app.domain_events.registry import seed_catalogue
from src.app.ministry_tasks.models import TaskCard, TaskColumn, TaskComment
from src.app.ministry_tasks.router import assigned_ministry_tasks
from src.app.ministry_tasks.service import add_comment
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Person
from src.app.tenancy.classification import CITYCHURCH_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.trello import client, mapping, oauth, people, service, sync, worker
from src.app.trello.client import UncertainTrelloResult
from src.app.trello.models import (
    TrelloCommentMapping,
    TrelloMemberMapping,
    TrelloSyncInbox,
    TrelloSyncOutbox,
    TrelloTaskMapping,
    TrelloWebhookRegistration,
)
from src.app.trello.outbox import enqueue_task_event, restore_notifications, suppress_notifications

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
ACTOR = SimpleNamespace(id=7)
BOARD = "board-1"
LISTS = [
    {"id": "list-ideas", "name": "Ideas", "closed": False, "pos": 1},
    {"id": "list-ready", "name": "Ready", "closed": False, "pos": 2},
    {"id": "list-doing", "name": "Doing", "closed": False, "pos": 3},
    {"id": "list-done", "name": "Done", "closed": False, "pos": 5},
]
MEMBERS = [
    {"id": "member-ada", "username": "ada", "fullName": "Ada Lovelace"},
    {"id": "member-guest", "username": "guest", "fullName": "Guest"},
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
    monkeypatch.setattr(client, "list_board_members", lambda token, board_id: [dict(item) for item in MEMBERS])
    remote = {}
    comments = {}
    creates = []
    comment_posts = []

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
        comments[card_id] = []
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

    def add_card_member(token, card_id, member_id):
        members = remote[card_id].setdefault("idMembers", [])
        if member_id not in members:
            members.append(member_id)

    def remove_card_member(token, card_id, member_id):
        remote[card_id]["idMembers"] = [item for item in remote[card_id].get("idMembers") or [] if item != member_id]

    def add_card_comment(token, card_id, text):
        comment_posts.append({"card_id": card_id, "text": text})
        action_id = f"comment-{len(comment_posts)}"
        comments.setdefault(card_id, []).append({
            "id": action_id, "data": {"text": text},
            "memberCreator": {"id": "member-1", "fullName": "Church", "username": "church"},
        })
        return {"id": action_id}

    def list_card_comments(token, card_id):
        return [dict(item) for item in comments.get(card_id, [])]

    def list_list_cards(token, list_id):
        return [dict(card) for card in remote.values() if card.get("idList") == list_id]

    monkeypatch.setattr(client, "get_card", get_card)
    monkeypatch.setattr(client, "create_card", create_card)
    monkeypatch.setattr(client, "update_card", update_card)
    monkeypatch.setattr(client, "list_list_cards", list_list_cards)
    monkeypatch.setattr(client, "add_card_member", add_card_member)
    monkeypatch.setattr(client, "remove_card_member", remove_card_member)
    monkeypatch.setattr(client, "add_card_comment", add_card_comment)
    monkeypatch.setattr(client, "list_card_comments", list_card_comments)
    with Session(engine) as session:
        session.add(Tenant(id=CITY.id, slug=CITY.slug, status="active"))
        seed_catalogue(session)
        session.commit()
        session.remote = remote
        session.comments = comments
        session.creates = creates
        session.comment_posts = comment_posts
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
    ada = Person(first_name="Ada", last_name="Lovelace", email="ada@example.com")
    guest = Person(first_name="Guest", last_name="Local", email="guest@example.com")
    db.add_all([ada, guest])
    db.flush()
    db.add_all([
        DepartmentPerson(department_id=ministry.id, person_id=ada.id),
        DepartmentPerson(department_id=ministry.id, person_id=guest.id),
    ])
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
    return ministry, todo, doing, done, created, ada, guest


def _registration(db, created):
    registration = TrelloWebhookRegistration(
        id=UUID(created["id"]), tenant_id=CITY.id, connection_id=UUID(created["connection_id"]),
        board_mapping_id=UUID(created["id"]), trello_board_id=BOARD,
        callback_url="https://flocki.test/webhooks/trello/x", status="active",
    )
    db.add(registration)
    db.flush()
    return registration


def _confirm_ada(db, created, ada):
    return people.save_member_mappings(db, ACTOR, created["id"], {
        "mappings": [{"person_id": ada.id, "trello_member_id": "member-ada"}],
    })


def test_member_workspace_does_not_suggest_name_matches(db):
    with tenant_context(CITY):
        _ministry, _todo, _doing, _done, created, ada, _guest = _ready_board(db)
        workspace = people.member_workspace(db, created["id"])
        assert workspace["suggestions"] == []
        assert {person["id"] for person in workspace["people"]} >= {ada.id}
        assert {member["id"] for member in workspace["members"]} == {"member-ada", "member-guest"}
        assert all("email" not in member for member in workspace["members"])
        saved = _confirm_ada(db, created, ada)
        assert saved["mappings"] == [{"person_id": ada.id, "trello_member_id": "member-ada"}]
        assert db.scalar(select(func.count()).select_from(Person)) == 2
        with pytest.raises(HTTPException) as error:
            people.save_member_mappings(db, ACTOR, created["id"], {
                "mappings": [{"person_id": 999, "trello_member_id": "member-guest"}],
            })
        assert error.value.status_code == 422


def test_imported_assignment_appears_in_my_tasks(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created, ada, _guest = _ready_board(db)
        _confirm_ada(db, created, ada)
        db.remote["card-in"] = {
            "id": "card-in", "name": "Imported", "desc": "", "due": None,
            "dueComplete": False, "idList": "list-ideas", "idBoard": BOARD, "closed": False, "pos": 10,
            "idMembers": ["member-ada", "unmapped-member"], "dateLastActivity": "2026-12-26T11:00:00.000Z",
        }
        registration = _registration(db, created)
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-assign",
            payload={"action_type": "createCard", "card_id": "card-in"}, status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "done"
        card = db.scalar(select(TaskCard).where(TaskCard.title == "Imported"))
        assert card.assignee_person_id == ada.id
        link = db.scalar(select(TrelloTaskMapping).where(TrelloTaskMapping.trello_card_id == "card-in"))
        assert link.preserved_member_ids == ["unmapped-member"]
        tasks = assigned_ministry_tasks(db, SimpleNamespace(person_id=ada.id, user_id=1), False)
        assert [item["id"] for item in tasks] == [card.id]
        assert card.column_id == todo.id
        assert ministry.id == card.ministry_id


def test_unmapped_local_assignee_and_trello_members_are_preserved(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created, ada, guest = _ready_board(db)
        _confirm_ada(db, created, ada)
        card = TaskCard(
            ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
            assignee_person_id=guest.id, position=0, created_by=1, version=1,
        )
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        assert worker.process_outbox_one(db) == "done"
        link = db.scalar(select(TrelloTaskMapping))
        assert db.remote[link.trello_card_id]["idMembers"] == ["unmapped-member"]
        db.refresh(card)
        assert card.assignee_person_id == guest.id

        db.remote["card-keep"] = {
            "id": "card-keep", "name": "Keep", "desc": "", "due": None,
            "dueComplete": False, "idList": "list-ideas", "idBoard": BOARD, "closed": False, "pos": 11,
            "idMembers": ["member-ada", "unmapped-member"], "dateLastActivity": "2026-12-26T11:00:00.000Z",
        }
        kept = TaskCard(
            ministry_id=ministry.id, column_id=todo.id, title="Keep", description="",
            assignee_person_id=guest.id, position=1, created_by=1, version=1,
        )
        db.add(kept)
        db.flush()
        db.add(TrelloTaskMapping(
            board_mapping_id=UUID(created["id"]), task_id=kept.id, trello_card_id="card-keep",
            trello_list_id="list-ideas", snapshot={"title": "Keep", "column_id": todo.id, "assignee_person_id": guest.id},
            status="linked",
        ))
        registration = _registration(db, created)
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-keep",
            payload={"action_type": "addMemberToCard", "card_id": "card-keep"}, status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "done"
        db.refresh(kept)
        assert kept.assignee_person_id == guest.id
        assert "unmapped-member" in db.remote["card-keep"]["idMembers"]


def test_outbound_assignment_updates_mapped_member_only(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created, ada, _guest = _ready_board(db)
        _confirm_ada(db, created, ada)
        card = TaskCard(
            ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
            position=0, created_by=1, version=1,
        )
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        worker.process_outbox_one(db)
        card.assignee_person_id = ada.id
        card.version = 2
        enqueue_task_event(db, card, "TASK_ASSIGNEES_CHANGED")
        db.commit()
        assert worker.process_outbox_one(db) == "done"
        link = db.scalar(select(TrelloTaskMapping))
        assert set(db.remote[link.trello_card_id]["idMembers"]) == {"member-ada", "unmapped-member"}
        assert link.preserved_member_ids == ["unmapped-member"]


def test_comments_are_append_only_with_original_attribution(db):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created, _ada, _guest = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        worker.process_outbox_one(db)
        add_comment(db, task_id=card.id, actor_id=7, author="Ada Lovelace", body="Need a key change")
        assert worker.process_outbox_one(db) == "done"
        assert len(db.comment_posts) == 1
        assert db.comment_posts[0]["card_id"] == "card-1"
        assert sync.without_marker(db.comment_posts[0]["text"]) == "Ada Lovelace: Need a key change"
        mapping_row = db.scalar(select(TrelloCommentMapping))
        assert mapping_row.trello_action_id == "comment-1"
        assert mapping_row.status == "linked"

        link = db.scalar(select(TrelloTaskMapping))
        db.comments[link.trello_card_id].append({
            "id": "act-comment",
            "data": {"text": "From the board"},
            "memberCreator": {"id": "member-ada", "fullName": "Ada Lovelace", "username": "ada"},
        })
        registration = _registration(db, created)
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-comment",
            payload={"action_type": "commentCard", "card_id": link.trello_card_id, "comment_id": "act-comment"},
            status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "done"
        inbound = db.scalar(select(TaskComment).where(TaskComment.body == "From the board"))
        assert inbound.author == "Ada Lovelace (Trello)"
        assert inbound.actor == 7
        assert db.scalar(select(func.count()).select_from(TaskComment)) == 2
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-edit",
            payload={"action_type": "updateComment", "card_id": link.trello_card_id, "comment_id": "act-comment"},
            status="pending",
        ))
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-delete",
            payload={"action_type": "deleteComment", "card_id": link.trello_card_id, "comment_id": "act-comment"},
            status="pending",
        ))
        db.commit()
        assert worker.process_inbox_one(db) == "ignored"
        assert worker.process_inbox_one(db) == "ignored"
        db.refresh(inbound)
        assert inbound.body == "From the board"
        assert db.scalar(select(func.count()).select_from(TaskComment)) == 2
        assert db.scalar(select(TrelloSyncOutbox).where(TrelloSyncOutbox.event_type == "TASK_COMMENT_ADDED", TrelloSyncOutbox.status == "pending")) is None


def test_uncertain_comment_create_pauses_and_is_not_retried(db, monkeypatch):
    with tenant_context(CITY):
        ministry, todo, _doing, _done, created, _ada, _guest = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        worker.process_outbox_one(db)
        add_comment(db, task_id=card.id, actor_id=7, author="Ada Lovelace", body="Hold this")
        calls = {"n": 0}

        def boom(*args, **kwargs):
            calls["n"] += 1
            raise UncertainTrelloResult("unknown")

        monkeypatch.setattr(client, "add_card_comment", boom)
        assert worker.process_outbox_one(db) == "held"
        row = db.scalar(select(TrelloCommentMapping))
        assert row.status == "uncertain_create"
        assert row.trello_action_id is None
        outbox = db.scalar(select(TrelloSyncOutbox).where(TrelloSyncOutbox.event_type == "TASK_COMMENT_ADDED"))
        assert outbox.last_error == "uncertain_create"
        outbox.status = "pending"
        outbox.next_attempt = worker._now()
        outbox.lease_expires_at = None
        db.commit()
        assert worker.process_outbox_one(db) == "held"
        assert calls["n"] == 1


def test_inbound_column_change_notifies_and_replay_does_not(db):
    with tenant_context(CITY):
        ministry, todo, doing, _done, created, _ada, _guest = _ready_board(db)
        card = TaskCard(ministry_id=ministry.id, column_id=todo.id, title="Hymn", description="",
                        position=0, created_by=1, version=1)
        db.add(card)
        db.flush()
        enqueue_task_event(db, card, "TASK_CREATED")
        db.commit()
        worker.process_outbox_one(db)
        link = db.scalar(select(TrelloTaskMapping))
        db.remote[link.trello_card_id]["idList"] = "list-doing"
        db.remote[link.trello_card_id]["name"] = "Hymn"
        registration = _registration(db, created)
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-move",
            payload={"action_type": "updateCard", "card_id": link.trello_card_id}, status="pending",
        ))
        db.commit()
        before = db.scalar(select(func.count()).select_from(DomainEvent).where(DomainEvent.event_type == ENTER)) or 0
        assert worker.process_inbox_one(db) == "done"
        db.refresh(card)
        assert card.column_id == doing.id
        after = db.scalar(select(func.count()).select_from(DomainEvent).where(DomainEvent.event_type == ENTER))
        assert after == before + 1
        inbox = db.scalar(select(TrelloSyncInbox).where(TrelloSyncInbox.action_id == "act-move"))
        inbox.status = "pending"
        inbox.next_attempt = worker._now()
        inbox.lease_expires_at = None
        db.commit()
        assert worker.process_inbox_one(db) == "done"
        replayed = db.scalar(select(func.count()).select_from(DomainEvent).where(DomainEvent.event_type == ENTER))
        assert replayed == after

        db.remote["card-bulk"] = {
            "id": "card-bulk", "name": "Bulk", "desc": "", "due": None,
            "dueComplete": False, "idList": "list-ideas", "idBoard": BOARD, "closed": False, "pos": 12,
            "idMembers": [], "dateLastActivity": "2026-12-26T11:00:00.000Z",
        }
        db.add(TrelloSyncInbox(
            registration_id=registration.id, action_id="act-bulk",
            payload={"action_type": "createCard", "card_id": "card-bulk"}, status="pending",
        ))
        db.commit()
        token = suppress_notifications()
        try:
            assert worker.process_inbox_one(db) == "done"
        finally:
            restore_notifications(token)
        bulk = db.scalar(select(func.count()).select_from(DomainEvent).where(DomainEvent.event_type == ENTER))
        assert bulk == after
        assert db.scalar(select(TaskCard).where(TaskCard.title == "Bulk")) is not None
        assert db.scalar(select(TrelloMemberMapping)) is None
