from fastapi import HTTPException
from sqlalchemy import select

from src.app.access.service import is_superadmin, scopes_for
from src.app.departments.models.database.models import Department
from src.app.departments.organisation import affiliations, appointments
from src.app.ministry_tasks.models import TaskCard, TaskColumn
from src.app.people.models.database.models import Person

DEFAULT_COLUMNS = (("To Do", False), ("In Progress", False), ("Done", True))


def global_access(db, actor, permission):
    return "global" in scopes_for(db, actor.person_id, permission, user_id=actor.user_id)


def ministry_or_404(db, ministry_id):
    ministry = db.get(Department, ministry_id)
    if ministry is None or ministry.active is False or ministry.tasks_enabled is not True:
        raise HTTPException(404, "Ministry tasks are not available")
    return ministry


def affiliated(db, person_id, ministry_id):
    if not person_id:
        return False
    rows = affiliations()
    return db.scalar(select(rows.c.person_id).where(
        rows.c.person_id == person_id, rows.c.department_id == ministry_id,
    ).limit(1)) is not None


def can_manage(db, actor, ministry_id):
    if is_superadmin(db, actor.person_id) or global_access(db, actor, "departments.edit"):
        return True
    return ministry_id in set(db.scalars(appointments(actor.person_id))) if actor.person_id else False


def can_view(db, actor, ministry_id):
    if can_manage(db, actor, ministry_id) or global_access(db, actor, "departments.view"):
        return True
    return affiliated(db, actor.person_id, ministry_id)


def require_view(db, actor, ministry_id):
    ministry = ministry_or_404(db, ministry_id)
    if not can_view(db, actor, ministry_id):
        raise HTTPException(404, "Ministry tasks are not available")
    return ministry


def require_manage(db, actor, ministry_id):
    ministry = require_view(db, actor, ministry_id)
    if not can_manage(db, actor, ministry_id):
        raise HTTPException(403, "Only an admin or the ministry coordinator can change this board")
    return ministry


def ensure_board(db, ministry_id):
    existing = db.scalar(select(TaskColumn.id).where(TaskColumn.ministry_id == ministry_id).limit(1))
    if existing is not None:
        return
    for position, (name, completed) in enumerate(DEFAULT_COLUMNS):
        db.add(TaskColumn(ministry_id=ministry_id, name=name, position=position, marks_completed=completed))
    db.flush()


def person_name(person):
    if person is None:
        return None
    return " ".join(part for part in (person.first_name, person.last_name) if part) or "Person"


def board_people(db, ministry_id):
    rows = affiliations()
    ids = set(db.scalars(select(rows.c.person_id).where(rows.c.department_id == ministry_id)))
    people = db.scalars(select(Person).where(Person.id.in_(ids), Person.archived_at.is_(None)).order_by(
        Person.last_name, Person.first_name, Person.id,
    )).all() if ids else []
    return [{"id": person.id, "name": person_name(person)} for person in people]


def card_view(db, card):
    assignee = db.get(Person, card.assignee_person_id) if card.assignee_person_id else None
    return {
        "id": card.id,
        "column_id": card.column_id,
        "title": card.title,
        "description": card.description or "",
        "assignee_person_id": card.assignee_person_id,
        "assignee_name": person_name(assignee),
        "due_on": card.due_on.isoformat() if card.due_on else None,
        "position": card.position,
        "version": card.version,
    }


def next_position(db, column_id):
    current = db.scalars(select(TaskCard.position).where(TaskCard.column_id == column_id)).all()
    return (max(current) + 1) if current else 0
