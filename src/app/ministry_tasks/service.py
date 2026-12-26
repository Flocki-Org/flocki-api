from fastapi import HTTPException
from sqlalchemy import select

from src.app.access.service import is_superadmin, scopes_for
from src.app.departments.models.database.models import Department
from src.app.departments.organisation import affiliations, appointments
from src.app.ministry_tasks.models import TaskCard, TaskColumn, TaskComment
from src.app.notifications.models import now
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


def card_view(db, card, *, trello=True):
    assignee = db.get(Person, card.assignee_person_id) if card.assignee_person_id else None
    payload = {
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
    if trello:
        from src.app.trello.task_status import attach_card_payload
        return attach_card_payload(db, card, payload)
    return payload


def next_position(db, column_id):
    current = db.scalars(select(TaskCard.position).where(TaskCard.column_id == column_id)).all()
    return (max(current) + 1) if current else 0


def clean_title(value):
    title = " ".join((value or "").split())
    if not title:
        raise HTTPException(422, "A task needs a title")
    return title[:160]


def check_assignee(db, ministry_id, person_id):
    if person_id is None:
        return
    allowed = {person["id"] for person in board_people(db, ministry_id)}
    if person_id not in allowed or db.get(Person, person_id) is None:
        raise HTTPException(422, "Assign someone who belongs to this ministry")


def column_or_404(db, ministry_id, column_id):
    column = db.get(TaskColumn, column_id)
    if column is None or column.ministry_id != ministry_id:
        raise HTTPException(404, "Column not found")
    return column


def card_or_404(db, ministry_id, card_id):
    card = db.get(TaskCard, card_id)
    if card is None or card.ministry_id != ministry_id:
        raise HTTPException(404, "Task not found")
    return card


def columns_of(db, ministry_id):
    return db.scalars(select(TaskColumn).where(TaskColumn.ministry_id == ministry_id).order_by(
        TaskColumn.position, TaskColumn.id,
    )).all()


def create_task(
    db,
    *,
    ministry_id,
    title,
    created_by,
    description="",
    assignee_person_id=None,
    due_on=None,
    column_id=None,
    actor_id=None,
    notify=True,
    commit=True,
):
    """Create a ministry task through the native board rules."""
    ministry_or_404(db, ministry_id)
    ensure_board(db, ministry_id)
    columns = columns_of(db, ministry_id)
    column = column_or_404(db, ministry_id, column_id) if column_id else columns[0]
    check_assignee(db, ministry_id, assignee_person_id)
    card = TaskCard(
        ministry_id=ministry_id,
        column_id=column.id,
        title=clean_title(title),
        description=(description or "").strip(),
        assignee_person_id=assignee_person_id,
        due_on=due_on,
        position=next_position(db, column.id),
        created_by=created_by,
        column_entered_at=now(),
    )
    db.add(card)
    db.flush()
    from src.app.domain_events.column_rules import ENTER
    from src.app.domain_events.registry import publish
    from src.app.trello.outbox import enqueue_task_event
    enqueue_task_event(db, card, "TASK_CREATED")
    if notify and actor_id:
        envelope = publish(db, ENTER, entity_id=card.id, actor_id=actor_id)
        envelope.entered_column_id = column.id
    if commit:
        db.commit()
        db.refresh(card)
    return card


def update_task(
    db,
    *,
    ministry_id,
    card_id,
    version,
    changes: dict,
    actor_id=None,
    notify=True,
    commit=True,
):
    """Apply a versioned ministry task update. Callers decide which fields are allowed."""
    card = card_or_404(db, ministry_id, card_id)
    if card.version != version:
        raise HTTPException(409, "This task changed. Reload the board and try again.")
    previous_column = card.column_id
    if "column_id" in changes and changes["column_id"] is not None:
        column_or_404(db, ministry_id, changes["column_id"])
        card.column_id = changes["column_id"]
    if "position" in changes and changes["position"] is not None:
        card.position = changes["position"]
    elif "column_id" in changes and changes["column_id"] is not None:
        card.position = next_position(db, changes["column_id"])
    if "title" in changes and changes["title"] is not None:
        card.title = clean_title(changes["title"])
    if "description" in changes:
        card.description = (changes["description"] or "").strip()
    if "assignee_person_id" in changes:
        check_assignee(db, ministry_id, changes["assignee_person_id"])
        card.assignee_person_id = changes["assignee_person_id"]
    if "due_on" in changes:
        card.due_on = changes["due_on"]
    card.version += 1
    from src.app.domain_events.column_rules import ENTER
    from src.app.domain_events.registry import publish
    from src.app.trello.outbox import enqueue_task_event
    if card.column_id != previous_column:
        card.column_entered_at = now()
        enqueue_task_event(db, card, "TASK_MOVED")
    elif "position" in changes and changes["position"] is not None:
        enqueue_task_event(db, card, "TASK_REORDERED")
    elif "assignee_person_id" in changes:
        enqueue_task_event(db, card, "TASK_ASSIGNEES_CHANGED")
    else:
        enqueue_task_event(db, card, "TASK_UPDATED")
    if notify and card.column_id != previous_column and actor_id:
        envelope = publish(db, ENTER, entity_id=card.id, actor_id=actor_id)
        envelope.left_column_id = previous_column
        envelope.entered_column_id = card.column_id
    if commit:
        db.commit()
        db.refresh(card)
    return card


def add_comment(db, *, task_id, actor_id, author, body, commit=True):
    """Append a ministry task comment through the native comment rules."""
    text = (body or "").strip()
    if not text:
        raise HTTPException(422, "Write a comment")
    row = TaskComment(task_id=task_id, actor=actor_id, author=author, body=text[:4000], at=now())
    db.add(row)
    db.flush()
    card = db.get(TaskCard, task_id)
    from src.app.trello.outbox import enqueue_task_event
    if card is not None:
        enqueue_task_event(db, card, "TASK_COMMENT_ADDED", extra={"comment_id": row.id})
    if commit:
        db.commit()
        db.refresh(row)
    return row
