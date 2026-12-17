import csv
import io

from fastapi import Depends, FastAPI
from sqlalchemy.orm import Session

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import enforce_access
from src.app.database import get_db
from src.app.people.models.database.models import PeopleCategory, Person, PersonCategoryLink
from src.app.people.routers import directory, person
from src.app.people.services import directory_export
from src.tests.users.test_account_lifecycle import TestPortal, portal, sign_in  # noqa: F401


VIEWS = "/people/directory/views"
EXPORT = "/people/directory/export"


def signed_in(portal, permissions=()):
    auth, engine, (_, _, maya_id, _), _ = portal
    if permissions:
        with Session(engine) as db:
            role = Role(key="directory-test", name="Directory test", name_key="directory test",
                        grants=[RoleGrant(permission=permission, scope="global") for permission in permissions])
            db.add(role)
            db.flush()
            db.add(PersonRole(person_id=maya_id, role_id=role.id))
            db.commit()
    app = FastAPI(dependencies=[Depends(enforce_access)])
    app.include_router(directory.router)
    app.include_router(person.router)
    app.dependency_overrides[get_db] = auth.app.dependency_overrides[get_db]
    admin, _ = sign_in(auth, "admin@example.com")
    maya, _ = sign_in(auth, "maya@example.com")
    return TestPortal(app), engine, admin, maya


def test_named_views_are_private_and_preserve_filter_and_column_order(portal):
    client, _, admin, maya = signed_in(portal, ("people.view",))
    payload = {"name": "  Sunday contacts  ", "settings": {
        "search": "Ada Test", "status": "member",
        "filters": {"age_min": 18, "groupId": 24, "birthdayMonth": 7},
        "columns": ["email", "lastName", "firstName"]}}
    assert client.get(VIEWS).status_code == 401
    result = client.post(VIEWS, headers=maya, json=payload)
    assert result.status_code == 201, result.text
    assert result.headers["cache-control"] == "private, no-store"
    saved = result.json()
    assert saved["name"] == "Sunday contacts"
    assert saved["settings"]["filters"]["ageMin"] == 18
    assert saved["settings"]["filters"]["groupId"] == 24
    assert saved["settings"]["columns"] == payload["settings"]["columns"]
    assert client.get(VIEWS, headers=maya).json() == [saved]
    assert client.get(VIEWS, headers=admin).json() == []
    path = f"{VIEWS}/{saved['id']}"
    assert client.request("PUT", path, headers=admin, json=payload).status_code == 404
    assert client.delete(path, headers=admin).status_code == 404
    duplicate = {**payload, "name": "SUNDAY CONTACTS"}
    assert client.post(VIEWS, headers=maya, json=duplicate).status_code == 409
    malformed = {"name": "Invalid", "settings": {"filters": {"ageMin": 50, "ageMax": 20}, "columns": ["firstName"]}}
    assert client.request("PUT", path, headers=maya, json=malformed).status_code == 422
    assert client.get(VIEWS, headers=maya).json() == [saved]
    renamed = client.request("PUT", path, headers=maya, json={**payload, "name": "Members"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Members"
    assert client.delete(path, headers=maya).status_code == 204
    assert client.get(VIEWS, headers=maya).json() == []


def test_directory_export_requires_both_directory_and_explicit_export_permission(portal):
    client, engine, _, maya = signed_in(portal, ("people.export",))
    assert client.get(EXPORT, headers=maya).status_code == 403
    assert client.get(VIEWS, headers=maya).status_code == 403
    with Session(engine) as db:
        role = db.query(Role).filter_by(key="directory-test").one()
        role.grants = [RoleGrant(permission="people.view", scope="global")]
        db.commit()
    assert client.get(VIEWS, headers=maya).status_code == 200
    assert client.get(EXPORT, headers=maya).status_code == 403
    assert client.get(EXPORT).status_code == 401


def test_csv_matches_list_filters_excludes_private_data_and_exports_across_pages(portal):
    client, engine, _, maya = signed_in(portal, ("people.view", "people.export"))
    with Session(engine) as db:
        category = PeopleCategory(name="Sunday team")
        db.add(category)
        db.flush()
        for i in range(13):
            row = Person(first_name="Ada", last_name="North", email=f"ada{i}@example.com",
                         mobile_number="+27000000000", lifecycle_status="member",
                         pastoral_notes="Not for the directory")
            row.category_links = [PersonCategoryLink(category=category)]
            db.add(row)
        db.add(Person(first_name="Ada", last_name="North", lifecycle_status="visitor"))
        db.commit()
        category_id = category.id
    args = {"full_name": "Ada North", "lifecycle_status": "member", "category_id": category_id, "page_size": 1}
    page = client.get("/people", headers=maya, params=args)
    assert page.status_code == 200, page.text
    assert page.json()["total"] == 13
    assert len(page.json()["items"]) == 1
    response = client.get(EXPORT, headers=maya, params={**args, "columns": "lastName,mobileNumber,categories"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert "attachment" in response.headers["content-disposition"]
    assert "Not for the directory" not in response.text
    rows = list(csv.reader(io.StringIO(response.text.removeprefix("\ufeff"))))
    assert rows[0] == ["Last name", "Mobile number", "Categories"]
    assert rows[1:] == [["North", "'+27000000000", "Sunday team"]] * 13
    for columns in ("pastoralNotes", "firstName,firstName", ""):
        assert client.get(EXPORT, headers=maya, params={"columns": columns}).status_code == 422
    assert client.get(EXPORT, headers=maya, params={"age_min": 10000}).status_code == 422


def test_export_size_limit_never_sends_a_partial_csv(portal, monkeypatch):
    client, _, admin, _ = signed_in(portal)
    monkeypatch.setattr(directory_export, "EXPORT_LIMIT", 1)
    result = client.get(EXPORT, headers=admin)
    assert result.status_code == 422
    assert "Add filters" in result.json()["detail"]
    assert "content-disposition" not in result.headers
