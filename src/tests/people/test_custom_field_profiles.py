from fastapi import Depends, FastAPI
from sqlalchemy.orm import Session

from src.app.access.models import Role, RoleGrant, PersonRole
from src.app.access.policy import enforce_access
from src.app.customfields.routers import customField
from src.app.database import get_db
from src.app.people.routers import person, directory
from src.tests.users.test_account_lifecycle import TestPortal, portal, sign_in  # noqa: F401


def client_for(portal, grants=()):
    auth, engine, (_, target, maya, _), _ = portal
    with Session(engine) as db:
        role = Role(key="field-test", name="Field test", name_key="field test",
                    grants=[RoleGrant(permission=grant, scope="global") for grant in grants])
        db.add(role)
        db.flush()
        db.add(PersonRole(person_id=maya, role_id=role.id))
        role_id = role.id
        db.commit()
    app = FastAPI(dependencies=[Depends(enforce_access)])
    for router in (customField.router, person.router, directory.router):
        app.include_router(router)
    app.dependency_overrides[get_db] = auth.app.dependency_overrides[get_db]
    admin, _ = sign_in(auth, "admin@example.com")
    member, _ = sign_in(auth, "maya@example.com")
    return TestPortal(app), admin, member, engine, target, maya, role_id


def create_field(client, admin, **data):
    response = client.post("/custom-fields", headers=admin, json={"name": "Training", "field_type": "text", **data})
    assert response.status_code == 201, response.text
    return response.json()


def create_tab(client, admin, **data):
    response = client.post("/custom-fields/tabs", headers=admin, json={"name": "Welcome", **data})
    assert response.status_code == 201, response.text
    return response.json()


def update(client, headers, path, values, revision=None):
    if revision is None:
        revision = client.get(path, headers=headers).json()["revision"]
    return client.patch(path, headers=headers, json={"revision": revision, "changes": [
        {"field_id": field, "value": value} for field, value in values]})


def test_role_tabs_private_and_revocation(portal):
    client, admin, member, _, target, _, role = client_for(portal, (
        "people.view", "people.edit", "custom_fields.view", "custom_fields.edit", "people.export"))
    tab = create_tab(client, admin, sensitive=False, reader_role_ids=[role], editor_role_ids=[role])
    safe = create_field(client, admin, tab_id=tab["id"])
    private = create_field(client, admin, name="Legacy confidential")
    path = f"/people/{target}/custom-fields/profile"
    assert update(client, admin, path, [(safe["id"], "Approved"), (private["id"], "Never reveal")]).status_code == 200
    visible = client.get(path, headers=member)
    assert visible.status_code == 200 and "Approved" in visible.text and "Never reveal" not in visible.text
    assert client.get(f"/people/{target}", headers=member).json()["custom_fields"] == []
    assert client.get("/custom-fields", headers=member).json()[0]["id"] == safe["id"]
    assert client.get("/people", headers=member, params={"custom_field_id": private["id"], "custom_field_value": "Never reveal"}).status_code == 403
    assert client.get("/people/directory/export", headers=member, params={"custom_field_id": private["id"], "custom_field_value": "Never reveal"}).status_code == 403
    assert update(client, member, path, [(safe["id"], "Changed")]).status_code == 200
    assert update(client, member, path, [(private["id"], "Attack")]).status_code == 403
    assert client.get("/custom-fields/tabs", headers=member).status_code == 403
    assert client.request("PUT", f"/custom-fields/tabs/{tab['id']}", headers=admin,
                          json={**tab, "expected_revision": tab["revision"], "reader_role_ids": [], "editor_role_ids": []}).status_code == 200
    assert client.get(path, headers=member).json()["sections"] == []
    assert client.get(f"/people/{target}/custom-fields", headers=member).json() == []


def test_self_service_and_stale_writes(portal):
    client, admin, member, _, target, maya, _ = client_for(portal)
    tab = create_tab(client, admin, sensitive=False)
    field = create_field(client, admin, tab_id=tab["id"], self_service="fill_once")
    hidden = create_field(client, admin, name="Hidden", tab_id=tab["id"])
    path = "/auth/me/custom-fields"
    profile = client.get(path, headers=member).json()
    assert [f["id"] for f in profile["sections"][0]["fields"]] == [field["id"]]
    assert update(client, member, path, [(field["id"], "First")], profile["revision"]).status_code == 200
    assert update(client, member, path, [(field["id"], "Second")], profile["revision"]).status_code == 409
    assert update(client, member, path, [(field["id"], "Second")]).status_code == 403
    assert update(client, member, path, [(hidden["id"], "Attack")]).status_code == 403
    assert next(f for f in client.get(f"/people/{maya}/custom-fields/profile", headers=admin).json()["sections"][0]["fields"] if f["id"] == field["id"])["value"] == "First"
    assert all(f["value"] is None for f in client.get(f"/people/{target}/custom-fields/profile", headers=admin).json()["sections"][0]["fields"])


def test_invalid_batch_no_partial_update_and_archival(portal):
    client, admin, _, _, target, _, _ = client_for(portal)
    first = create_field(client, admin)
    numeric = create_field(client, admin, name="Count", field_type="number")
    path = f"/people/{target}/custom-fields/profile"
    assert update(client, admin, path, [(first["id"], "Do not save"), (numeric["id"], "bad")]).status_code == 400
    assert all(f["value"] is None for section in client.get(path, headers=admin).json()["sections"] for f in section["fields"])
    assert update(client, admin, path, [(first["id"], "Preserved"), (numeric["id"], 0)]).status_code == 200
    assert client.get("/people/999999/custom-fields/profile", headers=admin).status_code == 404
    assert client.request("PUT", f"/custom-fields/{first['id']}", headers=admin, json={"field_type": "boolean"}).status_code == 400
    assert client.delete(f"/custom-fields/{first['id']}", headers=admin).status_code == 200
    assert client.request("PUT", f"/custom-fields/{first['id']}", headers=admin, json={"active": True}).status_code == 200
    assert "Preserved" in client.get(path, headers=admin).text
