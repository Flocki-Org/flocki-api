"""Ministry task column bindings for Notification Rules."""
from types import SimpleNamespace

from sqlalchemy import select

from src.app.departments.models.database.models import Department, DepartmentGroup
from src.app.departments.organisation import affiliations
from src.app.domain_events.models import Rule
from src.app.groups.models.database.models import Group
from src.app.ministry_tasks.models import TaskColumn
from src.app.ministry_tasks.service import can_manage
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User

ENTER = "ministry_task.column_entered"
LEFT = "ministry_task.column_left"
COLUMN_EVENTS = (ENTER, LEFT)


def actor_token(user):
    return SimpleNamespace(user_id=user.id, person_id=user.person_id)


def column_ministry(db, column_id):
    column = db.get(TaskColumn, column_id) if column_id else None
    if column is None:
        return None, None
    ministry = db.get(Department, column.ministry_id)
    if ministry is None or ministry.active is False or ministry.tasks_enabled is not True:
        return column, None
    return column, ministry


def can_manage_column(db, user, column_id):
    column, ministry = column_ministry(db, column_id)
    return bool(column and ministry and can_manage(db, actor_token(user), ministry.id))


def managed_columns(db, user, *, admin=False):
    rows = db.execute(
        select(TaskColumn, Department)
        .join(Department, Department.id == TaskColumn.ministry_id)
        .where(Department.active.is_(True), Department.tasks_enabled.is_(True))
        .order_by(Department.name, TaskColumn.position, TaskColumn.id)
    ).all()
    token = actor_token(user)
    return [
        dict(id=column.id, ministry_id=ministry.id, label=f"{ministry.name} / {column.name}")
        for column, ministry in rows
        if admin or can_manage(db, token, ministry.id)
    ]


def column_rules(db, column_id):
    return list(db.scalars(select(Rule).where(Rule.column_id == column_id)))


def board_options(db, columns):
    ministry_ids = {column["ministry_id"] for column in columns}
    if not ministry_ids:
        return {}, []
    rows = affiliations()
    person_ids = set(db.scalars(select(rows.c.person_id).where(rows.c.department_id.in_(ministry_ids))))
    groups = dict(db.execute(
        select(Group.id, Group.name)
        .join(DepartmentGroup, DepartmentGroup.group_id == Group.id)
        .where(DepartmentGroup.department_id.in_(ministry_ids), Group.status == "active", Group.archived_at.is_(None))
        .order_by(Group.name, Group.id)
    ).all())
    people = []
    if person_ids:
        accounts = db.execute(
            select(User.id, User.first_name, User.last_name, Person.first_name, Person.last_name)
            .join(Person, Person.id == User.person_id)
            .where(User.enabled.is_(True), User.person_id.in_(person_ids), Person.archived_at.is_(None))
        ).all()
        for user_id, first, last, legal_first, legal_last in accounts:
            label = " ".join(part for part in (legal_first or first, legal_last or last) if part)
            people.append({"id": str(user_id), "label": label or f"Account {user_id}", "scope_ids": []})
        people.sort(key=lambda item: (item["label"].casefold(), item["id"]))
    return groups, people
