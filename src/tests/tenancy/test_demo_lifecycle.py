from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from main import app
from src.app.config import settings
from src.app.database import SessionLocal
from src.app.departments.models.database.models import Department
from src.app.departments.ministry_types import BUILTIN_TYPES
from src.app.people.models.database.models import Person
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import ProvisioningCredential, Tenant
from src.app.tenancy.session import bind_control_session, bind_request_session
from src.app.domain_events.email_transport import provider

client = TestClient(app)
GATEWAY = "test-gateway-" + "x" * 40
OPERATOR = "test-operator-" + "y" * 40
EMAIL = "setup-admin@example.org"


def headers():
    return {"X-Flocki-Gateway-Secret": GATEWAY, "Authorization": f"Bearer {OPERATOR}"}


def platform(path, payload, **extra):
    return client.post("/platform/"+path, headers={**headers(), **extra}, json=payload)


def test_demo_provision_setup_hard_convert_and_real_rejection(initialized_app_database, monkeypatch, tmp_path):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_GATEWAY_SECRET", GATEWAY)
    monkeypatch.setenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", OPERATOR)
    monkeypatch.setattr(settings,"flocki_media_base_path",str(tmp_path))
    monkeypatch.setattr(settings,"flocki_media_store","local")
    monkeypatch.setattr(settings,"flocki_s3_access_key","")
    monkeypatch.setattr(settings,"flocki_s3_secret_access_key","")
    slug = "demo-" + uuid4().hex[:12]
    response = platform("provisioning/tokens", {"slug":slug,"admin_email":EMAIL,"is_demo":True})
    assert response.status_code == 200, response.text
    first = response.json()
    old_id = UUID(first["tenant_id"])
    assert first["is_demo"] is True
    tenant_headers = {"X-Flocki-Gateway-Secret":GATEWAY,"X-Flocki-Tenant":slug}
    assert client.get("/tenant/bootstrap",headers=tenant_headers).json()["is_demo"] is True
    assert platform("provisioning/tokens", {"slug":slug,"admin_email":EMAIL,"is_demo":False}).status_code == 409
    assert platform("demo/inspect", {"slug":slug}, **{"X-Flocki-Tenant":slug}).status_code == 404
    assert platform("demo/inspect", {"slug":slug}).json()["status"] == "pending_setup"
    exchanged = client.post("/tenant/setup/exchange",headers=tenant_headers,
                            json={"token":first["token"],"email":EMAIL})
    assert exchanged.status_code == 200, exchanged.text
    payload = {"admin":{"first_name":"Demo","last_name":"Admin","email":EMAIL,
                         "mobile_number":"0000000000","password":"fixture-password-123"},
               "church":{"name":"Demo test chapel"},"ministries":[{"ministry_key":key,"name":name} for key,name in BUILTIN_TYPES.items()]}
    completed = client.post("/tenant/setup/complete",headers={**tenant_headers,"Authorization":"Bearer "+exchanged.json()["setup_session"]},json=payload)
    assert completed.status_code == 201, completed.text
    assert client.get("/tenant/bootstrap",headers=tenant_headers).json()=={
        "slug":slug,"name":"Demo test chapel","status":"active","is_demo":True}
    with tenant_context(TenantContext(old_id,slug,"active",True)),SessionLocal() as db:
        bind_request_session(db)
        assert db.scalar(select(func.count()).select_from(Person))==37
        assert db.scalar(select(func.count()).select_from(Department))>=14
        assert provider() is None
    assert client.post("/integrations/slack/settings/connect",headers=tenant_headers,json={}).status_code == 409
    rotate = {"slug":slug,"expected_tenant_id":str(old_id),"admin_email":EMAIL,"confirmation":slug,"keep_demo":False}
    assert platform("demo/rotate",{**rotate,"confirmation":"wrong"}).status_code == 422
    assert platform("demo/rotate",{**rotate,"expected_tenant_id":str(uuid4())}).status_code == 409
    result = platform("demo/rotate",rotate)
    assert result.status_code==200,result.text
    body=result.json()
    assert body["cleanup_state"]=="complete"
    assert body["tenant_id"]!=str(old_id) and body["is_demo"] is False
    new_id=UUID(body["tenant_id"])
    try:
        assert platform("demo/rotate",rotate).status_code==409
        assert platform("demo/rotate",{**rotate,"expected_tenant_id":str(new_id)}).status_code==409
        assert "is_demo" not in client.get("/tenant/bootstrap",headers=tenant_headers).json()
        assert client.post("/tenant/setup/exchange",headers=tenant_headers,json={"token":first["token"],"email":EMAIL}).status_code==403
        assert client.post("/tenant/setup/exchange",headers=tenant_headers,json={"token":body["token"],"email":EMAIL}).status_code==200
        with SessionLocal() as db:
            bind_control_session(db)
            assert db.get(Tenant,old_id) is None
            assert db.scalar(select(ProvisioningCredential.id).where(ProvisioningCredential.tenant_id==old_id)) is None
    finally:
        with SessionLocal() as db:
            bind_control_session(db)
            for credential in db.scalars(select(ProvisioningCredential).where(ProvisioningCredential.tenant_id==new_id)):
                db.delete(credential)
            db.flush()
            db.delete(db.get(Tenant,new_id))
            db.commit()
