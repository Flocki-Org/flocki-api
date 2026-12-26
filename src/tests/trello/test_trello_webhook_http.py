"""Trello webhook HEAD/POST ingress."""
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from main import app
from src.app.database import SessionLocal
from src.app.tenancy.context import citychurch_context
from src.app.tenancy.session import bind_request_session
from src.app.trello.models import TrelloSyncInbox, TrelloWebhookRegistration
from src.app.trello.webhooks import new_registration_id, sign_webhook

client = TestClient(app)
SECRET = "trello-webhook-secret"
BOARD = "board-http-1"


def test_webhook_head_and_post_are_public_and_reject_unknown_registration(initialized_app_database):
    missing = uuid4()
    assert client.head(f"/webhooks/trello/{missing}").status_code == 404
    assert client.post(f"/webhooks/trello/{missing}", content=b"{}").status_code == 404
    assert client.post("/webhooks/trello/not-a-uuid", content=b"{}").status_code == 404
    assert client.get(f"/webhooks/trello/{missing}").status_code in {401, 404, 405}
    forged = client.post(
        f"/webhooks/trello/{missing}",
        content=b"{}",
        headers={"X-Flocki-Tenant": "midrandchapel"},
    )
    assert forged.status_code == 404


def test_webhook_rejects_oversized_payload(initialized_app_database):
    path = f"/webhooks/trello/{uuid4()}"
    response = client.post(path, content=b"x" * (256 * 1024 + 1))
    assert response.status_code in {404, 413}


def test_task_sync_status_requires_sign_in(initialized_app_database):
    assert client.get("/integrations/task-sync/status").status_code == 401
    assert client.post("/integrations/task-sync/boards/00000000-0000-0000-0000-000000000001/webhook").status_code == 401


def _seed_registration(*, status="active"):
    registration_id = new_registration_id()
    callback = f"http://127.0.0.1:8000/webhooks/trello/{registration_id}"
    db = SessionLocal()
    try:
        bind_request_session(db)
        db.add(TrelloWebhookRegistration(
            id=registration_id,
            tenant_id=citychurch_context().id,
            connection_id=uuid4(),
            board_mapping_id=uuid4(),
            trello_board_id=BOARD,
            callback_url=callback,
            status=status,
        ))
        db.commit()
    finally:
        db.close()
    return registration_id, callback


def _inbox_rows(registration_id):
    db = SessionLocal()
    try:
        bind_request_session(db)
        return list(db.scalars(select(TrelloSyncInbox).where(
            TrelloSyncInbox.registration_id == registration_id,
        )))
    finally:
        db.close()


def test_webhook_head_post_persist_and_deduplicate(initialized_app_database, monkeypatch):
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", SECRET)
    registration_id, callback = _seed_registration()
    path = f"/webhooks/trello/{registration_id}"
    assert client.head(path).status_code == 200
    body = b'{"action":{"id":"act-http-1","type":"updateCard","data":{"board":{"id":"board-http-1"},"card":{"id":"card-1"}}}}'
    signature = sign_webhook(body, callback, SECRET)
    first = client.post(path, content=body, headers={"X-Trello-Webhook": signature})
    second = client.post(path, content=body, headers={"X-Trello-Webhook": signature})
    assert first.status_code == 200
    assert first.json() == {"ok": True, "duplicate": False}
    assert second.status_code == 200
    assert second.json() == {"ok": True, "duplicate": True}
    rows = _inbox_rows(registration_id)
    assert len(rows) == 1
    assert rows[0].action_id == "act-http-1"
    bad = client.post(path, content=body, headers={"X-Trello-Webhook": "nope"})
    assert bad.status_code == 401
    wrong_url = sign_webhook(body, callback + "/", SECRET)
    assert client.post(path, content=body, headers={"X-Trello-Webhook": wrong_url}).status_code == 401
    tampered = client.post(path, content=body + b" ", headers={"X-Trello-Webhook": signature})
    assert tampered.status_code == 401
    assert client.post(path, content=body, headers={
        "X-Trello-Webhook": signature, "X-Flocki-Tenant": "midrandchapel",
    }).status_code == 404


def test_disconnected_webhook_does_not_persist_or_mutate(initialized_app_database, monkeypatch):
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", SECRET)
    registration_id, callback = _seed_registration(status="disconnected")
    path = f"/webhooks/trello/{registration_id}"
    assert client.head(path).status_code == 410
    body = b'{"action":{"id":"act-http-gone","type":"updateCard","data":{"board":{"id":"board-http-1"}}}}'
    signature = sign_webhook(body, callback, SECRET)
    response = client.post(path, content=body, headers={"X-Trello-Webhook": signature})
    assert response.status_code == 410
    assert _inbox_rows(registration_id) == []


def test_production_webhook_requires_registry_tenant_match(monkeypatch):
    from fastapi import FastAPI
    from src.app.tenancy.middleware import TenantGatewayMiddleware
    from src.app.trello import webhooks
    from src.app.trello.router import webhook_router

    isolated_app = FastAPI()
    isolated_app.include_router(webhook_router)
    isolated_app.add_middleware(TenantGatewayMiddleware)
    isolated = TestClient(isolated_app)
    secret = "fixture-" + "x" * 40
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", secret)
    monkeypatch.setenv("FLOCKI_TRELLO_CLIENT_SECRET", SECRET)
    key = "12345678-1234-1234-1234-123456789abc"
    callback = f"https://citychurch.flocki.cloud/api/webhooks/trello/{key}"
    monkeypatch.setattr(webhooks, "lookup_registration", lambda _: {
        "id": key,
        "tenant": citychurch_context(),
        "connection_id": uuid4(),
        "board_mapping_id": uuid4(),
        "trello_board_id": BOARD,
        "callback_url": callback,
        "status": "active",
    })
    calls = []

    def accept(registration, signature, body):
        calls.append((registration, signature, body))
        return {"ok": True, "duplicate": False}

    monkeypatch.setattr(webhooks, "accept_webhook", accept)
    path = f"/webhooks/trello/{key}"
    headers = {"X-Flocki-Gateway-Secret": secret}
    assert isolated.head(path).status_code == 403
    assert isolated.head(path, headers=headers).status_code == 404
    assert isolated.head(path, headers={**headers, "X-Flocki-Tenant": "midrandchapel"}).status_code == 404
    assert isolated.head(path, headers={**headers, "X-Flocki-Tenant": "citychurch"}).status_code == 200
    body = b'{"action":{"id":"act-prod"}}'
    signature = sign_webhook(body, callback, SECRET)
    assert isolated.post(path, content=body, headers={
        **headers, "X-Flocki-Tenant": "citychurch", "X-Trello-Webhook": signature,
    }).status_code == 200
    assert len(calls) == 1
    assert calls[0][1] == signature
    assert calls[0][2] == body
