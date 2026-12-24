"""Navigation and address maps for signed-in Flocki members."""
from functools import lru_cache
from typing import Literal

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, load_only, selectinload

from src.app.access.ministry import coordinator_groups, roster_ids
from src.app.access.leadership import managed_groups
from src.app.access.group_scope import administered_groups, study_groups
from src.app.access.service import is_superadmin, scopes_for
from src.app.config import settings
from src.app.database import get_db
from src.app.departments.ministry_types import BIBLE_STUDY, WORSHIP
from src.app.departments.models.database.models import Department, DepartmentGroup
from src.app.groups.map_places import (
    VenueLayer, area_cell, empty_venues, first_home, people_pins, person_name, placed as is_placed,
)
from src.app.groups.models.database.models import Group
from src.app.people.daos.peopleQuery import apply_people_filters
from src.app.people.models.database.models import Household, PeopleAddress, Person
from src.app.people.routers.catalogue import build_people_filters
from src.app.users.routers.login import get_current_user


def private_response(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(tags=["Member maps"], dependencies=[Depends(private_response)])


def global_access(db, actor, permission):
    return "global" in scopes_for(db, actor.person_id, permission, user_id=actor.user_id)


_WORSHIP_PAGE_PERMISSIONS = ("songs.view", "song_sheets.view", "song_usage.export", "groups.view")


@router.get("/navigation/pinned-ministries")
def pinned_ministries(db: Session = Depends(get_db), actor=Depends(get_current_user), include_all: bool = False):
    overview = global_access(db, actor, "departments.view")
    global_groups = global_access(db, actor, "groups.view")
    all_maps = global_access(db, actor, "addresses.view")
    led = study_groups(db, actor.person_id)
    scoped = led | administered_groups(db, actor.person_id) | coordinator_groups(db, actor.person_id) | managed_groups(db, actor.person_id)
    led_ministries = set(db.scalars(select(Group.department_id).where(Group.id.in_(led)))) if led else set()
    query = select(Department).where(Department.active.is_(True))
    if not include_all:
        query = query.where(or_(Department.show_in_main_menu.is_(True),
            and_(Department.ministry_key.in_((WORSHIP, "service-leading")), Department.show_in_main_menu.is_(None))))
    ministries = db.scalars(query.order_by(Department.name, Department.id)).all()
    led_rosters = roster_ids(db, actor.person_id)
    coordinated = coordinated_ministries(db, actor.person_id)
    global_rosters = overview or global_access(db, actor, "departments.edit")
    events_access = overview or global_access(db, actor, "events.view") or global_access(db, actor, "services.view")
    worship_access = any(scopes_for(db, actor.person_id, permission, user_id=actor.user_id) for permission in _WORSHIP_PAGE_PERMISSIONS)
    groups_by_ministry = {}
    if not overview and ministries:
        # A group may belong to its original ministry or a linked ministry.
        # Collect permitted groups in two batched queries, never one per ministry.
        ids = [ministry.id for ministry in ministries]
        base = (Group.automatic.is_(False), Group.status == "active", Group.archived_at.is_(None))
        owned = select(Group.department_id.label("ministry_id"), Group.id, Group.name).where(Group.department_id.in_(ids), *base)
        linked = select(DepartmentGroup.department_id.label("ministry_id"), Group.id, Group.name).join(
            Group, Group.id == DepartmentGroup.group_id
        ).where(DepartmentGroup.department_id.in_(ids), *base)
        if not global_groups:
            owned = owned.where(Group.id.in_(scoped))
            linked = linked.where(Group.id.in_(scoped))
        for row in db.execute(owned.union(linked).order_by("name", "id")):
            groups_by_ministry.setdefault(row.ministry_id, []).append({"id": row.id, "name": row.name})
    rows = []
    for ministry in ministries:
        groups = groups_by_ministry.get(ministry.id, [])
        roster = bool(ministry.roster_enabled and (global_rosters or ministry.id in led_rosters))
        events = bool(ministry.events_enabled is not False and (
            events_access or ministry.id in coordinated))
        from src.app.ministry_tasks.service import can_view
        tasks = bool(ministry.tasks_enabled is True and (overview or can_view(db, actor, ministry.id)))
        ministry_map = bool(ministry.address_map_enabled and (all_maps or overview or ministry.id in coordinated))
        study_maps = bool(ministry.address_map_enabled and ministry.id in led_ministries)
        worship = ministry.ministry_key == WORSHIP
        worship_pages = worship and worship_access
        if overview or groups or ministry_map or study_maps or roster or events or tasks or worship_pages:
            rows.append(dict(id=ministry.id, name=ministry.name, icon=ministry.icon, ministry_type=ministry.ministry_key,
                overview=overview, groups=groups,
                worship=worship, roster=roster, events=events, tasks=tasks,
                has_study_maps=study_maps, ministry_map=ministry_map))
    return rows


class MapPreference(BaseModel):
    excluded: bool


def preference_subject(db, actor, person_id):
    if not is_superadmin(db, actor.person_id):
        raise HTTPException(403, "Superadmin access required")
    person = db.get(Person, person_id)
    if person is None:
        raise HTTPException(404, "Person not found")
    return person


@router.get("/people/{person_id}/map-preference", response_model=MapPreference)
def get_preference(person_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    return MapPreference(excluded=bool(preference_subject(db, actor, person_id).exclude_from_member_maps))


@router.put("/people/{person_id}/map-preference", response_model=MapPreference)
def set_preference(person_id: int, preference: MapPreference, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    person = preference_subject(db, actor, person_id)
    person.exclude_from_member_maps = preference.excluded
    db.commit()
    return preference


def coordinated_ministries(db, person_id):
    from src.app.departments.organisation import appointments
    return set(db.scalars(appointments(person_id))) if person_id else set()


def mappable(ministry):
    return bool(ministry and ministry.active and ministry.address_map_enabled)


def ministry_precision(db, actor, ministry):
    """Exact pins need address permission. Anyone else who can open the ministry gets areas."""
    if global_access(db, actor, "addresses.view"):
        return "exact"
    if global_access(db, actor, "departments.view") or ministry.id in coordinated_ministries(db, actor.person_id):
        return "area"
    return None


def group_precision(db, actor, group):
    if global_access(db, actor, "addresses.view"):
        return "exact"
    if group.id in study_groups(db, actor.person_id):
        return "area"
    from src.app.departments.organisation import owners
    if any(mappable(ministry) and ministry_precision(db, actor, ministry) for ministry in owners(db, group.id)):
        return "area"
    return None


def ministry_groups(department_id):
    return select(Group.id, Group.name).where(Group.automatic.is_(False), Group.status == "active", Group.archived_at.is_(None), or_(
        Group.department_id == department_id,
        Group.id.in_(select(DepartmentGroup.group_id).where(DepartmentGroup.department_id == department_id))))


@router.get("/member-maps")
def map_choices(department_id: int | None = None, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    all_maps = global_access(db, actor, "addresses.view")
    enabled = select(Department).where(Department.active.is_(True), Department.address_map_enabled.is_(True))
    if department_id is not None:
        department = db.get(Department, department_id)
        if not mappable(department):
            raise HTTPException(404, "Address map is unavailable for this ministry")
        enabled = enabled.where(Department.id == department_id)
    if all_maps or global_access(db, actor, "departments.view"):
        openable = list(db.scalars(enabled.order_by(Department.name, Department.id)))
    else:
        coordinated = coordinated_ministries(db, actor.person_id)
        openable = [row for row in db.scalars(enabled.order_by(Department.name, Department.id)) if row.id in coordinated]
    led = study_groups(db, actor.person_id)
    groups = select(Group.id, Group.name).where(Group.status == "active")
    if department_id is not None:
        groups = ministry_groups(department_id)
    if not all_maps:
        if not openable and not led:
            raise HTTPException(403, "Address permission required")
        allowed = set(led)
        for ministry in openable:
            allowed |= set(db.scalars(ministry_groups(ministry.id).with_only_columns(Group.id)))
        groups = groups.where(Group.id.in_(allowed))
    return {"ministries": [{"id": row.id, "name": row.name} for row in openable],
            "groups": [dict(row._mapping) for row in db.execute(groups.order_by(Group.name, Group.id))]}


def valid_place(value):
    return bool(value and len(value) <= 100 and all(c.isalpha() or c in " .’-'" for c in value))


@lru_cache(maxsize=1024)
def city_cell(city, country):
    response = requests.get("https://api.geoapify.com/v1/geocode/search",
        params={"city": city, "country": country, "type": "city", "format": "json",
                "limit": 1, "apiKey": settings.flocki_geoapify_api_key}, timeout=3)
    response.raise_for_status()
    for hit in response.json().get("results", []):
        if hit.get("result_type") == "city":
            return area_cell(hit.get("lat"), hit.get("lon"))
    return None


@router.get("/member-maps/people")
def people_map(filters=Depends(build_people_filters), placed: bool | None = Query(None, description="true: only people on the map; false: only people missing a location"),
               show_venues: bool = Query(False, description="Add the church and the venue catalogue as a separate layer"),
               db: Session = Depends(get_db), actor=Depends(get_current_user)):
    if not global_access(db, actor, "addresses.view"):
        raise HTTPException(403, "Directory address permission required")
    query = apply_people_filters(select(Person), filters)
    layer = None
    if show_venues:
        layer = VenueLayer(db, exact=True)
        layer.add_catalogue()
    return render_map(db, "People", query, "exact", venues=layer, placed_only=placed)


def can_plan_studies(db, actor):
    return all(global_access(db, actor, key) for key in ("addresses.view", "people.view", "groups.view"))


@router.get("/member-maps/ministries/{item_id}/study-planning")
def study_planning(item_id: int, period: int = Query(56, ge=1, le=180),
                   db: Session = Depends(get_db), actor=Depends(get_current_user)):
    from src.app.groups.study_planning import planning_data

    if not can_plan_studies(db, actor):
        raise HTTPException(403, "Directory, group and address access required")
    ministry = db.get(Department, item_id)
    if not mappable(ministry) or ministry.ministry_key != BIBLE_STUDY:
        raise HTTPException(404, "Study planning is unavailable")
    return planning_data(db, item_id, ministry_groups(item_id), period, is_superadmin(db, actor.person_id))


@router.get("/member-maps/{kind}/{item_id}")
def member_map(kind: Literal["groups", "ministries"], item_id: int,
               group_id: int | None = Query(None, gt=0, description="Ministry maps only: show one group in the ministry"),
               show_venues: bool = Query(True, description="Add venues of linked event series"),
               days: int = Query(90, ge=1, le=400, description="Use the next date of each series within this many days"),
               db: Session = Depends(get_db), actor=Depends(get_current_user)):
    from src.app.departments.organisation import group_members, member_ids
    from src.app.events.ministry_links import series_ids_for

    item = db.get(Group if kind == "groups" else Department, item_id)
    if kind == "groups":
        if group_id is not None:
            raise HTTPException(422, "Filter a ministry map by group")
        precision = group_precision(db, actor, item) if item else None
    else:
        precision = ministry_precision(db, actor, item) if item else None
    if item is None and global_access(db, actor, "addresses.view"):
        precision = "exact"
    if precision is None:
        raise HTTPException(403, "Address permission required for this map")
    if item is None:
        raise HTTPException(404, "Map not found")
    if kind == "groups" and item.status != "active" or kind == "ministries" and not mappable(item):
        raise HTTPException(404, "Map not found")
    name, group = item.name, None
    if kind == "groups":
        ids, series = group_members(item_id), dict(group_id=item_id)
    elif group_id is not None:
        group = db.execute(ministry_groups(item_id).where(Group.id == group_id)).first()
        if group is None:
            raise HTTPException(404, "That group is not in this ministry")
        group = dict(group._mapping)
        ids, series = group_members(group_id), dict(group_id=group_id)
    else:
        ids, series = member_ids(item_id), dict(department_id=item_id)
    layer = None
    if show_venues:
        layer = VenueLayer(db, exact=precision == "exact")
        layer.add_series(series_ids_for(db, **series), days=days)
    result = render_map(db, name, select(Person).where(Person.id.in_(ids)), precision, venues=layer)
    if kind == "ministries":
        result["group"] = group
        if item.ministry_key == BIBLE_STUDY and precision == "exact" and can_plan_studies(db, actor):
            result["study_planning"] = True
    return result


def render_map(db, name, query, precision, *, venues=None, placed_only=None):
    """`areas` keeps the approximate shape older clients use. Exact viewers also get `people` pins."""
    options = (
        load_only(Person.id, Person.first_name, Person.last_name),
        selectinload(Person.addresses).joinedload(PeopleAddress.address),
        selectinload(Person.households).load_only(Household.id).joinedload(Household.address),
    )
    people = db.scalars(query.where(Person.archived_at.is_(None), Person.exclude_from_member_maps.is_not(True))
                        .options(*options).order_by(Person.last_name, Person.first_name, Person.id)).all()
    if placed_only is not None:
        people = [person for person in people if is_placed(person) is placed_only]
    areas, missing = areas_for(people)
    result = {"name": name, "precision": precision, **areas}
    if precision == "exact":
        result["people"], result["unplaced_people"] = people_pins(people)
    else:
        result["people"] = []
        result["unplaced_people"] = [{"id": person.id, "name": person_name(person), "reason": None} for person in missing]
    result.update(venues.result() if venues is not None else empty_venues())
    return result


def areas_for(people):
    areas = {}
    missing = []
    from src.app.tenancy.context import current_tenant
    tenant = current_tenant()
    lookup_available = bool(settings.flocki_geoapify_api_key) and not (tenant is not None and tenant.is_demo)
    for person in people:
        home = first_home(person)
        cell = area_cell(home.latitude, home.longitude) if home else None
        precision = "area"
        if cell is None and home and lookup_available and valid_place(home.city) and valid_place(home.country):
            locality = home.city.strip().casefold(), home.country.strip().casefold()
            try:
                cell = city_cell(*locality)
            except (requests.RequestException, ValueError, TypeError):
                # A provider outage should not delay the rest of this map.
                lookup_available = False
            precision = "city"
        if cell is None:
            missing.append(person)
            continue
        areas.setdefault((*cell, precision), []).append(person_name(person))
    return {"unplaced": len(missing), "areas": [
        {"south": lat / 100, "west": lng / 100, "precision": precision, "members": names}
        for (lat, lng, precision), names in sorted(areas.items())]}, missing
