"""Trello board and column mapping validation."""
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
from src.app.ministry_tasks.models import TaskColumn
from src.app.model_registry import import_all_models
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.trello import client, mapping, oauth, service
from src.app.trello.models import TrelloBoardMapping, TrelloBoardRegistry

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
OTHER = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "active")
ACTOR = SimpleNamespace(id=7)
BOARD = "board-1"
LISTS = [
    {"id": "list-ideas", "name": "Ideas", "closed": False, "pos": 1},
    {"id": "list-ready", "name": "Ready", "closed": False, "pos": 2},
    {"id": "list-doing", "name": "Doing", "closed": False, "pos": 3},
    {"id": "list-review", "name": "Review", "closed": False, "pos": 4},
    {"id": "list-done", "name": "Done", "closed": False, "pos": 5},
    {"id": "list-old", "name": "Archive", "closed": True, "pos": 6},
]


@pytest.fixture
def db(monkeypatch):
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TRELLO_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_ID", "trello-client")
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", "trello-secret")
    monkeypatch.setattr(oauth, "exchange_code", lambda **kwargs: {
        "access_token": "trello-access-token-value", "refresh_token": "trello-refresh-token-value", "expires_in": 3600,
        "scope": "read:board:trello write:board:trello offline_access",
    })
    monkeypatch.setattr(oauth, "fetch_member", lambda token: {"id": "member-1", "username": "church", "fullName": "Church"})
    monkeypatch.setattr(client, "list_member_boards", lambda token: [{
        "id": BOARD, "name": "Ops", "closed": False, "idOrganization": "org-1",
        "organization": {"id": "org-1", "name": "Parish"}, "url": "https://trello.test/b/ops",
    }])
    monkeypatch.setattr(client, "get_board", lambda token, board_id: {
        "id": board_id, "name": "Ops", "closed": False, "idOrganization": "org-1",
    })
    monkeypatch.setattr(client, "list_board_lists", lambda token, board_id: list(LISTS))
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


def _ministry(db, name="Music"):
    ministry = Department(name=name, tasks_enabled=True, active=True)
    db.add(ministry)
    db.flush()
    columns = [
        TaskColumn(ministry_id=ministry.id, name="To Do", marks_completed=False, position=0),
        TaskColumn(ministry_id=ministry.id, name="In Progress", marks_completed=False, position=1),
        TaskColumn(ministry_id=ministry.id, name="Done", marks_completed=True, position=2),
    ]
    db.add_all(columns)
    db.commit()
    return ministry, columns


def test_workspace_listing_uses_board_scopes_without_organization_scope(db):
    with tenant_context(CITY):
        connected = _connect(db)
        result = mapping.list_connection_boards(db, connected["id"])
    assert result["boards"][0]["id"] == BOARD
    assert result["workspaces"][0]["name"] == "Parish"
    assert "read:organization:trello" not in oauth.requested_scopes()


def test_create_mapping_uses_ids_and_claims_board(db):
    with tenant_context(CITY):
        connected = _connect(db)
        ministry, _columns = _ministry(db)
        created = mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"],
            "ministry_id": ministry.id,
            "trello_board_id": BOARD,
            "direction": "bidirectional",
        })
        assert created["trello_board_id"] == BOARD
        assert created["mapping_revision"] == 1
        assert created["columns"] == []
        workspace = mapping.mapping_workspace(db, created["id"])
        assert any(item["trello_list_id"] == "list-done" and item["reason"] == "name" for item in workspace["suggestions"])
        assert workspace["columns"] == []
        assert db.get(TrelloBoardRegistry, BOARD).mapping_id == UUID(created["id"])
        with pytest.raises(HTTPException) as duplicate:
            mapping.create_mapping(db, ACTOR, {
                "connection_id": connected["id"],
                "ministry_id": ministry.id,
                "trello_board_id": BOARD,
            })
        assert duplicate.value.status_code == 409


def test_many_to_one_mapping_and_default_outbound(db):
    with tenant_context(CITY):
        connected = _connect(db)
        ministry, columns = _ministry(db)
        created = mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
        })
        todo, doing, done = columns
        saved = mapping.save_column_mappings(db, created["id"], {
            "mapping_revision": 1,
            "mappings": [
                {"trello_list_id": "list-ideas", "local_column_id": todo.id, "inbound_enabled": True, "outbound_enabled": False},
                {"trello_list_id": "list-ready", "local_column_id": todo.id, "inbound_enabled": True, "outbound_enabled": True, "default_outbound": True},
                {"trello_list_id": "list-doing", "local_column_id": doing.id, "inbound_enabled": True, "outbound_enabled": True, "default_outbound": True},
                {"trello_list_id": "list-review", "local_column_id": doing.id, "inbound_enabled": True, "outbound_enabled": False},
                {"trello_list_id": "list-done", "local_column_id": done.id, "inbound_enabled": True, "outbound_enabled": True, "default_outbound": True},
            ],
        })
        assert saved["mapping_revision"] == 2
        assert {item["id"] for item in saved["unmapped_lists"]} == {"list-old"}
        assert saved["unmapped_columns"] == []
        suggested_ids = {(item["local_column_id"], item["trello_list_id"]) for item in saved["suggestions"]}
        assert (done.id, "list-done") in suggested_ids
        workspace = mapping.mapping_workspace(db, created["id"])
        assert workspace["suggestions"]
        assert all(item["reason"] == "name" for item in workspace["suggestions"])


def test_mapping_validation_rejects_duplicate_inbound_and_closed_outbound(db):
    with tenant_context(CITY):
        connected = _connect(db)
        ministry, columns = _ministry(db)
        created = mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
        })
        todo, _doing, done = columns
        with pytest.raises(HTTPException) as duplicate:
            mapping.save_column_mappings(db, created["id"], {"mappings": [
                {"trello_list_id": "list-ready", "local_column_id": todo.id, "inbound_enabled": True},
                {"trello_list_id": "list-ready", "local_column_id": done.id, "inbound_enabled": True},
            ]})
        assert duplicate.value.status_code == 422
        with pytest.raises(HTTPException) as closed:
            mapping.save_column_mappings(db, created["id"], {"mappings": [
                {"trello_list_id": "list-old", "local_column_id": done.id, "inbound_enabled": False,
                 "outbound_enabled": True, "default_outbound": True},
            ]})
        assert closed.value.status_code == 422
        with pytest.raises(HTTPException) as defaults:
            mapping.save_column_mappings(db, created["id"], {"mappings": [
                {"trello_list_id": "list-ready", "local_column_id": todo.id, "inbound_enabled": True,
                 "outbound_enabled": True, "default_outbound": True},
                {"trello_list_id": "list-ideas", "local_column_id": todo.id, "inbound_enabled": True,
                 "outbound_enabled": True, "default_outbound": True},
                {"trello_list_id": "list-done", "local_column_id": done.id, "inbound_enabled": True,
                 "outbound_enabled": True, "default_outbound": True},
            ]})
        assert defaults.value.status_code == 422


def test_stale_revision_and_direction_rules(db):
    with tenant_context(CITY):
        connected = _connect(db)
        ministry, columns = _ministry(db)
        created = mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"], "ministry_id": ministry.id,
            "trello_board_id": BOARD, "direction": "import_only",
        })
        todo, _doing, done = columns
        with pytest.raises(HTTPException) as outbound:
            mapping.save_column_mappings(db, created["id"], {"mappings": [
                {"trello_list_id": "list-ready", "local_column_id": todo.id, "inbound_enabled": True,
                 "outbound_enabled": True, "default_outbound": True},
            ]})
        assert outbound.value.status_code == 422
        mapping.save_column_mappings(db, created["id"], {"mappings": [
            {"trello_list_id": "list-ready", "local_column_id": todo.id, "inbound_enabled": True},
            {"trello_list_id": "list-done", "local_column_id": done.id, "inbound_enabled": True},
        ]})
        with pytest.raises(HTTPException) as stale:
            mapping.save_column_mappings(db, created["id"], {
                "mapping_revision": 1,
                "mappings": [{"trello_list_id": "list-ready", "local_column_id": todo.id}],
            })
        assert stale.value.status_code == 409


def test_other_tenant_cannot_see_or_claim_mapped_board(db):
    with tenant_context(CITY):
        connected = _connect(db)
        ministry, _columns = _ministry(db)
        mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
        })
    with tenant_context(OTHER):
        assert mapping.list_mappings(db)["items"] == []
        connected = _connect(db)
        ministry, _columns = _ministry(db, "Other")
        with pytest.raises(HTTPException) as taken:
            mapping.create_mapping(db, ACTOR, {
                "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
            })
        assert taken.value.status_code == 409


def test_unlink_releases_board_claim(db):
    with tenant_context(CITY):
        connected = _connect(db)
        ministry, _columns = _ministry(db)
        created = mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
        })
        mapping.delete_mapping(db, created["id"])
        assert db.get(TrelloBoardRegistry, BOARD) is None
        again = mapping.create_mapping(db, ACTOR, {
            "connection_id": connected["id"], "ministry_id": ministry.id, "trello_board_id": BOARD,
        })
        assert again["status"] == "draft"
        assert db.scalar(select(TrelloBoardMapping).where(TrelloBoardMapping.status == "draft")) is not None
