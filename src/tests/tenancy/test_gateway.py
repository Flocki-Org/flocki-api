from fastapi.testclient import TestClient

from main import app


client = TestClient(app)


def test_healthz_is_unauthenticated():
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_missing_tenant_is_rejected_without_dev_fallback(monkeypatch):
    monkeypatch.delenv("FLOCKI_DEV_TENANT", raising=False)
    response = client.get("/church")
    assert response.status_code == 400


def test_bootstrap_exposes_only_public_status(initialized_app_database):
    response = client.get("/tenant/bootstrap")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"slug", "status", "name"}
    assert body["slug"] == "citychurch"
    assert body["status"] == "active"
    assert body["name"]


def test_pending_tenant_cannot_use_normal_routes(monkeypatch):
    monkeypatch.setenv("FLOCKI_DEV_TENANT", "")
    response = client.get("/church", headers={"X-Flocki-Tenant": "midrandchapel"})
    assert response.status_code in {404, 400}


def test_slack_inbound_is_disabled():
    response = client.post("/integrations/slack/deliver", content=b"{}")
    assert response.status_code == 404


def test_email_feedback_is_disabled():
    response = client.post("/notification-rules/email-feedback", json={"email": "a@example.com", "reason": "hard_bounce"})
    assert response.status_code == 404


def test_production_gateway_header_validation(monkeypatch, initialized_app_database):
    secret = "fixture-" + "x" * 40
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", secret)
    tenant = ("X-Flocki-Tenant", "citychurch")
    trusted = ("X-Flocki-Gateway-Secret", secret)
    assert client.get("/healthz").status_code == 200
    assert client.get("/tenant/bootstrap", headers=[tenant]).status_code == 403
    assert client.get("/tenant/bootstrap", headers=[tenant, ("X-Flocki-Gateway-Secret", "bad")]).status_code == 403
    assert client.get("/tenant/bootstrap", headers=[tenant, trusted, trusted]).status_code == 403
    assert client.get("/tenant/bootstrap", headers=[tenant, tenant, trusted]).status_code == 403
    assert client.get("/tenant/bootstrap", headers=[trusted]).status_code == 400
    for invalid in ("admin", "slack", "CityChurch", "citychurch,other", "../citychurch"):
        assert client.get("/tenant/bootstrap", headers=[trusted, ("X-Flocki-Tenant", invalid)]).status_code == 400
    assert client.get("/tenant/bootstrap", headers=[trusted, ("X-Flocki-Tenant", "unregistered")]).status_code == 404
    assert client.get("/tenant/bootstrap", headers=[trusted, tenant]).status_code == 200
    assert client.get("/browser-auth/status", headers=[trusted, tenant]).status_code == 200


def test_pending_exact_endpoint_gate_and_operator_permission(initialized_app_database, monkeypatch):
    monkeypatch.setenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", "fixture-" + "x" * 40)
    headers = {"X-Flocki-Tenant": "midrandchapel"}
    assert client.get("/tenant/bootstrap", headers=headers).status_code == 200
    assert client.post("/tenant/setup/complete-extra", headers=headers).status_code == 404
    response = client.post("/internal/provisioning/tokens", headers=headers, json={"admin_email": "admin@example.org"})
    assert response.status_code == 403
