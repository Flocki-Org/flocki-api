"""Narrow song lookups owned by the service planner, not the song library."""
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi_pagination import Page, Params
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, distinct, func, or_, select
from sqlalchemy.orm import aliased

from src.app.events.daos.eventDAO import effective_date_column, three_month_window_start
from src.app.events.models.database.models import EventOccurrence, ServicePlanItem
from src.app.events.models.events import PlanView
from src.app.events.permissions import active_groups, forbid, grant_scopes, plan_capabilities, require_plan
from src.app.events.routers.event import _handle
from src.app.events.services.eventService import EventService
from src.app.sermons.models import Sermon
from src.app.users.models.login import TokenData
from src.app.users.routers.login import get_current_user
from src.app.worship.daos.songDAO import SongDAO
from src.app.worship.models.database.models import Sheet, Song
from src.app.worship.models.songs import SheetType
from src.app.worship.services.lyric_search import MAX_QUERY
from src.app.worship.services.service_song_suggestions import (
    ServiceSongFocus, SuggestedSong, lyric_focus_terms, rank_service_songs,
)

router = APIRouter(
    prefix="/events/occurrences/{series_id}/{original_date}/planning", tags=["Service planning lookups"]
)


class PlanningSong(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str | None = None
    secondary_name: str | None = None
    code: str | None = None
    song_key: str | None = None
    themes: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    scripture_references: list[str] = Field(default_factory=list)


class PlanningSongUsage(BaseModel):
    song_id: int
    last_used: date | None = None
    times_used_last_3_months: int = 0


class ChartOption(BaseModel):
    type: SheetType
    sheet_key: str | None = None


class PlanningSongCharts(BaseModel):
    song_key: str | None = None
    sheets: list[ChartOption] = Field(default_factory=list)


def planning_editor_context(
    series_id: int,
    original_date: date,
    response: Response,
    events: EventService = Depends(EventService),
    actor: TokenData = Depends(get_current_user),
) -> PlanView:
    """Use the permissions on this occurrence, not visibility of the calendar or library."""
    plan = _handle(events.get_plan, series_id, original_date)
    db = events.dao.db
    require_plan(db, actor, plan)
    caps = plan_capabilities(db, actor, plan)
    if not caps.can_edit and not caps.can_edit_songs:
        forbid()
    if plan.occurrence.status == "cancelled":
        raise HTTPException(409, "This service was cancelled.")
    response.headers["Cache-Control"] = "private, no-store"
    return caps


def _search(dao: SongDAO, search: str, page: int, page_size: int) -> Page[PlanningSong]:
    params = Params(page=page, size=page_size)
    term = search.strip()
    if len(term) < 2:
        return Page[PlanningSong].create(items=[], params=params, total=0)
    result = dao.get_all_songs(params, search=term, search_scope="combined", sort_by="relevance")
    return Page[PlanningSong].create(
        items=[PlanningSong.model_validate(row) for row in result.items], params=params, total=result.total,
    )


@router.get("/songs", response_model=Page[PlanningSong])
def planning_songs(
    search: str = Query("", max_length=MAX_QUERY),
    page: int = Query(1, ge=1, le=100),
    page_size: int = Query(15, ge=1, le=30),
    context: PlanView = Depends(planning_editor_context),
    dao: SongDAO = Depends(SongDAO),
):
    return _search(dao, search, page, page_size)


@router.post("/song-suggestions", response_model=list[SuggestedSong])
def planning_song_suggestions(
    focus: ServiceSongFocus,
    context: PlanView = Depends(planning_editor_context),
    dao: SongDAO = Depends(SongDAO),
):
    if not any(value.strip() for value in (focus.theme, focus.sermon_title, focus.passage)):
        return []
    scores = dao.service_lyric_scores(lyric_focus_terms(focus), focus.exclude_song_ids)
    return rank_service_songs(dao.get_service_song_candidates(), focus, lyric_scores=scores)


def _past_usage_visibility(db, actor):
    """Apply actual occurrence assignments before aggregating limited-access history."""
    scopes = grant_scopes(db, actor, "services.view")
    if "global" in scopes:
        return None
    person_id = getattr(actor, "person_id", None)
    entries = aliased(ServicePlanItem)
    visible = []
    if person_id is not None and "assigned" in scopes:
        is_direct = (select(entries.id)
                     .outerjoin(Sermon, Sermon.id == entries.sermon_id)
                     .where(entries.occurrence_id == EventOccurrence.id, or_(
                         and_(Sermon.id.is_(None), entries.person_id == person_id),
                         Sermon.preacher_id == person_id,
                     )).correlate(EventOccurrence).exists())
        visible.extend([EventOccurrence.service_leader_id == person_id,
                        and_(EventOccurrence.plan_initialised.is_(True), is_direct)])
    groups = active_groups(db, actor) if "team" in scopes else set()
    if groups:
        has_team = (select(entries.id)
                    .where(entries.occurrence_id == EventOccurrence.id, entries.assigned_group_id.in_(groups))
                    .correlate(EventOccurrence).exists())
        visible.extend([EventOccurrence.worship_team_group_id.in_(groups),
                        and_(EventOccurrence.plan_initialised.is_(True), has_team)])
    return or_(*visible) if visible else False


@router.get("/song-usage", response_model=list[PlanningSongUsage])
def planning_song_usage(
    song_ids: list[Annotated[int, Field(gt=0)]] = Query(min_length=1, max_length=100),
    context: PlanView = Depends(planning_editor_context),
    events: EventService = Depends(EventService),
    actor: TokenData = Depends(get_current_user),
):
    cutoff = context.occurrence.date
    window_start = three_month_window_start(cutoff)
    ids = list(dict.fromkeys(song_ids))
    db = events.dao.db
    effective_date = effective_date_column()
    query = (select(ServicePlanItem.song_id, func.max(effective_date),
                    func.count(distinct(EventOccurrence.id)).filter(effective_date >= window_start))
             .join(EventOccurrence, EventOccurrence.id == ServicePlanItem.occurrence_id)
             .where(ServicePlanItem.song_id.in_(ids), EventOccurrence.status != "cancelled",
                    EventOccurrence.plan_status == "final", effective_date < cutoff)
             .group_by(ServicePlanItem.song_id))
    visibility = _past_usage_visibility(db, actor)
    if visibility is not None:
        query = query.where(visibility)
    summaries = {song_id: PlanningSongUsage(song_id=song_id, last_used=last, times_used_last_3_months=count)
                 for song_id, last, count in db.execute(query)}
    return [summaries.get(song_id, PlanningSongUsage(song_id=song_id)) for song_id in ids]


@router.get("/song-charts/{song_id}", response_model=PlanningSongCharts)
def planning_song_charts(
    song_id: int,
    context: PlanView = Depends(planning_editor_context),
    dao: SongDAO = Depends(SongDAO),
):
    db = dao.db
    song = db.execute(select(Song.song_key).where(Song.id == song_id)).one_or_none()
    if song is None:
        raise HTTPException(404, "Song not found.")
    options = db.execute(
        select(Sheet.type, Sheet.sheet_key).where(
            Sheet.song_id == song_id, Sheet.media_item_id.is_not(None), Sheet.type.in_((SheetType.GUITAR, SheetType.LEAD, SheetType.PIANO))
        ).order_by(Sheet.type, Sheet.sheet_key, Sheet.id)
    )
    return PlanningSongCharts(song_key=song.song_key, sheets=[
        ChartOption(type=kind, sheet_key=key) for kind, key in options
    ])
