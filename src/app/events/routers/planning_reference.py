"""Projection of reference data needed while editing an individual service."""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi_pagination import Page
from sqlalchemy import select

from src.app.access.directory import people_lookup
from src.app.groups.models.database.models import Group
from src.app.events.models.database.models import NamedServiceTemplate
from src.app.events.models.events import NamedTemplateSummary, NamedTemplateView
from src.app.events.permissions import plan_capabilities, require_permission, require_plan
from src.app.events.routers.event import _handle
from src.app.events.routers.named_template import _require, _summary, _view
from src.app.events.routers.planning_songs import PlanningSong, _search
from src.app.worship.daos.songDAO import SongDAO
from src.app.worship.services.lyric_search import MAX_QUERY
from src.app.events.services.eventService import EventService
from src.app.users.routers.login import get_current_user

router = APIRouter(tags=["Service planning reference"])
PREFIX = "/events/occurrences/{series_id}/{original_date}/planning"


def _editable(service, actor, series_id, original_date):
    plan = _handle(service.get_plan, series_id, original_date)
    db = service.dao.db
    require_plan(db, actor, plan)
    if plan.occurrence.status == "cancelled" or not plan_capabilities(db, actor, plan).can_edit:
        raise HTTPException(403, "This service is not editable")
    return db


@router.get(PREFIX + "/people")
def planning_people(series_id: int, original_date: date, response: Response,
                    full_name: str = Query(min_length=2, max_length=80),
                    actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = _editable(service, actor, series_id, original_date)
    return people_lookup(response, full_name, db)


@router.get(PREFIX + "/groups")
def planning_groups(series_id: int, original_date: date, response: Response,
                    actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = _editable(service, actor, series_id, original_date)
    return _scheduled_groups(response, db)


@router.get(PREFIX + "/templates", response_model=list[NamedTemplateSummary])
def planning_templates(series_id: int, original_date: date, response: Response,
                       actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = _editable(service, actor, series_id, original_date)
    require_permission(db, actor, "service_templates.use")
    response.headers["Cache-Control"] = "private, no-store"
    return [_summary(row) for row in db.scalars(select(NamedServiceTemplate).order_by(NamedServiceTemplate.name_key))]


@router.get(PREFIX + "/templates/{template_id}", response_model=NamedTemplateView)
def planning_template(series_id: int, original_date: date, template_id: int, response: Response,
                      actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = _editable(service, actor, series_id, original_date)
    require_permission(db, actor, "service_templates.use")
    response.headers["Cache-Control"] = "private, no-store"
    template = _view(db, _require(db, template_id))
    # An occurrence gets a new sermon item when it uses a template.
    # Don't surface stored links/revisions to other service records.
    return template.model_copy(update={"items": [
        row.model_copy(update={"sermon_id": None, "sermon_revision": None}) for row in template.items
    ]})


TEMPLATE_PICKERS = "/service-plan-templates/planning"


def editable_template(response: Response,
                      template_id: int | None = Query(None, gt=0), series_id: int | None = Query(None, gt=0),
                      actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = service.dao.db
    response.headers["Cache-Control"] = "private, no-store"
    if template_id is not None and series_id is not None:
        raise HTTPException(422, "Choose one template context")
    if template_id is None and series_id is None:
        require_permission(db, actor, "service_templates.create")
    else:
        require_permission(db, actor, "service_templates.view")
        require_permission(db, actor, "service_templates.edit")
        if template_id is not None:
            _require(db, template_id)
        else:
            _handle(service.get_template, series_id)
    return db


@router.get(TEMPLATE_PICKERS + "/people")
def template_people(response: Response, full_name: str = Query(min_length=2, max_length=80),
                    db=Depends(editable_template)):
    return people_lookup(response, full_name, db)


@router.get(TEMPLATE_PICKERS + "/groups")
def template_groups(response: Response, db=Depends(editable_template)):
    return _scheduled_groups(response, db)


@router.get(TEMPLATE_PICKERS + "/songs", response_model=Page[PlanningSong])
def template_songs(search: str = Query("", max_length=MAX_QUERY), page: int = Query(1, ge=1, le=100),
                   page_size: int = Query(15, ge=1, le=30), db=Depends(editable_template),
                   dao: SongDAO = Depends(SongDAO)):
    return _search(dao, search, page, page_size)


def _scheduled_groups(response, db):
    response.headers["Cache-Control"] = "private, no-store"
    query = select(Group.id, Group.name).where(
        Group.archived_at.is_(None), Group.status == "active", Group.rosterable.is_(True)
    ).order_by(Group.name, Group.id).limit(300)
    return {"items": [dict(row._mapping) for row in db.execute(query)]}
