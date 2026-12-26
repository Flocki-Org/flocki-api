from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.app.database import get_db
from src.app.domain_events.column_rules import column_rules
from src.app.ministry_tasks.models import TaskCard, TaskColumn, TaskComment
from src.app.ministry_tasks.service import (
    board_people,
    can_manage,
    can_view,
    card_or_404,
    card_view,
    column_or_404,
    columns_of,
    add_comment as add_task_comment,
    create_task,
    ensure_board,
    person_name,
    require_manage,
    require_view,
    update_task,
)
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


def _board_cards(db, cards):
    payloads = [card_view(db, card, trello=False) for card in cards]
    from src.app.trello.task_status import attach_card_payloads
    return attach_card_payloads(db, cards, payloads)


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
    cards = []
    for card, ministry, column in db.execute(query):
        mid = card.ministry_id
        if mid not in allowed:
            allowed[mid] = can_view(db, actor, mid)
        if allowed[mid]:
            cards.append(card)
            tasks.append(dict(id=card.id, ministry_id=mid, ministry=ministry, column=column,
                              title=card.title, due=card.due_on))
    from src.app.trello.task_status import attach_card_payloads
    return attach_card_payloads(db, cards, tasks)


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
        "cards": _board_cards(db, cards),
        "people": board_people(db, ministry.id),
    }


@router.post("/ministry-tasks/{ministry_id}/cards", status_code=201)
def create_card(ministry_id: int, payload: CardInput, db: Session = DB, actor=Actor):
    ministry = require_manage(db, actor, ministry_id)
    card = create_task(
        db,
        ministry_id=ministry.id,
        title=payload.title,
        description=payload.description,
        assignee_person_id=payload.assignee_person_id,
        due_on=payload.due_on,
        column_id=payload.column_id,
        created_by=actor.user_id,
        actor_id=actor.user_id,
    )
    return card_view(db, card)


@router.put("/ministry-tasks/{ministry_id}/cards/{card_id}")
def update_card(ministry_id: int, card_id: int, payload: CardUpdate, db: Session = DB, actor=Actor):
    require_view(db, actor, ministry_id)
    managing = can_manage(db, actor, ministry_id)
    fields = payload.model_fields_set
    detail_fields = {"title", "description", "assignee_person_id", "due_on"}
    if fields & detail_fields and not managing:
        raise HTTPException(403, "Only an admin or the ministry coordinator can edit this task")
    changes = {}
    if payload.column_id is not None:
        changes["column_id"] = payload.column_id
    if payload.position is not None:
        changes["position"] = payload.position
    if managing:
        if payload.title is not None:
            changes["title"] = payload.title
        if "description" in fields:
            changes["description"] = payload.description
        if "assignee_person_id" in fields:
            changes["assignee_person_id"] = payload.assignee_person_id
        if "due_on" in fields:
            changes["due_on"] = payload.due_on
    card = update_task(
        db,
        ministry_id=ministry_id,
        card_id=card_id,
        version=payload.version,
        changes=changes,
        actor_id=actor.user_id,
    )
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
    card_or_404(db, ministry_id, card_id)
    row = add_task_comment(
        db,
        task_id=card_id,
        actor_id=actor.user_id,
        author=author_name(db, actor),
        body=payload.body,
    )
    return {"id": row.id, "author": row.author, "body": row.body, "at": row.at.isoformat()}
