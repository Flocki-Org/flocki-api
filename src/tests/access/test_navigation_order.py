import pytest
from fastapi import Depends, FastAPI

from src.app.access.policy import enforce_access
from src.app.database import get_db
from src.app.navigation.router import router
from src.tests.users.test_account_lifecycle import TestPortal, portal, sign_in  # noqa: F401


def client_for(portal):
    client, _, _, _ = portal
    app = FastAPI(dependencies=[Depends(enforce_access)])
    app.include_router(router)
    app.dependency_overrides[get_db] = client.app.dependency_overrides[get_db]
    return TestPortal(app)


PATH = "/navigation/menu-order"
ORDER = {"sections": [{"key": "services", "links": ["sermons", "services"]},
                      {"key": "ministry-12", "links": ["ministry-12-roster"]}]}


def test_save_and_reset_only_affect_the_signed_in_account(portal):
    auth, _, _, _ = portal
    admin, _ = sign_in(auth, "admin@example.com")
    maya, _ = sign_in(auth, "maya@example.com")
    client = client_for(portal)
    assert client.get(PATH).status_code == 401
    assert client.request("PUT", PATH, json=ORDER).status_code == 401
    assert client.delete(PATH).status_code == 401
    assert client.get(PATH, headers=maya).json() == {"sections": []}
    saved = client.request("PUT", PATH, headers=maya, json=ORDER)
    assert saved.status_code == 200, saved.text
    assert saved.headers["cache-control"] == "private, no-store"
    assert client.get(PATH, headers=maya).json() == ORDER
    assert client.get(PATH, headers=admin).json() == {"sections": []}
    replacement = {"sections": [{"key": "dashboard", "links": []}]}
    assert client.request("PUT", PATH, headers=admin, json=replacement).status_code == 200
    assert client.request("PUT", PATH, headers=maya, json=replacement).json() == replacement
    assert client.delete(PATH, headers=maya).json() == {"sections": []}
    assert client.get(PATH, headers=maya).json() == {"sections": []}
    assert client.get(PATH, headers=admin).json() == replacement


@pytest.mark.parametrize("bad", [
    {**ORDER, "user_id": 123},
    {"sections": [{"key": "services"}, {"key": "services"}]},
    {"sections": [{"key": "services", "links": ["sermons", "sermons"]}]},
    {"sections": [{"key": "/settings/access"}]},
    {"sections": [{"key": "services", "links": [12]}]},
    {"sections": [{"key": f"ministry-{i}"} for i in range(501)]},
])
def test_invalid_payload_does_not_modify_saved_order(portal, bad):
    auth, _, _, _ = portal
    maya, _ = sign_in(auth, "maya@example.com")
    client = client_for(portal)
    assert client.request("PUT", PATH, headers=maya, json=ORDER).status_code == 200
    assert client.request("PUT", PATH, headers=maya, json=bad).status_code == 422
    assert client.get(PATH, headers=maya).json() == ORDER

def test_personal_pins_are_account_owned_and_nested_links_round_trip(portal):
    auth, _, _, _ = portal
    admin, _ = sign_in(auth, "admin@example.com")
    maya, _ = sign_in(auth, "maya@example.com")
    client = client_for(portal)
    payload = {"sections": [
        {"key": "ministries", "links": ["ministry-12", "worship"]},
        {"key": "ministry-12", "links": ["ministry-12-roster", "ministry-12-groups"], "pinned": True},
        {"key": "worship", "links": ["songs"], "pinned": False},
    ]}
    response = client.request("PUT", PATH, headers=maya, json=payload)
    assert response.status_code == 200, response.text
    assert client.get(PATH, headers=maya).json() == payload
    assert client.get(PATH, headers=admin).json() == {"sections": []}
    assert client.request("PUT", PATH, headers=maya, json={"sections": [{"key": "settings", "pinned": True}]}).status_code == 422
    assert client.get(PATH, headers=maya).json() == payload
    assert client.delete(PATH, headers=maya).json() == {"sections": []}
