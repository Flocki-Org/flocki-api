"""Bounded global search. Selects only display fields and honors module access."""
import datetime as dt
from collections import defaultdict
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from fastapi_pagination import Params
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from src.app.access.service import load_grants
from src.app.database import get_db
from src.app.departments.models.database.models import Department
from src.app.events.models.database.models import EventOccurrence, NamedServiceTemplate
from src.app.events.permissions import visible_occurrences
from src.app.events.services.eventService import EventService
from src.app.groups.models.database.models import Group, GroupCategory
from src.app.people.models.database.models import Household, Person
from src.app.sermons.models import Sermon, SermonSeries
from src.app.users.models.login import TokenData
from src.app.users.routers.login import get_current_user
from src.app.worship.daos.songDAO import SongDAO

router = APIRouter(tags=["Global search"])
MAX_PER_KIND = 5
Kind = Literal["person", "household", "group", "ministry", "song", "sermon", "event", "service", "template"]


class SearchHit(BaseModel):
    kind: Kind
    id: int
    title: str
    subtitle: str | None = None
    badge: str | None = None
    original_date: dt.date | None = None


def context_line(*values):
    return " · ".join(value.strip() for value in values if value and value.strip()) or None


def title_rank(column, term, prefix):
    return case((func.lower(column) == term.lower(), 0), (column.ilike(prefix, escape="\\"), 1), else_=2)


@router.get("/search", response_model=list[SearchHit])
def global_search(response: Response, q: str = Query(min_length=2, max_length=100),
                  db: Session = Depends(get_db), actor: TokenData = Depends(get_current_user),
                  events: EventService = Depends(EventService)):
    response.headers["Cache-Control"] = "private, no-store"
    term = " ".join(q.split())
    if len(term) < 2:
        return []
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    prefix, like = escaped + "%", "%" + escaped + "%"
    scopes = defaultdict(set)
    for grant in load_grants(db, actor.person_id, user_id=actor.user_id):
        scopes[grant.permission].add(grant.scope)

    def allowed(module):
        return "global" in scopes[module + ".view"]

    results = []

    def titled(kind, table, column, *constraints):
        rows = db.execute(select(table.id, column).where(column.ilike(like, escape="\\"), *constraints)
                          .order_by(title_rank(column, term, prefix), func.lower(column), table.id)
                          .limit(MAX_PER_KIND))
        results.extend(SearchHit(kind=kind, id=row_id, title=title) for row_id, title in rows)

    first = func.coalesce(Person.first_name, "")
    last = func.coalesce(Person.last_name, "")
    full_name = func.trim(first + " " + last)
    preferred_name = func.trim(func.coalesce(func.nullif(Person.preferred_name, ""), first) + " " + last)
    if allowed("people"):
        rows = db.execute(select(Person.id, preferred_name, full_name)
                          .where(Person.archived_at.is_(None), or_(full_name.ilike(like, escape="\\"),
                                                                  preferred_name.ilike(like, escape="\\")))
                          .order_by(title_rank(preferred_name, term, prefix), func.lower(preferred_name), Person.id)
                          .limit(MAX_PER_KIND))
        results.extend(SearchHit(kind="person", id=row_id, title=title,
                                 subtitle=legal if legal.casefold() != title.casefold() else None)
                       for row_id, title, legal in rows if title)
    if allowed("households"):
        name = func.coalesce(func.nullif(func.trim(Household.name), ""), func.trim(last + " household"))
        rows = db.execute(select(Household.id, name).join(Person, Household.leader_id == Person.id)
                          .where(name.ilike(like, escape="\\"))
                          .order_by(title_rank(name, term, prefix), func.lower(name), Household.id)
                          .limit(MAX_PER_KIND))
        results.extend(SearchHit(kind="household", id=row_id, title=title) for row_id, title in rows)
    if allowed("groups"):
        rows = db.execute(select(Group.id, Group.name, GroupCategory.name, Group.meeting_day)
                          .outerjoin(GroupCategory, Group.category_id == GroupCategory.id)
                          .where(Group.name.ilike(like, escape="\\"), Group.archived_at.is_(None))
                          .order_by(title_rank(Group.name, term, prefix), func.lower(Group.name), Group.id)
                          .limit(MAX_PER_KIND))
        results.extend(SearchHit(kind="group", id=row_id, title=title, subtitle=context_line(category, day))
                       for row_id, title, category, day in rows)
    if allowed("departments"):
        titled("ministry", Department, Department.name, Department.active.is_(True))
    if allowed("service_templates"):
        titled("template", NamedServiceTemplate, NamedServiceTemplate.name)

    if allowed("songs"):
        songs = SongDAO(db).get_all_songs(Params(page=1, size=MAX_PER_KIND), search=term,
                                         sort_by="relevance", search_scope="combined")
        results.extend(SearchHit(kind="song", id=song.id, title=song.name or "Untitled song",
                                 badge=song.code,
                                 subtitle=context_line(song.secondary_name, f"Key {song.song_key}" if song.song_key else None,
                                                       *(song.themes or [])[:2]))
                       for song in songs.items)

    if allowed("sermons") or ("own" in scopes["sermons.view"] and actor.person_id is not None):
        query = (select(Sermon.id, Sermon.title, Sermon.passage, SermonSeries.name,
                        func.coalesce(func.nullif(preferred_name, ""), Sermon.preacher_name))
                 .outerjoin(Person, Sermon.preacher_id == Person.id)
                 .outerjoin(SermonSeries, Sermon.series_id == SermonSeries.id)
                 .where(or_(*(field.ilike(like, escape="\\") for field in
                              (Sermon.title, Sermon.passage, Sermon.preacher_name, full_name,
                               preferred_name, SermonSeries.name)))))
        if not allowed("sermons"):
            query = query.where(Sermon.preacher_id == actor.person_id)
        rows = db.execute(query.order_by(title_rank(Sermon.title, term, prefix), Sermon.id.desc()).limit(MAX_PER_KIND))
        results.extend(SearchHit(kind="sermon", id=row_id, title=title or "Untitled sermon",
                                 subtitle=context_line(passage, preacher, f"Series: {series}" if series else None))
                       for row_id, title, passage, series, preacher in rows)

    if allowed("events") or scopes["services.view"]:
        today = dt.date.today()
        rows = events.list_occurrences(today - dt.timedelta(days=90), today + dt.timedelta(days=180),
                                       include_cancelled=False, order_of_service_only=not allowed("events"))
        needle = term.casefold()
        occurrence_ids = {row.id for row in rows
                          if row.id is not None and row.event_type.has_order_of_service}
        theme_matches = {}
        if scopes["services.view"] and occurrence_ids:
            theme_matches = {row_id: theme for row_id, theme in db.execute(
                select(EventOccurrence.id, EventOccurrence.service_theme).where(
                    EventOccurrence.id.in_(occurrence_ids),
                    EventOccurrence.service_theme.ilike(like, escape="\\"),
                )
            )}

        def matches_event_details(row):
            return any(needle in (value or "").casefold()
                       for value in (row.title, row.event_type.name, row.date.isoformat()))

        matches = [row for row in rows if row.id in theme_matches or matches_event_details(row)]
        # A calendar-only reader may match public event fields but not service-plan themes.
        services = {row.key for row in visible_occurrences(db, actor, matches, services_only=True)} if scopes["services.view"] else set()
        visible = [row for row in visible_occurrences(db, actor, matches)
                   if row.key in services or matches_event_details(row)]

        def match_rank(row):
            theme = theme_matches.get(row.id) if row.key in services else None
            return (row.title.casefold() != needle and (theme or "").casefold() != needle,
                    theme is None, row.date < today, abs((row.date - today).days))

        visible.sort(key=match_rank)
        seen: dict[str, set[int]] = {"event": set(), "service": set()}
        counts = defaultdict(int)
        for row in visible:
            kind = "service" if row.key in services else "event"
            theme = theme_matches.get(row.id) if kind == "service" else None
            # Theme matches identify a specific dated plan, not just a recurring series.
            if counts[kind] >= MAX_PER_KIND or (not theme and row.series_id in seen[kind]):
                continue
            seen[kind].add(row.series_id)
            counts[kind] += 1
            time = "All day" if row.all_day else row.start_time.strftime("%H:%M") if row.start_time else None
            badge = ({"draft": "Draft", "final": "Final", "not_started": "Not started"}.get(row.plan_state)
                     if kind == "service" else None)
            results.append(SearchHit(kind=kind, id=row.series_id, original_date=row.original_date,
                                     title=row.title, badge=badge,
                                     subtitle=context_line(f"Theme: {theme}" if theme else None,
                                                           row.date.strftime("%a, %d %b %Y"), time,
                                                           row.location.venue, row.event_type.name if kind == "event" else None)))
    return results
