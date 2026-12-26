"""Trello OAuth state, encrypted tokens, refresh, and connection lifecycle."""
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.trello import crypto, oauth, service
from src.app.trello.models import TrelloConnection, TrelloOAuthState

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
OTHER = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "active")
DEMO = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active", True)
ACTOR = SimpleNamespace(id=7)
ACCESS = "trello-access-token-value"
REFRESH = "trello-refresh-token-value"
ACCESS2 = "trello-access-token-rotated"
REFRESH2 = "trello-refresh-token-rotated"


@pytest.fixture
def db(monkeypatch):
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TRELLO_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_ID", "trello-client")
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", "trello-secret")
    monkeypatch.setenv("FLOCKI_DEV_API_ORIGIN", "https://flocki.test")
    issued = {"access": ACCESS, "refresh": REFRESH, "member": "member-1"}

    def exchange_code(*, code, verifier, redirect):
        exchange_code.calls.append((code, verifier, redirect))
        if code == "bad":
            raise HTTPException(422, "Trello authorisation failed")
        return {
            "access_token": issued["access"],
            "refresh_token": issued["refresh"],
            "expires_in": 3600,
            "scope": "read:board:trello write:board:trello offline_access",
        }

    def refresh_tokens(refresh_token):
        refresh_tokens.calls.append(refresh_token)
        if refresh_token != issued["refresh"]:
            raise HTTPException(422, "Trello authorisation failed")
        issued["access"] = ACCESS2
        issued["refresh"] = REFRESH2
        return {
            "access_token": ACCESS2,
            "refresh_token": REFRESH2,
            "expires_in": 3600,
            "scope": "read:board:trello write:board:trello offline_access",
        }

    def fetch_member(access_token):
        fetch_member.calls.append(access_token)
        return {"id": issued["member"], "username": "churchbot", "fullName": "Church Board"}

    exchange_code.calls = []
    refresh_tokens.calls = []
    fetch_member.calls = []
    monkeypatch.setattr(oauth, "exchange_code", exchange_code)
    monkeypatch.setattr(oauth, "refresh_tokens", refresh_tokens)
    monkeypatch.setattr(oauth, "fetch_member", fetch_member)
    with Session(engine) as session:
        session.add_all([
            Tenant(id=CITY.id, slug=CITY.slug, status="active"),
            Tenant(id=OTHER.id, slug=OTHER.slug, status="active"),
        ])
        session.commit()
        session.issued = issued
        session.exchange_code = exchange_code
        session.refresh_tokens = refresh_tokens
        yield session
    engine.dispose()


def _authorise(db, actor=ACTOR):
    started = service.start_authorisation(db, actor)
    state = parse_qs(urlparse(started["url"]).query)["state"][0]
    return started, state


def test_authorize_url_uses_pkce_and_required_scopes(db):
    with tenant_context(CITY):
        started, state = _authorise(db)
    query = parse_qs(urlparse(started["url"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["response_type"] == ["code"]
    assert query["prompt"] == ["consent"]
    scopes = set(query["scope"][0].split())
    assert scopes == {"read:board:trello", "write:board:trello", "offline_access"}
    assert "read:member:trello" not in started["url"]
    assert "read:organization:trello" not in started["url"]
    assert "code_verifier" not in started["url"]
    row = db.scalar(select(TrelloOAuthState))
    assert row.initiated_by == ACTOR.id
    assert crypto.decrypt_secret(row.code_verifier_encrypted, row.key_version)
    assert state not in (row.state_hash or "")
    connection = db.scalar(select(TrelloConnection))
    assert connection.status == "pending"
    assert ACCESS not in str(started)


def test_callback_stores_encrypted_tokens_and_hides_them(db):
    with tenant_context(CITY):
        started, state = _authorise(db)
        result = service.complete_callback(db, code="ok", state=state)
    assert result["status"] == "connected"
    assert result["member_id"] == "member-1"
    dumped = str(result)
    assert ACCESS not in dumped
    assert REFRESH not in dumped
    connection = db.scalar(select(TrelloConnection))
    assert ACCESS not in (connection.access_token_encrypted or "")
    assert REFRESH not in (connection.refresh_token_encrypted or "")
    assert crypto.decrypt_secret(connection.access_token_encrypted, connection.key_version) == ACCESS
    assert connection.key_version == crypto.CURRENT_KEY_VERSION
    pending = db.scalar(select(TrelloOAuthState))
    assert pending.consumed_at is not None


def test_callback_state_is_single_use_and_expires(db):
    with tenant_context(CITY):
        started, state = _authorise(db)
        service.complete_callback(db, code="ok", state=state)
        with pytest.raises(HTTPException) as reused:
            service.complete_callback(db, code="ok", state=state)
        assert reused.value.status_code == 422
        started, state = _authorise(db)
        row = db.scalar(select(TrelloOAuthState).where(TrelloOAuthState.consumed_at.is_(None)))
        row.expires_at = service._now() - timedelta(seconds=1)
        db.commit()
        with pytest.raises(HTTPException) as expired:
            service.complete_callback(db, code="ok", state=state)
        assert expired.value.status_code == 422


def test_callback_rejects_foreign_tenant_state(db):
    with tenant_context(CITY):
        started, state = _authorise(db)
    with tenant_context(OTHER):
        with pytest.raises(HTTPException) as error:
            service.complete_callback(db, code="ok", state=state)
        assert error.value.status_code == 422
        assert db.scalar(select(TrelloConnection)) is None


def test_refresh_rotates_tokens_and_serial_reuse_fails_closed(db):
    with tenant_context(CITY):
        started, state = _authorise(db)
        connected = service.complete_callback(db, code="ok", state=state)
        connection = db.scalar(select(TrelloConnection))
        connection.access_expires_at = service._now() - timedelta(seconds=5)
        db.commit()
        refreshed = service.refresh_connection(db, connected["id"], force=True)
        assert refreshed["status"] == "connected"
        assert ACCESS2 not in str(refreshed)
        stored = db.scalar(select(TrelloConnection))
        assert crypto.decrypt_secret(stored.access_token_encrypted, stored.key_version) == ACCESS2
        db.refresh_tokens.calls.clear()
        db.issued["refresh"] = "already-used"
        with pytest.raises(HTTPException) as error:
            service.refresh_connection(db, connected["id"], force=True)
        assert error.value.status_code == 409
        stored = db.scalar(select(TrelloConnection))
        assert stored.status == "reauthorisation_required"
        assert stored.access_token_encrypted is None


def test_reauthorise_revoke_disconnect_and_pause(db):
    with tenant_context(CITY):
        started, state = _authorise(db)
        connected = service.complete_callback(db, code="ok", state=state)
        paused = service.pause_connection(db, ACTOR, connected["id"])
        assert paused["status"] == "paused"
        resumed = service.resume_connection(db, ACTOR, connected["id"])
        assert resumed["status"] == "connected"
        restarted = service.reauthorise(db, ACTOR, connected["id"])
        assert restarted["connection_id"] == connected["id"]
        new_state = parse_qs(urlparse(restarted["url"]).query)["state"][0]
        db.issued["access"] = ACCESS
        db.issued["refresh"] = REFRESH
        again = service.complete_callback(db, code="ok", state=new_state)
        assert again["status"] == "connected"
        revoked = service.revoke_connection(db, ACTOR, connected["id"])
        assert revoked["status"] == "reauthorisation_required"
        stored = db.scalar(select(TrelloConnection))
        assert stored.access_token_encrypted is None
        disconnected = service.disconnect_connection(db, ACTOR, connected["id"])
        assert disconnected["status"] == "disconnected"
        stored = db.scalar(select(TrelloConnection))
        assert stored.refresh_token_encrypted is None


def test_demo_tenant_cannot_start_trello(db):
    with tenant_context(DEMO):
        with pytest.raises(HTTPException) as error:
            service.start_authorisation(db, ACTOR)
        assert error.value.status_code == 409


def test_same_member_cannot_connect_twice(db):
    with tenant_context(CITY):
        started, state = _authorise(db)
        service.complete_callback(db, code="ok", state=state)
        started, state = _authorise(db)
        with pytest.raises(HTTPException) as error:
            service.complete_callback(db, code="ok", state=state)
        assert error.value.status_code == 409


def test_missing_scopes_are_rejected(db, monkeypatch):
    def exchange_code(*, code, verifier, redirect):
        return {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_in": 3600,
            "scope": "read:board:trello offline_access",
        }

    monkeypatch.setattr(oauth, "exchange_code", exchange_code)
    with tenant_context(CITY):
        started, state = _authorise(db)
        with pytest.raises(HTTPException) as error:
            service.complete_callback(db, code="ok", state=state)
        assert error.value.status_code == 422
        stored = db.scalar(select(TrelloConnection))
        assert stored.access_token_encrypted is None


def test_redact_removes_tokens_and_keys(monkeypatch):
    monkeypatch.setenv("FLOCKI_TRELLO_KEY", "k" * 32)
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", "client-secret-value")
    text = crypto.redact(f"Authorization Bearer {ACCESS} access_token={ACCESS} client-secret-value")
    assert ACCESS not in text
    assert "client-secret-value" not in text


def test_refresh_network_failure_marks_degraded(db, monkeypatch):
    with tenant_context(CITY):
        started, state = _authorise(db)
        connected = service.complete_callback(db, code="ok", state=state)

        def boom(refresh_token):
            raise HTTPException(503, "Trello unavailable")

        monkeypatch.setattr(oauth, "refresh_tokens", boom)
        with pytest.raises(HTTPException) as error:
            service.refresh_connection(db, connected["id"], force=True)
        assert error.value.status_code == 503
        stored = db.scalar(select(TrelloConnection))
        assert stored.status == "degraded"
        assert stored.access_token_encrypted is not None
