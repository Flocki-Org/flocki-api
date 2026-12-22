from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.access.leadership import managed_groups
from src.app.access.models import Role
from src.app.access.policy import enforce_access
from src.app.access.service import get_person_access
from src.app.departments.routers import department
from src.app.groups.routers import group
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.seed import ReferenceSeed
from src.tests.users.test_account_lifecycle import portal, sign_in  # noqa: F401


def setup(portal):
    client, engine, (_, target, viewer, outside), _ = portal
    for r in (group.router, department.router):
        client.app.include_router(r, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        ReferenceSeed(db).seed()
    admin, _ = sign_in(client, "admin@example.com")
    maya, _ = sign_in(client, "maya@example.com")
    return client, engine, admin, maya, target, viewer, outside


def create(client, admin, key, leader):
    r = client.post(
        "/departments",
        headers=admin,
        json={
            "name": key,
            "ministry_type": key,
            "group_names": [key + " A", key + " B"],
            "leader_person_id": leader,
            "apply_role_defaults": True,
        },
    )
    assert r.status_code == 201, r.text
    groups = r.json()["groups"]
    combined, = [g for g in groups if g["automatic"]]
    assert not combined["rosterable"]
    return r.json()["id"], combined["id"], [g["id"] for g in groups if not g["automatic"]]


def test_leadership_and_moves_follow_only_the_granting_ministry(portal):
    client, engine, admin, maya, target, viewer, outside = setup(portal)
    mid, combined, (a, b) = create(client, admin, "hospitality", viewer)
    forbidden, _, (c, _) = create(client, admin, "service-leading", outside)
    path = f"/access/leadership/{mid}"
    assert (
        client.get(f"/access/leadership/{forbidden}", headers=maya).status_code == 403
    )
    assert client.get(path, headers=maya).json()["group_leaders"]
    assert not client.get(f"/access/leadership/{forbidden}", headers=admin).json()[
        "group_leaders"
    ]
    assert (
        client.post(
            f"/groups/{c}/members",
            headers=admin,
            json={"person_id": target, "role_name": "Leader"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/groups/{a}/members", headers=maya, json={"person_id": target}
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/access/move-member/{a}/{target}", headers=maya, json={"destination": c}
        ).status_code
        == 403
    )
    assert {row["id"] for row in client.get(path, headers=maya).json()["groups"]} == {a, b}
    assert client.post(
        f"/access/move-member/{a}/{target}", headers=maya, json={"destination": combined}
    ).status_code == 409
    move = client.post(
        f"/access/move-member/{a}/{target}", headers=maya, json={"destination": b}
    )
    assert move.status_code == 200, move.text
    audience = client.get(f"/groups/{combined}", params={"include_members": True}, headers=maya)
    assert audience.status_code == 200, audience.text
    assert [m["person"]["id"] for m in audience.json()["members"]] == [target]
    assert client.get(f"/groups/{combined}", headers=maya).json()["automatic"]
    member = f"/groups/{b}/members/{target}"
    promote = client.request("PUT", member, headers=maya, json={"role_name": "Leader"})
    assert promote.status_code == 200, promote.text
    assert client.get(path, headers=maya).json()["groups"][1]["members"][0]["leader"]
    assert (
        client.request(
            "PUT",
            f"/groups/{c}/members/{target}",
            headers=maya,
            json={"role_name": "Leader"},
        ).status_code
        == 403
    )
    assert (
        client.request(
            "PUT", member, headers=maya, json={"role_name": "Coordinator"}
        ).status_code
        == 422
    )
    with Session(engine) as db:
        assert managed_groups(db, target) == {b}
        assert any(
            s["position"] == "group_lead" and s["group_id"] == b
            for s in get_person_access(db, target).ministry_sources
        )
        rid = db.scalar(select(Role.id).where(Role.key == "elder"))
    assert (
        client.request(
            "PUT", f"/access/group-roles/{b}", headers=admin, json={"role_ids": [rid]}
        ).status_code
        == 409
    )
    assert (
        client.request(
            "PUT",
            "/access/ministry-roles/hospitality",
            headers=admin,
            json={"leader": [], "member": [], "revision": 1, "group_leaders": False},
        ).status_code
        == 409
    )
    assert (
        client.request(
            "PUT", member, headers=maya, json={"role_name": "Member"}
        ).status_code
        == 200
    )
    with Session(engine) as db:
        assert not managed_groups(db, target)
    assert (
        client.delete(f"/departments/{mid}/leaders/{viewer}", headers=admin).status_code
        == 200
    )
    assert client.get(path, headers=maya).status_code == 403
    assert client.get(f"/groups/{a}", headers=maya).status_code == 403


def test_standalone_leader_and_legacy_titles(portal):
    client, engine, admin, maya, target, viewer, outside = setup(portal)
    with Session(engine) as db:
        main = db.scalar(
            select(GroupRole).where(GroupRole.designation == "main-leader")
        )
        team, other = Group(name="Elders"), Group(name="Other")
        db.add_all([team, other])
        db.flush()
        a, b = team.id, other.id
        db.add_all(
            [
                GroupMembership(group_id=a, person_id=viewer, role_id=main.id),
                GroupMembership(
                    group_id=b,
                    person_id=viewer,
                    role=GroupRole(name="Assistant leader", is_leader=True),
                ),
            ]
        )
        db.commit()
        assert managed_groups(db, viewer) == {a}
        assert get_person_access(db, viewer).ministry_sources[0]["group_id"] == a
    assert client.get("/access/group-review", headers=maya).status_code == 403
    assert (
        client.get("/access/group-review", headers=admin).json()[0]["title"]
        == "Assistant leader"
    )
    assert (
        client.post(
            f"/groups/{a}/members", headers=maya, json={"person_id": target}
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/groups/{b}/members", headers=maya, json={"person_id": outside}
        ).status_code
        == 403
    )
    assert (
        client.request(
            "PUT",
            f"/groups/{a}/members/{target}",
            headers=maya,
            json={"role_name": "Leader"},
        ).status_code
        == 403
    )
    assert (
        client.request(
            "PUT",
            f"/groups/{a}/members/{viewer}",
            headers=admin,
            json={"role_name": "Member"},
        ).status_code
        == 200
    )
    assert client.get(f"/groups/{a}", headers=maya).status_code == 403
