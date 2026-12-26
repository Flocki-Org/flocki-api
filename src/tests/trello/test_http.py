"""HTTP permission, demo, and callback checks for Trello Phase 1."""
from fastapi.testclient import TestClient

from main import app
client = TestClient(app)


def test_management_api_requires_sign_in(initialized_app_database):
    assert client.get("/integrations/trello").status_code == 401
    assert client.post("/integrations/trello/authorize").status_code == 401
    assert client.post("/integrations/trello/connections/00000000-0000-0000-0000-000000000001/refresh").status_code == 401
    assert client.delete("/integrations/trello/connections/00000000-0000-0000-0000-000000000001").status_code == 401
    status = client.get("/integrations/trello")
    assert "token" not in status.text.lower()


def test_callback_is_public_and_rejects_unknown_state(initialized_app_database):
    response = client.get("/integrations/trello/callback", params={"code": "abc", "state": "missing"})
    assert response.status_code == 422
    assert "token" not in response.text.lower()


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
    callback = client.get("/integrations/trello/callback", params={"state": "x", "code": "y"})
    assert callback.status_code == 409
