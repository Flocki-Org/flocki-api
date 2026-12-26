from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.app.database import get_db
from src.app.domain_events.column_rules import ENTER, column_rules
from src.app.domain_events.registry import publish
from src.app.ministry_tasks.models import TaskCard, TaskColumn, TaskComment
from src.app.ministry_tasks.service import (
    board_people,
    can_manage,
    can_view,
    card_view,
    ensure_board,
    next_position,
    person_name,
    require_manage,
    require_view,
)
from src.app.notifications.models import now
from src.app.departments.models.database.models import Department
from src.app.sermons.access import get_sermon_actor
from src.app.people.models.database.models import Person
from src.app.users.routers.login import get_current_user

router = APIRouter(tags=["Ministry tasks"])
DB = Depends(get_db)
Actor = Depends(get_current_user)


class CardInput(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    description: str = ""
    assignee_person_id: int | None = None
    due_on: date | None = None
    column_id: int | None = None


class CardUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = None
    assignee_person_id: int | None = None
    due_on: date | None = None
    column_id: int | None = None
    position: int | None = None
    version: int


class ColumnInput(BaseModel):
    marks_completed: bool = False
    name: str = Field(min_length=1, max_length=80)


class ColumnUpdate(BaseModel):
    marks_completed: bool | None = None
    name: str | None = Field(default=None, min_length=1, max_length=80)
    position: int | None = None


class CommentInput(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


def column_view(column):
    return {"id": column.id, "name": column.name, "position": column.position,
            "marks_completed": column.marks_completed}


def columns_of(db, ministry_id):
    return db.scalars(select(TaskColumn).where(TaskColumn.ministry_id == ministry_id).order_by(
        TaskColumn.position, TaskColumn.id,
    )).all()


def card_or_404(db, ministry_id, card_id):
    card = db.get(TaskCard, card_id)
    if card is None or card.ministry_id != ministry_id:
        raise HTTPException(404, "Task not found")
    return card


def column_or_404(db, ministry_id, column_id):
    column = db.get(TaskColumn, column_id)
    if column is None or column.ministry_id != ministry_id:
        raise HTTPException(404, "Column not found")
    return column


def clean_title(value):
    title = " ".join(value.split())
    if not title:
        raise HTTPException(422, "A task needs a title")
    return title


def check_assignee(db, ministry_id, person_id):
    if person_id is None:
        return
    allowed = {person["id"] for person in board_people(db, ministry_id)}
    if person_id not in allowed or db.get(Person, person_id) is None:
        raise HTTPException(422, "Assign someone who belongs to this ministry")


def author_name(db, actor):
    person = db.get(Person, actor.person_id) if actor.person_id else None
    return person_name(person) or "Someone"


def assigned_ministry_tasks(db, actor, count_only):
    if not actor.person_id:
        return 0 if count_only else []
    query = select(TaskCard, Department.name, TaskColumn.name).join_from(
        TaskCard, Department, TaskCard.ministry_id == Department.id
    ).join_from(TaskCard, TaskColumn, TaskCard.column_id == TaskColumn.id).where(
        TaskCard.assignee_person_id == actor.person_id,
        TaskColumn.ministry_id == TaskCard.ministry_id,
        Department.active.is_(True), Department.tasks_enabled.is_(True),
        TaskColumn.marks_completed.is_(False),
    ).order_by(TaskCard.due_on, TaskCard.id)
    if count_only:
        counts = query.order_by(None).with_only_columns(
            TaskCard.ministry_id, func.count(TaskCard.id)
        ).group_by(TaskCard.ministry_id)
        return sum(total for mid, total in db.execute(counts) if can_view(db, actor, mid))
    allowed = {}
    tasks = []
    for card, ministry, column in db.execute(query):
        mid = card.ministry_id
        if mid not in allowed:
            allowed[mid] = can_view(db, actor, mid)
        if allowed[mid]:
            tasks.append(dict(id=card.id, ministry_id=mid, ministry=ministry, column=column,
                              title=card.title, due=card.due_on))
    return tasks


@router.get("/my-tasks")
def task_summary(response: Response, count_only: bool = False, db: Session = DB, actor=Actor,
                 user=Depends(get_sermon_actor)):
    from src.app.people_flows import router as flows

    response.headers["Cache-Control"] = "private, no-store"
    ministry_tasks = assigned_ministry_tasks(db, actor, count_only)
    can_read = flows.visible(db, user)
    if count_only:
        count = db.scalar(select(func.count()).select_from(
            flows.assigned_runs(db, user).subquery()
        )) if can_read else 0
        return {"count": ministry_tasks + count}
    flow_tasks = flows.my_tasks(db, user) if can_read else []
    ids = {item["flow"] for item in flow_tasks}
    definitions = [flows.describe(db, flow, user) for flow in db.scalars(
        select(flows.Flow).where(flows.Flow.id.in_(ids))
    )] if ids else []
    return {"ministry_tasks": ministry_tasks, "flow_tasks": flow_tasks, "flows": definitions}


@router.get("/ministry-tasks/{ministry_id}")
def read_board(ministry_id: int, db: Session = DB, actor=Actor):
    ministry = require_view(db, actor, ministry_id)
    ensure_board(db, ministry.id)
    db.commit()
    columns = columns_of(db, ministry.id)
    cards = db.scalars(select(TaskCard).where(TaskCard.ministry_id == ministry.id).order_by(
        TaskCard.position, TaskCard.id,
    )).all()
    return {
        "ministry_id": ministry.id,
        "name": ministry.name,
        "can_manage": can_manage(db, actor, ministry.id),
        "can_move": True,
        "columns": [column_view(column) for column in columns],
        "cards": [card_view(db, card) for card in cards],
        "people": board_people(db, ministry.id),
    }


@router.post("/ministry-tasks/{ministry_id}/cards", status_code=201)
def create_card(ministry_id: int, payload: CardInput, db: Session = DB, actor=Actor):
    ministry = require_manage(db, actor, ministry_id)
    ensure_board(db, ministry.id)
    columns = columns_of(db, ministry.id)
    column = column_or_404(db, ministry.id, payload.column_id) if payload.column_id else columns[0]
    check_assignee(db, ministry.id, payload.assignee_person_id)
    card = TaskCard(
        ministry_id=ministry.id,
        column_id=column.id,
        title=clean_title(payload.title),
        description=payload.description.strip(),
        assignee_person_id=payload.assignee_person_id,
        due_on=payload.due_on,
        position=next_position(db, column.id),
        created_by=actor.user_id,
    )
    db.add(card)
    db.flush()
    from src.app.trello.outbox import enqueue_task_event
    enqueue_task_event(db, card, "TASK_CREATED")
    envelope = publish(db, ENTER, entity_id=card.id, actor_id=actor.user_id)
    envelope.entered_column_id = column.id
    db.commit()
    db.refresh(card)
    return card_view(db, card)


@router.put("/ministry-tasks/{ministry_id}/cards/{card_id}")
def update_card(ministry_id: int, card_id: int, payload: CardUpdate, db: Session = DB, actor=Actor):
    require_view(db, actor, ministry_id)
    card = card_or_404(db, ministry_id, card_id)
    if card.version != payload.version:
        raise HTTPException(409, "This task changed. Reload the board and try again.")
    managing = can_manage(db, actor, ministry_id)
    fields = payload.model_fields_set
    detail_fields = {"title", "description", "assignee_person_id", "due_on"}
    if fields & detail_fields and not managing:
        raise HTTPException(403, "Only an admin or the ministry coordinator can edit this task")
    previous_column = card.column_id
    if payload.column_id is not None:
        column_or_404(db, ministry_id, payload.column_id)
        card.column_id = payload.column_id
    if payload.position is not None:
        card.position = payload.position
    elif payload.column_id is not None:
        card.position = next_position(db, payload.column_id)
    if managing:
        if payload.title is not None:
            card.title = clean_title(payload.title)
        if "description" in fields:
            card.description = (payload.description or "").strip()
        if "assignee_person_id" in fields:
            check_assignee(db, ministry_id, payload.assignee_person_id)
            card.assignee_person_id = payload.assignee_person_id
        if "due_on" in fields:
            card.due_on = payload.due_on
    card.version += 1
    from src.app.trello.outbox import enqueue_task_event
    if card.column_id != previous_column:
        enqueue_task_event(db, card, "TASK_MOVED")
    elif payload.position is not None:
        enqueue_task_event(db, card, "TASK_REORDERED")
    elif "assignee_person_id" in fields:
        enqueue_task_event(db, card, "TASK_ASSIGNEES_CHANGED")
    else:
        enqueue_task_event(db, card, "TASK_UPDATED")
    if card.column_id != previous_column:
        envelope = publish(db, ENTER, entity_id=card.id, actor_id=actor.user_id)
        envelope.left_column_id = previous_column
        envelope.entered_column_id = card.column_id
    db.commit()
    db.refresh(card)
    return card_view(db, card)


@router.post("/ministry-tasks/{ministry_id}/columns", status_code=201)
def create_column(ministry_id: int, payload: ColumnInput, db: Session = DB, actor=Actor):
    require_manage(db, actor, ministry_id)
    ensure_board(db, ministry_id)
    name = " ".join(payload.name.split())
    if not name:
        raise HTTPException(422, "A column needs a name")
    position = len(columns_of(db, ministry_id))
    column = TaskColumn(ministry_id=ministry_id, name=name, position=position,
                        marks_completed=payload.marks_completed)
    db.add(column)
    db.commit()
    db.refresh(column)
    return column_view(column)


@router.put("/ministry-tasks/{ministry_id}/columns/{column_id}")
def update_column(ministry_id: int, column_id: int, payload: ColumnUpdate, db: Session = DB, actor=Actor):
    require_manage(db, actor, ministry_id)
    column = column_or_404(db, ministry_id, column_id)
    if payload.name is not None:
        name = " ".join(payload.name.split())
        if not name:
            raise HTTPException(422, "A column needs a name")
        column.name = name
    if payload.marks_completed is not None:
        column.marks_completed = payload.marks_completed
    if payload.position is not None:
        ordered = [row for row in columns_of(db, ministry_id) if row.id != column.id]
        index = max(0, min(payload.position, len(ordered)))
        ordered.insert(index, column)
        for position, row in enumerate(ordered):
            row.position = position
    db.commit()
    return column_view(column)


@router.delete("/ministry-tasks/{ministry_id}/columns/{column_id}")
def delete_column(ministry_id: int, column_id: int, db: Session = DB, actor=Actor):
    require_manage(db, actor, ministry_id)
    column = column_or_404(db, ministry_id, column_id)
    if len(columns_of(db, ministry_id)) < 2:
        raise HTTPException(409, "Keep at least one column")
    if db.scalar(select(TaskCard.id).where(TaskCard.column_id == column.id).limit(1)):
        raise HTTPException(409, "Move the cards out of this column before deleting it")
    if column_rules(db, column.id):
        raise HTTPException(409, "Remove the notification rules for this column before deleting it")
    db.delete(column)
    db.commit()
    return {"ok": True}


@router.get("/ministry-tasks/{ministry_id}/cards/{card_id}/comments")
def list_comments(ministry_id: int, card_id: int, db: Session = DB, actor=Actor):
    require_view(db, actor, ministry_id)
    card_or_404(db, ministry_id, card_id)
    rows = db.scalars(select(TaskComment).where(TaskComment.task_id == card_id).order_by(TaskComment.id)).all()
    return [{"id": row.id, "author": row.author, "body": row.body, "at": row.at.isoformat()} for row in rows]


@router.post("/ministry-tasks/{ministry_id}/cards/{card_id}/comments", status_code=201)
def add_comment(ministry_id: int, card_id: int, payload: CommentInput, db: Session = DB, actor=Actor):
    require_view(db, actor, ministry_id)
    card = card_or_404(db, ministry_id, card_id)
    body = payload.body.strip()
    if not body:
        raise HTTPException(422, "Write a comment")
    row = TaskComment(task_id=card_id, actor=actor.user_id, author=author_name(db, actor), body=body, at=now())
    db.add(row)
    db.flush()
    from src.app.trello.outbox import enqueue_task_event
    enqueue_task_event(db, card, "TASK_COMMENT_ADDED", extra={"comment_id": row.id})
    db.commit()
    db.refresh(row)
    return {"id": row.id, "author": row.author, "body": row.body, "at": row.at.isoformat()}
