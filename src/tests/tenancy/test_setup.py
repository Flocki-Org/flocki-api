from io import BytesIO
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text

from main import app
from src.app.database import SessionLocal
from src.app.tenancy.classification import TENANT_TABLES
from src.app.tenancy.models import Tenant
from src.app.tenancy.session import bind_control_session


client = TestClient(app)
ADMIN_EMAIL = "setup-admin@example.org"
PASSWORD = "twelve-chars+"


def _png() -> bytes:
    output = BytesIO()
    Image.new("RGB", (12, 12), "navy").save(output, "PNG")
    return output.getvalue()


def _headers(slug: str) -> dict[str, str]:
    return {"X-Flocki-Tenant": slug}


def _cleanup(tenant_id) -> None:
    db = SessionLocal()
    try:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET session_replication_role = replica"))
        inspector = db.get_bind().dialect
        from sqlalchemy import inspect as sa_inspect
        schema = sa_inspect(db.get_bind())
        for table in TENANT_TABLES:
            schema_name = "flocki_lyrics" if table == "song_lyric_index" else None
            if not schema.has_table(table, schema=schema_name):
                continue
            columns = {column["name"] for column in schema.get_columns(table, schema=schema_name)}
            if "tenant_id" not in columns:
                continue
            qualified = f'flocki_lyrics."{table}"' if table == "song_lyric_index" else f'"{table}"'
            db.execute(text(f"DELETE FROM {qualified} WHERE tenant_id = :tenant_id"), {"tenant_id": str(tenant_id)})
        if schema.has_table("telegram_integrations"):
            db.execute(text("DELETE FROM telegram_integrations WHERE tenant_id = :tenant_id"), {"tenant_id": str(tenant_id)})
        if schema.has_table("trello_board_registry"):
            db.execute(text("DELETE FROM trello_board_registry WHERE tenant_id = :tenant_id"), {"tenant_id": str(tenant_id)})
        if schema.has_table("trello_webhook_registrations"):
            db.execute(text("DELETE FROM trello_webhook_registrations WHERE tenant_id = :tenant_id"), {"tenant_id": str(tenant_id)})
        db.execute(text("DELETE FROM tenant_provisioning_credentials WHERE tenant_id = :tenant_id"), {"tenant_id": str(tenant_id)})
        db.execute(text("DELETE FROM tenants WHERE id = :tenant_id"), {"tenant_id": str(tenant_id)})
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET session_replication_role = origin"))
        db.commit()
    finally:
        db.close()


def test_pending_setup_exchange_logo_and_complete(initialized_app_database, monkeypatch):
    slug = "setup" + uuid4().hex[:10]
    tenant_id = uuid4()
    db = SessionLocal()
    try:
        bind_control_session(db)
        db.add(Tenant(id=tenant_id, slug=slug, status="pending_setup"))
        db.commit()
    finally:
        db.close()

    try:
        bootstrap = client.get("/tenant/bootstrap", headers=_headers(slug))
        assert bootstrap.status_code == 200
        assert bootstrap.json() == {"slug": slug, "status": "pending_setup", "name": slug}
        assert client.get("/church", headers=_headers(slug)).status_code == 404

        # The operator endpoint must be reachable for pending churches, but
        # only with its separate operator credential.
        operator_secret = "fixture-" + "x" * 40
        monkeypatch.setenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", operator_secret)
        no_scheme = client.post(
            "/internal/provisioning/tokens",
            headers={**_headers(slug), "Authorization": operator_secret},
            json={"admin_email": ADMIN_EMAIL},
        )
        assert no_scheme.status_code == 403
        issued = client.post(
            "/internal/provisioning/tokens",
            headers={**_headers(slug), "Authorization": f"Bearer {operator_secret}"},
            json={"admin_email": ADMIN_EMAIL},
        )
        assert issued.status_code == 200
        token = issued.json()["token"]

        # Random guesses must not exhaust legitimate credentials.
        for _ in range(9):
            response = client.post(
                "/tenant/setup/exchange", headers=_headers(slug),
                json={"token": "not-the-issued-token-x", "email": ADMIN_EMAIL},
            )
            assert response.status_code == 403

        rejected = client.post(
            "/tenant/setup/exchange",
            headers=_headers(slug),
            json={"token": token, "email": "other@example.org"},
        )
        assert rejected.status_code == 403

        exchanged = client.post(
            "/tenant/setup/exchange",
            headers=_headers(slug),
            json={"token": token, "email": ADMIN_EMAIL},
        )
        assert exchanged.status_code == 200
        body = exchanged.json()
        assert set(body) == {"setup_session", "email", "expires_at"}
        assert body["email"] == ADMIN_EMAIL
        session = body["setup_session"]

        missing_email = client.post(
            "/tenant/setup/logo",
            headers={**_headers(slug), "Authorization": f"Bearer {session}"},
            files={"file": ("logo.png", _png(), "image/png")},
        )
        assert missing_email.status_code == 422

        uploaded = client.post(
            "/tenant/setup/logo",
            headers={**_headers(slug), "Authorization": f"Bearer {session}"},
            data={"email": ADMIN_EMAIL},
            files={"file": ("logo.png", _png(), "image/png")},
        )
        assert uploaded.status_code == 200
        logo_id = uploaded.json()["id"]
        assert isinstance(logo_id, int)

        completed = client.post(
            "/tenant/setup/complete",
            headers={**_headers(slug), "Authorization": f"Bearer {session}"},
            json={
                "admin": {
                    "first_name": "Ada",
                    "last_name": "Admin",
                    "email": ADMIN_EMAIL,
                    "mobile_number": "+27721234567",
                    "password": PASSWORD,
                },
                "church": {
                    "name": "Setup Chapel",
                    "website": None,
                    "email": None,
                    "phone": None,
                    "description": None,
                    "logo_image_id": logo_id,
                    "address": {
                        "type": "church",
                        "building": "",
                        "unit": "",
                        "street_number": "12",
                        "street": "Church Street",
                        "suburb": "Central",
                        "city": "Midrand",
                        "province": "Gauteng",
                        "country": "South Africa",
                        "postal_code": "1685",
                        "latitude": None,
                        "longitude": None,
                    },
                },
                "ministries": [
                    {"ministry_key": "worship", "name": "Worship"},
                    {"ministry_key": "custom", "name": "Media", "custom_type_label": "Media"},
                ],
            },
        )
        assert completed.status_code == 201
        assert completed.json() == {"status": "active"}
        assert "set-cookie" not in {key.lower() for key in completed.headers}

        replay = client.post(
            "/tenant/setup/complete",
            headers={**_headers(slug), "Authorization": f"Bearer {session}"},
            json={
                "admin": {
                    "first_name": "Ada",
                    "last_name": "Admin",
                    "email": ADMIN_EMAIL,
                    "mobile_number": "+27721234567",
                    "password": PASSWORD,
                },
                "church": {"name": "Setup Chapel"},
                "ministries": [],
            },
        )
        assert replay.status_code in {403, 409}

        ready = client.get("/tenant/bootstrap", headers=_headers(slug))
        assert ready.status_code == 200
        assert ready.json() == {"slug": slug, "status": "active", "name": "Setup Chapel"}
    finally:
        _cleanup(tenant_id)
