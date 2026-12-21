from fastapi import Depends
from sqlalchemy.orm import Session

from src.app.access.policy import enforce_access
from src.app.departments.models.database.models import Department, DepartmentPerson
from src.app.departments.routers import department
from src.app.domain_events.models import DomainEvent, Rule
from src.app.domain_events.registry import seed_catalogue
from src.app.domain_events.router import router as notification_rules
from src.app.ministry_tasks import router as ministry_tasks
from src.tests.users.test_account_lifecycle import portal, sign_in


def mount(client, engine):
    with Session(engine) as db:
        seed_catalogue(db)
        db.commit()
    for router in (department.router, ministry_tasks.router, notification_rules):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])


def test_maintenance_starts_with_tasks_and_members_can_move_cards(portal):
    client, engine, (admin_id, lydia, maya, _), _ = portal
    mount(client, engine)
    admin, _ = sign_in(client, "admin@example.com")

    hospitality = client.request("POST", "/departments", headers=admin, json={
        "name": "Welcome", "ministry_type": "hospitality",
    })
    assert hospitality.status_code == 201, hospitality.text
    assert hospitality.json()["tasks_enabled"] is False
    assert client.get(f"/ministry-tasks/{hospitality.json()['id']}", headers=admin).status_code == 404

    created = client.request("POST", "/departments", headers=admin, json={
        "name": "Buildings", "ministry_type": "maintenance",
    })
    assert created.status_code == 201, created.text
    ministry = created.json()
    assert ministry["tasks_enabled"] is True
    board = client.get(f"/ministry-tasks/{ministry['id']}", headers=admin)
    assert board.status_code == 200, board.text
    assert [column["name"] for column in board.json()["columns"]] == ["To Do", "In Progress", "Done"]
    assert board.json()["can_manage"] is True

    todo, doing, done = board.json()["columns"]
    assert [col["marks_completed"] for col in (todo, doing, done)] == [False, False, True]
    done_url = f"/ministry-tasks/{ministry['id']}/columns/{done['id']}"
    renamed_done = client.request("PUT", done_url, headers=admin, json={"name": "Resolved"})
    assert renamed_done.json()["marks_completed"] is True
    changed = client.request("PUT", done_url, headers=admin, json={"marks_completed": False})
    assert changed.json()["marks_completed"] is False
    card = client.request("POST", f"/ministry-tasks/{ministry['id']}/cards", headers=admin, json={
        "title": "Fix the hall light", "column_id": todo["id"],
    })
    assert card.status_code == 201, card.text

    extra = client.request("POST", f"/ministry-tasks/{ministry['id']}/columns", headers=admin, json={"name": "Waiting", "marks_completed": True})
    assert extra.status_code == 201, extra.text
    assert extra.json()["marks_completed"] is True
    renamed = client.request(
        "PUT", f"/ministry-tasks/{ministry['id']}/columns/{extra.json()['id']}",
        headers=admin, json={"name": "On hold"},
    )
    assert renamed.status_code == 200 and renamed.json()["name"] == "On hold"

    with Session(engine) as db:
        db.add(DepartmentPerson(department_id=ministry["id"], person_id=maya))
        db.commit()
    member, _ = sign_in(client, "maya@example.com")
    visible = client.get(f"/ministry-tasks/{ministry['id']}", headers=member)
    assert visible.status_code == 200, visible.text
    assert visible.json()["can_manage"] is False
    assert visible.json()["columns"][-1]["marks_completed"] is True
    assert client.request("PUT", done_url, headers=member, json={"marks_completed": True}).status_code == 403
    moved = client.request(
        "PUT", f"/ministry-tasks/{ministry['id']}/cards/{card.json()['id']}",
        headers=member,
        json={"column_id": doing["id"], "version": card.json()["version"]},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["column_id"] == doing["id"]
    denied = client.request(
        "PUT", f"/ministry-tasks/{ministry['id']}/cards/{card.json()['id']}",
        headers=member,
        json={"title": "Changed", "version": moved.json()["version"]},
    )
    assert denied.status_code == 403
    comment = client.request(
        "POST", f"/ministry-tasks/{ministry['id']}/cards/{card.json()['id']}/comments",
        headers=member, json={"body": "Bulb is on order"},
    )
    assert comment.status_code == 201, comment.text

    hidden = client.request("PUT", f"/departments/{ministry['id']}", headers=admin, json={"tasks_enabled": False})
    assert hidden.status_code == 200 and hidden.json()["tasks_enabled"] is False
    assert client.get(f"/ministry-tasks/{ministry['id']}", headers=admin).status_code == 404
    restored = client.request("PUT", f"/departments/{ministry['id']}", headers=admin, json={"tasks_enabled": True})
    assert restored.status_code == 200
    again = client.get(f"/ministry-tasks/{ministry['id']}", headers=admin)
    assert again.status_code == 200
    assert any(row["title"] == "Fix the hall light" for row in again.json()["cards"])

    blocked = client.request(
        "DELETE", f"/ministry-tasks/{ministry['id']}/columns/{doing['id']}", headers=admin,
    )
    assert blocked.status_code == 409


def test_column_moves_publish_events_and_column_rules_can_be_edited(portal):
    client, engine, (_admin_person, _lydia, maya, _), admin_id = portal
    mount(client, engine)
    admin, _ = sign_in(client, "admin@example.com")
    created = client.request("POST", "/departments", headers=admin, json={
        "name": "Buildings", "ministry_type": "maintenance",
    })
    ministry = created.json()
    board = client.get(f"/ministry-tasks/{ministry['id']}", headers=admin).json()
    todo, doing, _done = board["columns"]
    card = client.request("POST", f"/ministry-tasks/{ministry['id']}/cards", headers=admin, json={
        "title": "Fix the hall light", "column_id": todo["id"],
    }).json()

    with Session(engine) as db:
        events = db.query(DomainEvent).filter(DomainEvent.entity_id == card["id"]).all()
        assert len(events) == 1
        assert events[0].event_type == "ministry_task.column_entered"
        assert events[0].entered_column_id == todo["id"]
        db.add(DepartmentPerson(department_id=ministry["id"], person_id=maya))
        db.commit()

    unchanged = client.request(
        "PUT", f"/ministry-tasks/{ministry['id']}/cards/{card['id']}",
        headers=admin, json={"title": "Fix the hall light", "version": card["version"]},
    )
    assert unchanged.status_code == 200, unchanged.text
    moved = client.request(
        "PUT", f"/ministry-tasks/{ministry['id']}/cards/{card['id']}",
        headers=admin, json={"column_id": doing["id"], "version": unchanged.json()["version"]},
    )
    assert moved.status_code == 200, moved.text

    with Session(engine) as db:
        events = db.query(DomainEvent).filter(DomainEvent.entity_id == card["id"]).order_by(DomainEvent.id).all()
        assert len(events) == 2
        assert events[1].left_column_id == todo["id"]
        assert events[1].entered_column_id == doing["id"]

    rule = client.request("POST", "/notification-rules", headers=admin, json={
        "event_type": "ministry_task.column_entered",
        "column_id": doing["id"],
        "target_kind": "person",
        "target_id": str(admin_id),
        "notify_actor": False,
    })
    assert rule.status_code == 201, rule.text
    assert rule.json()["column_id"] == doing["id"]
    listed = client.get("/notification-rules", headers=admin)
    assert listed.status_code == 200, listed.text
    assert any(row["id"] == doing["id"] for row in listed.json()["task_columns"])
    assert any(row["id"] == rule.json()["id"] for row in listed.json()["rules"])

    member, _ = sign_in(client, "maya@example.com")
    denied = client.request("POST", "/notification-rules", headers=member, json={
        "event_type": "ministry_task.column_left",
        "column_id": todo["id"],
        "target_kind": "person",
        "target_id": str(admin_id),
    })
    assert denied.status_code == 403

    blocked = client.request(
        "DELETE", f"/ministry-tasks/{ministry['id']}/columns/{doing['id']}", headers=admin,
    )
    assert blocked.status_code == 409
    with Session(engine) as db:
        assert db.query(Rule).filter(Rule.column_id == doing["id"]).count() == 1


def test_notification_rule_column_fits_all_supported_targets():
    from typing import get_args
    from src.app.domain_events.rule_input import RuleInput

    # SQLite does not enforce VARCHAR lengths, but PostgreSQL does.
    targets = get_args(RuleInput.model_fields["target_kind"].annotation)
    assert "slack_dm_group" in targets
    assert Rule.__table__.c.target_kind.type.length >= max(map(len, targets))


def test_global_tasks_respects_assignment_access_and_completion(portal):
    client, engine, (_, _, maya, _), _ = portal
    mount(client, engine)
    admin, _ = sign_in(client, "admin@example.com")
    member, _ = sign_in(client, "maya@example.com")
    mid = client.request("POST", "/departments", headers=admin, json={
        "name": "Buildings", "ministry_type": "maintenance",
    }).json()["id"]
    with Session(engine) as db:
        db.add(DepartmentPerson(department_id=mid, person_id=maya))
        db.commit()
    path = f"/ministry-tasks/{mid}"
    todo, _, done = client.get(path, headers=admin).json()["columns"]
    card = client.request("POST", path + "/cards", headers=admin, json={
        "title": "Fix gate", "assignee_person_id": maya, "due_on": "2026-12-23",
    }).json()
    assert client.get("/my-tasks", headers=admin).json()["ministry_tasks"] == []
    assert client.get("/my-tasks", params={"count_only": True}, headers=admin).json() == {"count": 0}
    result = client.get("/my-tasks", headers=member).json()
    assert result["ministry_tasks"] == [dict(id=card["id"], ministry_id=mid, ministry="Buildings",
                                             column=todo["name"], title="Fix gate", due="2026-12-23")]
    assert client.get("/my-tasks", params={"count_only": True}, headers=member).json()["count"] == 1
    client.request("PUT", f"{path}/columns/{done['id']}", headers=admin, json={"name": "Resolved"})
    for column, count in [(done, 0), (todo, 1)]:
        card = client.request("PUT", f"{path}/cards/{card['id']}", headers=member,
                              json={"version": card["version"], "column_id": column["id"]}).json()
        assert len(client.get("/my-tasks", headers=member).json()["ministry_tasks"]) == count
    client.request("PUT", f"/departments/{mid}", headers=admin, json={"tasks_enabled": False})
    assert client.get("/my-tasks", headers=member).json()["ministry_tasks"] == []
