"""Authenticated, church-wide library of reusable order-of-service drafts."""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.database import get_db
from src.app.events.models.database.models import NamedServiceTemplate
from src.app.events.models.events import (
    NamedTemplateInput,
    NamedTemplateItem,
    NamedTemplateSummary,
    NamedTemplateView,
)
from src.app.groups.models.database.models import Group
from src.app.people.models.database.models import Person
from src.app.sermons.access import get_sermon_actor
from src.app.events.permissions import require_permission
from src.app.worship.models.database.models import Song

router = APIRouter(
    prefix="/service-plan-templates",
    tags=["Service plan templates"],
)


def _require(db: Session, template_id: int):
    row = db.get(NamedServiceTemplate, template_id)
    if row is None:
        raise HTTPException(404, "Service template not found")
    return row


def _summary(row):
    return NamedTemplateSummary(id=row.id, name=row.name, item_count=len(row.items))


def _view(db: Session, row):
    items = []
    for stored in row.items:
        item = dict(stored)
        if item.get("song_id") and (song := db.get(Song, item["song_id"])):
            item["song_name"] = song.name
        elif item.get("song_id"):
            item["song_id"] = None
            item["title"] = item.get("title") or item.get("song_name") or "Song"
        if item.get("person_id") and (person := db.get(Person, item["person_id"])):
            item["person_display_name"] = _person_label(person)
        elif item.get("person_id"):
            item["person_id"] = None
            item["person_name"] = item.get("person_name") or item.get("person_display_name")
        if item.get("assigned_group_id") is not None:
            group = db.get(Group, item["assigned_group_id"])
            item["assigned_group_name"] = group.name if group else None
            if group is None:
                item["assigned_group_id"] = None
        items.append(NamedTemplateItem.model_validate(item))
    return NamedTemplateView(**_summary(row).model_dump(), items=items)


def _person_label(person):
    return " ".join(filter(None, (person.preferred_name or person.first_name, person.last_name)))


def _save(db: Session, row, payload: NamedTemplateInput):
    items = []
    for item in payload.items:
        data = item.model_dump(mode="json")
        if item.song_id is not None:
            song = db.get(Song, item.song_id)
            if song is None:
                raise HTTPException(400, "A selected song no longer exists")
            data["song_name"] = song.name
        if item.person_id is not None:
            person = db.get(Person, item.person_id)
            if person is None:
                raise HTTPException(400, "A selected person no longer exists")
            data["person_display_name"] = _person_label(person)
        if item.assigned_group_id is not None and not db.scalar(
            select(Group.id).where(Group.id == item.assigned_group_id, Group.rosterable.is_(True))
        ):
            raise HTTPException(400, "A selected group no longer exists")
        items.append(data)
    row.name = payload.name
    row.name_key = payload.name.casefold()
    row.items = items
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "A template with that name already exists") from exc
    return _view(db, row)


@router.get("", response_model=list[NamedTemplateSummary])
def list_templates(db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "service_templates.view")
    rows = db.scalars(select(NamedServiceTemplate).order_by(NamedServiceTemplate.name_key))
    return [_summary(row) for row in rows]


@router.post("", response_model=NamedTemplateView, status_code=status.HTTP_201_CREATED)
def create_template(payload: NamedTemplateInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "service_templates.create")
    return _save(db, NamedServiceTemplate(), payload)


@router.get("/{template_id}", response_model=NamedTemplateView)
def read_template(template_id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "service_templates.view")
    return _view(db, _require(db, template_id))


@router.put("/{template_id}", response_model=NamedTemplateView)
def update_template(template_id: int, payload: NamedTemplateInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "service_templates.edit")
    return _save(db, _require(db, template_id), payload)


@router.delete("/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_template(template_id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "service_templates.delete")
    db.delete(_require(db, template_id))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
