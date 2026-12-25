"""HTTP webhook ingress ignores tenant headers and never echoes secrets."""
from uuid import uuid4

from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def test_webhook_does_not_require_or_trust_tenant_header(initialized_app_database):
    missing = client.post(f"/webhooks/telegram/{uuid4()}", json={"update_id": 1})
    assert missing.status_code in {403, 404}
    forged = client.post(
        f"/webhooks/telegram/{uuid4()}",
        json={"update_id": 1, "tenant_id": "forged"},
        headers={"X-Flocki-Tenant": "midrandchapel", "X-Telegram-Bot-Api-Secret-Token": "nope"},
    )
    assert forged.status_code in {403, 404}
    assert "token" not in forged.text.lower()
    invalid = client.post("/webhooks/telegram/not-a-uuid", json={"update_id": 1})
    assert invalid.status_code == 404


def test_webhook_rejects_malformed_and_oversized_payloads(initialized_app_database):
    path = f"/webhooks/telegram/{uuid4()}"
    malformed = client.post(path, content=b"not-json", headers={"Content-Type": "application/json"})
    assert malformed.status_code == 422
    oversized = client.post(path, content=b"{" + b"a" * (256 * 1024) + b"}",
                            headers={"Content-Type": "application/json"})
    assert oversized.status_code == 413


def test_management_api_requires_sign_in(initialized_app_database):
    assert client.get("/integrations/telegram").status_code == 401
    assert client.post("/integrations/telegram/connect", json={"token": "x" * 40}).status_code == 401
    assert client.get("/people/1/integrations/telegram").status_code == 401
    assert client.post("/people/1/integrations/telegram/invite").status_code == 401
    assert client.post("/people/1/integrations/telegram/approve").status_code == 401
    assert client.post("/people/1/integrations/telegram/confirm").status_code == 401
    assert client.post("/people/1/integrations/telegram/revoke").status_code == 401
    assert client.get("/integrations/telegram/groups").status_code == 401
    assert client.post("/integrations/telegram/groups/challenge", json={"group_id": 1}).status_code == 401
    assert client.post("/integrations/telegram/groups/1/revoke").status_code == 401
    assert client.get("/integrations/telegram/deliveries").status_code == 401
    assert client.post("/integrations/telegram/deliveries/1/retry").status_code == 401
    status = client.get("/integrations/telegram")
    assert "token" not in status.text.lower()


def test_production_webhook_needs_gateway_secret_not_tenant(monkeypatch, initialized_app_database):
    secret = "fixture-" + "x" * 40
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", secret)
    path = f"/webhooks/telegram/{uuid4()}"
    assert client.post(path, json={"update_id": 1}).status_code == 403
    allowed = client.post(
        path,
        json={"update_id": 1, "message": {}},
        headers={"X-Flocki-Gateway-Secret": secret, "X-Flocki-Tenant": "midrandchapel",
                 "X-Telegram-Bot-Api-Secret-Token": "nope"},
    )
    assert allowed.status_code in {403, 404}
    assert allowed.status_code != 400


def test_slack_callback_path_stays_disabled():
    assert client.post("/integrations/slack/deliver", content=b"{}").status_code == 404
