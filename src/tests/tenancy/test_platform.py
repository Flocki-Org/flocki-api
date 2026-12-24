from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from main import app
from src.app.database import SessionLocal
from src.app.tenancy.models import ProvisioningCredential, Tenant
from src.app.tenancy.provisioning import hash_token
from src.app.tenancy.session import bind_control_session
from src.tests.tenancy.test_setup import _cleanup

client = TestClient(app)
PATH = "/platform/provisioning/tokens"
GATEWAY = "test-gateway-" + "x" * 40
OPERATOR = "test-operator-" + "y" * 40
EMAIL = "setup-admin@example.org"


def headers():
    return {"X-Flocki-Gateway-Secret": GATEWAY, "Authorization": f"Bearer {OPERATOR}"}


def test_platform_never_uses_tenant_header_and_requires_both_keys(initialized_app_database, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", GATEWAY)
    monkeypatch.setenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", OPERATOR)
    slug = "never-created-" + uuid4().hex[:8]
    payload = {"slug": slug, "admin_email": EMAIL}
    assert client.post(PATH, json=payload).status_code == 403
    assert client.post(PATH, json=payload, headers={"Authorization": f"Bearer {OPERATOR}"}).status_code == 403
    assert client.post(PATH, json=payload, headers={"X-Flocki-Gateway-Secret": GATEWAY}).status_code == 403
    assert client.post(PATH, json={}, headers={"X-Flocki-Gateway-Secret": GATEWAY}).status_code == 403
    assert client.post(PATH, json=payload, headers={**headers(), "X-Flocki-Tenant": "citychurch"}).status_code == 404
    assert client.post(PATH, json=payload, headers=[*headers().items(), ("Authorization", f"Bearer {OPERATOR}")]).status_code == 403
    assert client.get(PATH, headers=headers()).status_code == 404
    assert client.post(PATH + "/", json=payload, headers=headers()).status_code == 404
    with SessionLocal() as db:
        bind_control_session(db)
        assert db.scalar(select(Tenant).where(Tenant.slug == slug)) is None


def test_operator_registers_and_issues_hashed_token_for_exact_church_and_email(initialized_app_database, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", GATEWAY)
    monkeypatch.setenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", OPERATOR)
    slug = "platform-" + uuid4().hex[:10]
    tenant_id = None
    try:
        created = client.post(PATH, headers=headers(), json={"slug": slug, "admin_email": EMAIL})
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["created"] is True and body["slug"] == slug
        assert body["admin_email"] == EMAIL and body["setup_url"] == f"https://{slug}.flocki.cloud/"
        assert body["expires_in_hours"] == 24 and len(body["token"]) >= 32
        assert created.headers["cache-control"] == "no-store"
        assert "set-cookie" not in created.headers
        with SessionLocal() as db:
            bind_control_session(db)
            tenant = db.scalar(select(Tenant).where(Tenant.slug == slug))
            tenant_id = tenant.id
            assert tenant.status == "pending_setup"
            credential = db.scalar(select(ProvisioningCredential).where(
                ProvisioningCredential.tenant_id == tenant_id))
            assert credential.token_hash == hash_token(body["token"])
            assert credential.token_hash != body["token"] and credential.admin_email == EMAIL

        church_headers = {"X-Flocki-Gateway-Secret": GATEWAY, "X-Flocki-Tenant": slug}
        bootstrap = client.get("/tenant/bootstrap", headers=church_headers)
        assert bootstrap.json()["status"] == "pending_setup"
        assert client.get("/people", headers=church_headers).status_code == 404
        assert client.post("/tenant/setup/exchange", headers={**church_headers, "X-Flocki-Tenant": "midrandchapel"},
                           json={"token": body["token"], "email": EMAIL}).status_code == 403
        assert client.post("/tenant/setup/exchange", headers=church_headers,
                           json={"token": body["token"], "email": "wrong@example.org"}).status_code == 403
        assert client.post("/tenant/setup/exchange", headers=church_headers,
                           json={"token": body["token"], "email": EMAIL}).status_code == 200
        renewed = client.post(PATH, headers=headers(), json={"slug": slug, "admin_email": EMAIL})
        assert renewed.status_code == 200
        assert renewed.json()["created"] is False
        assert renewed.json()["token"] != body["token"]
    finally:
        if tenant_id:
            _cleanup(tenant_id)


def test_reserved_and_active_subdomains_cannot_be_provisioned(initialized_app_database, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", GATEWAY)
    monkeypatch.setenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", OPERATOR)
    for slug in ("api", "slack", "www", "admin", "Bad-Slug", "x.y", "-invalid"):
        assert client.post(PATH, headers=headers(), json={"slug": slug, "admin_email": EMAIL}).status_code == 422
    assert client.post(PATH, headers=headers(), json={"slug": "citychurch", "admin_email": EMAIL}).status_code == 409
    monkeypatch.delenv("FLOCKI_PROVISIONING_OPERATOR_SECRET")
    assert client.post(PATH, headers=headers(), json={"slug": "midrandchapel", "admin_email": EMAIL}).status_code == 403
