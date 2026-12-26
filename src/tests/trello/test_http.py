"""HTTP permission, demo, and callback checks for Trello Phase 1."""
from fastapi.testclient import TestClient

from main import app
client = TestClient(app)


def test_management_api_requires_sign_in(initialized_app_database):
    assert client.get("/integrations/trello").status_code == 401
    assert client.post("/integrations/trello/authorize").status_code == 401
    assert client.post("/integrations/trello/connections/00000000-0000-0000-0000-000000000001/refresh").status_code == 401
    assert client.delete("/integrations/trello/connections/00000000-0000-0000-0000-000000000001").status_code == 401
    assert client.get("/integrations/trello/connections/00000000-0000-0000-0000-000000000001/boards").status_code == 401
    assert client.get("/integrations/task-sync/boards").status_code == 401
    assert client.get("/integrations/task-sync/health").status_code == 401
    assert client.get("/integrations/task-sync/boards/00000000-0000-0000-0000-000000000001/history").status_code == 401
    assert client.post("/integrations/task-sync/jobs/00000000-0000-0000-0000-000000000001/retry").status_code == 401
    assert client.post("/integrations/task-sync/boards", json={
        "connection_id": "00000000-0000-0000-0000-000000000001",
        "ministry_id": 1,
        "trello_board_id": "board-1",
    }).status_code == 401
    status = client.get("/integrations/trello")
    assert "token" not in status.text.lower()


def test_callback_is_public_and_rejects_unknown_state(initialized_app_database):
    response = client.get("/integrations/trello/callback", params={"code": "abc", "state": "missing"})
    assert response.status_code == 422
    assert "token" not in response.text.lower()


def test_browser_callback_redirects_to_trello_settings_without_tokens(initialized_app_database):
    response = client.get(
        "/integrations/trello/callback",
        params={"code": "auth-code", "state": "nonce-1"},
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert "/settings/integrations/trello?" in location
    assert "code=auth-code" in location
    assert "state=nonce-1" in location
    assert "token" not in location.lower()
    assert "access" not in location.lower()
    denied = client.get(
        "/integrations/trello/callback",
        params={"error": "access_denied", "state": "nonce-1"},
        headers={"Accept": "text/html", "Sec-Fetch-Dest": "document"},
        follow_redirects=False,
    )
    assert denied.status_code == 302
    assert "error=access_denied" in denied.headers["location"]
    assert "token" not in denied.headers["location"].lower()


def test_manage_permission_is_required(monkeypatch):
    from fastapi import HTTPException
    from src.app.trello import router as trello_router

    monkeypatch.setattr(trello_router, "has", lambda _db, _actor, perm: False)
    try:
        trello_router._manage(None, object())
        raise AssertionError("expected permission failure")
    except HTTPException as error:
        assert error.status_code == 403


def test_demo_middleware_blocks_trello_mutations(monkeypatch, initialized_app_database):
    from src.app.tenancy.context import TenantContext, citychurch_context
    from uuid import UUID
    from src.app.tenancy.classification import CITYCHURCH_ID

    demo = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active", True)

    def lookup(slug):
        return demo if slug == "citychurch" else None

    monkeypatch.setattr("src.app.tenancy.middleware._lookup_registered_tenant", lookup)
    blocked = client.post("/integrations/trello/authorize")
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "External integrations are disabled in demo workspaces"
    mapping = client.get("/integrations/task-sync/boards")
    assert mapping.status_code == 409
    assert mapping.json()["detail"] == "External integrations are disabled in demo workspaces"
    callback = client.get("/integrations/trello/callback", params={"state": "x", "code": "y"})
    assert callback.status_code == 409
