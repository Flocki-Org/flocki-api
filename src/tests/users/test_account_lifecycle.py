import asyncio
from datetime import timedelta
import json as json_codec
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.service import bootstrap_superadmin
from src.app.database import Base, get_db
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import AccountLink, User
from src.app.users.routers import account, login, user
from src.app.users.services.browserSessionService import digest, now_utc
from src.app.users.services.passwordUtil import PasswordUtil


PASS = "private local test password"


class TestPortal:
    __test__ = False

    def __init__(self, app):
        self.app = app

    def request(self, method, path, *, headers=None, json=None, data=None):
        body = b""
        request_headers = dict(headers or {})
        if json is not None:
            body = json_codec.dumps(json).encode()
            request_headers["Content-Type"] = "application/json"
        if data is not None:
            body = urlencode(data).encode()
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        result = []
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body}

        async def send(message):
            result.append(message)

        asyncio.run(self.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                              "scheme": "http", "path": path, "root_path": "", "query_string": b"",
                              "headers": [(key.lower().encode(), value.encode()) for key, value in request_headers.items()],
                              "method": method, "server": ("localhost", 80), "client": ("localhost", 0)}, receive, send))
        raw = b"".join(segment.get("body", b"") for segment in result)
        return SimpleNamespace(status_code=result[0]["status"], text=raw.decode(), json=lambda: json_codec.loads(raw))

    def get(self, *args, **kwargs):
        return self.request("GET", *args, **kwargs)

    def post(self, *args, **kwargs):
        return self.request("POST", *args, **kwargs)

    def patch(self, *args, **kwargs):
        return self.request("PATCH", *args, **kwargs)

    def delete(self, *args, **kwargs):
        return self.request("DELETE", *args, **kwargs)



@pytest.fixture
def portal():
    import_all_models()
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        people = [Person(first_name=name, last_name="Example") for name in ("Admin", "Lydia", "Maya", "Noah")]
        db.add_all(people)
        db.flush()
        for index, email in [(0, "admin@example.com"), (2, "maya@example.com")]:
            db.add(User(person_id=people[index].id, first_name=people[index].first_name, last_name="Example",
                        email=email, password=PasswordUtil().hash_pwd(PASS)))
        db.flush()
        aid = db.scalar(select(User.id).where(User.email == "admin@example.com"))
        bootstrap_superadmin(db, aid)
        role = Role(key="invite_only", name="Invite only", name_key="invite only", grants=[RoleGrant(permission="users.invite", scope="global")])
        db.add(role)
        db.flush()
        db.add(PersonRole(person_id=people[2].id, role_id=role.id))
        db.commit()
        ids = [person.id for person in people]
    app = FastAPI()
    for router in (account.router, login.router, user.router):
        app.include_router(router)

    def db_dependency():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = db_dependency
    yield TestPortal(app), engine, ids, aid
    engine.dispose()


def sign_in(client, email, password=PASS):
    r = client.post("/auth/web-login", data={"username": email, "password": password})
    assert r.status_code == 200, r.text
    data = r.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["refresh_token"]


def accept(client, token, password=PASS):
    return client.post("/auth/accept-invite", json={"token": token, "password": password})


def test_invite_resend_cancel_accept_reset_logout_and_disable(portal):
    client, engine, (_, lydia, _, _), aid = portal
    admin, _ = sign_in(client, "admin@example.com")
    assert client.get("/auth/me", headers=admin).json()["superadmin"]
    assert client.patch(f"/access/accounts/{aid}", headers=admin, json={"enabled": False}).status_code == 409
    assert client.delete(f"/access/accounts/{aid}", headers=admin).status_code == 409

    created = client.post("/access/invites", headers=admin, json={"email":"LYDIA@example.com", "person_id":lydia})
    assert created.status_code == 201, created.text
    first = created.json()
    with Session(engine) as db:
        row = db.get(AccountLink, first["invite_id"])
        assert row.token_hash == digest(first["token"])
        row.expires_at = now_utc() - timedelta(seconds=1)
        db.commit()
    assert accept(client, first["token"]).status_code == 400
    resent = client.post(f"/access/invites/{first['invite_id']}/resend", headers=admin).json()
    assert client.delete(f"/access/invites/{resent['invite_id']}", headers=admin).status_code == 204
    assert accept(client, resent["token"]).status_code == 400

    final = client.post("/access/invites", headers=admin, json={"email":"lydia@example.com", "person_id":lydia}).json()
    assert accept(client, final["token"]).status_code == 204
    assert accept(client, final["token"]).status_code == 400
    lydia_auth, refresh = sign_in(client, "lydia@example.com")
    me = client.get("/auth/me", headers=lydia_auth).json()
    assert not me["grants"] and not me["roles"] and me["person"]["id"] == lydia
    uid = me["user"]["id"]
    assert client.get("/users", headers=lydia_auth).status_code == 403
    assert client.get("/access/accounts", headers=lydia_auth).status_code == 403

    reset = client.post(f"/access/accounts/{uid}/reset-link", headers=admin).json()
    replacement = "replacement local test password"
    assert accept(client, reset["token"], replacement).status_code == 204
    assert client.get("/auth/me", headers=lydia_auth).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token":refresh}).status_code == 401

    fresh, current_refresh = sign_in(client, "lydia@example.com", replacement)
    assert client.post("/auth/logout", json={"refresh_token":current_refresh}).status_code == 204
    assert client.get("/auth/me", headers=fresh).status_code == 401
    fresh, current_refresh = sign_in(client, "lydia@example.com", replacement)
    assert client.patch(f"/access/accounts/{uid}", headers=admin, json={"enabled":False}).status_code == 200
    assert client.get("/auth/me", headers=fresh).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token":current_refresh}).status_code == 401
    assert client.patch(f"/access/accounts/{uid}", headers=admin, json={"enabled":True}).status_code == 200
    fresh, current_refresh = sign_in(client, "lydia@example.com", replacement)
    assert client.post(f"/access/accounts/{uid}/revoke-sessions", headers=admin).status_code == 204
    assert client.get("/auth/me", headers=fresh).status_code == 401
    assert client.delete(f"/access/accounts/{uid}", headers=admin).status_code == 204
    with Session(engine) as db:
        assert db.get(User, uid).person_id == lydia and not db.get(User, uid).enabled
        assert db.get(Person, lydia) is not None


def test_preexisting_delegated_token_cannot_claim_new_privileges(portal):
    client, engine, (_, _, maya, noah), _ = portal
    delegated, _ = sign_in(client, "maya@example.com")
    invite = client.post("/access/invites", headers=delegated, json={"email":"noah@example.com", "person_id":noah})
    assert invite.status_code == 201, invite.text
    with Session(engine) as db:
        # The assignment happens after the copyable link was generated.
        rid = db.scalar(select(Role.id).where(Role.name_key == "invite only"))
        db.add(PersonRole(person_id=noah, role_id=rid))
        db.commit()
    assert accept(client, invite.json()["token"]).status_code == 400
    assert client.post(f"/access/invites/{invite.json()['invite_id']}/resend", headers=delegated).status_code == 403
