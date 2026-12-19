"""Navigation and approximate addresses for signed-in Flocki members."""
import math
from functools import lru_cache
from typing import Literal

import requests
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, load_only, selectinload

from src.app.access.ministry import coordinator_groups, roster_ids
from src.app.access.group_scope import administered_groups, study_groups
from src.app.access.service import is_superadmin, scopes_for
from src.app.config import settings
from src.app.database import get_db
from src.app.departments.ministry_types import WORSHIP
from src.app.departments.models.database.models import Department, DepartmentGroup, DepartmentPerson
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Address, Household, PeopleAddress, Person
from src.app.users.routers.login import get_current_user


def private_response(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(tags=["Member maps"], dependencies=[Depends(private_response)])


def global_access(db, actor, permission):
    return "global" in scopes_for(db, actor.person_id, permission, user_id=actor.user_id)


_WORSHIP_PAGE_PERMISSIONS = ("songs.view", "song_sheets.view", "song_usage.export", "groups.view")


@router.get("/navigation/pinned-ministries")
def pinned_ministries(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    overview = global_access(db, actor, "departments.view")
    global_groups = global_access(db, actor, "groups.view")
    all_maps = global_access(db, actor, "addresses.view")
    led = study_groups(db, actor.person_id)
    scoped = led | administered_groups(db, actor.person_id) | coordinator_groups(db, actor.person_id)
    led_ministries = set(db.scalars(select(Group.department_id).where(Group.id.in_(led)))) if led else set()
    ministries = db.scalars(select(Department).where(
        Department.active.is_(True),
        or_(Department.show_in_main_menu.is_(True),
            and_(Department.ministry_key.in_((WORSHIP, "service-leading")), Department.show_in_main_menu.is_(None))),
    ).order_by(Department.name, Department.id)).all()
    led_rosters = roster_ids(db, actor.person_id)
    global_rosters = overview or global_access(db, actor, "departments.edit")
    rows = []
    for ministry in ministries:
        groups = []
        if not overview:
            linked = select(DepartmentGroup.group_id).where(DepartmentGroup.department_id == ministry.id)
            query = select(Group.id, Group.name).where(or_(Group.department_id == ministry.id, Group.id.in_(linked)),
                                                        Group.status == "active", Group.archived_at.is_(None))
            if not global_groups:
                query = query.where(Group.id.in_(scoped))
            groups = [dict(row._mapping) for row in db.execute(query.order_by(Group.name, Group.id))]
        roster = bool(ministry.roster_enabled and (global_rosters or ministry.id in led_rosters))
        ministry_map = bool(ministry.address_map_enabled and all_maps)
        study_maps = bool(ministry.address_map_enabled and ministry.id in led_ministries)
        worship = ministry.ministry_key == WORSHIP
        worship_pages = worship and any(
            scopes_for(db, actor.person_id, permission, user_id=actor.user_id) for permission in _WORSHIP_PAGE_PERMISSIONS
        )
        if overview or groups or ministry_map or study_maps or roster or worship_pages:
            rows.append(dict(id=ministry.id, name=ministry.name, icon=ministry.icon, overview=overview, groups=groups,
                worship=worship, roster=roster,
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


@router.get("/member-maps")
def map_choices(department_id: int | None = None, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    all_maps = global_access(db, actor, "addresses.view")
    ministries = []
    groups = select(Group.id, Group.name).where(Group.status == "active")
    if department_id is not None:
        department = db.get(Department, department_id)
        if not department or not department.active or not department.address_map_enabled:
            raise HTTPException(404, "Address map is unavailable for this ministry")
        groups = groups.where(or_(Group.department_id == department_id, Group.id.in_(
            select(DepartmentGroup.group_id).where(DepartmentGroup.department_id == department_id))))
    if all_maps:
        query = select(Department.id, Department.name).where(Department.active.is_(True), Department.address_map_enabled.is_(True))
        if department_id is not None:
            query = query.where(Department.id == department_id)
        ministries = [dict(row._mapping) for row in db.execute(query.order_by(Department.name, Department.id))]
    else:
        allowed = study_groups(db, actor.person_id)
        if not allowed:
            raise HTTPException(403, "Address permission required")
        groups = groups.where(Group.id.in_(allowed))
    return {"ministries": ministries, "groups": [dict(row._mapping) for row in db.execute(groups.order_by(Group.name, Group.id))]}


def area_cell(latitude, longitude):
    if latitude is None or longitude is None:
        return None
    lat, lng = float(latitude), float(longitude)
    if not (-85 <= lat <= 85 and -180 <= lng < 180):
        return None
    # Fixed cells, shared across groups. Report only the cell, never a home's point.
    return math.floor(lat * 100), math.floor(lng * 100)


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


def first_home(person):
    for link in sorted(person.addresses, key=lambda row: (not row.is_primary, row.id)):
        if link.address and link.address.type == "home":
            return link.address
    for household in sorted(person.households, key=lambda row: row.id):
        if household.address:
            return household.address
    return None


@router.get("/member-maps/people")
def people_map(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    if not global_access(db, actor, "addresses.view"):
        raise HTTPException(403, "Directory address permission required")
    return render_map(db, "People", select(Person))


@router.get("/member-maps/{kind}/{item_id}")
def member_map(kind: Literal["groups", "ministries"], item_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    if not global_access(db, actor, "addresses.view"):
        if kind != "groups" or item_id not in study_groups(db, actor.person_id):
            raise HTTPException(403, "Address permission required for this map")
    item = db.get(Group if kind == "groups" else Department, item_id)
    if not item or (item.status != "active" if kind == "groups" else not item.active or not item.address_map_enabled):
        raise HTTPException(404, "Map not found")
    membership = select(GroupMembership.person_id).join(Group).where(Group.status == "active", GroupMembership.status == "active")
    if kind == "groups":
        query = select(Person).where(Person.id.in_(membership.where(Group.id == item_id)))
    else:
        linked_groups = select(DepartmentGroup.group_id).where(DepartmentGroup.department_id == item_id)
        direct_people = select(DepartmentPerson.person_id).where(DepartmentPerson.department_id == item_id)
        query = select(Person).where(or_(Person.id.in_(direct_people), Person.id.in_(
            membership.where(or_(Group.department_id == item_id, Group.id.in_(linked_groups))))))
    return render_map(db, item.name, query)


def render_map(db, name, query):
    people = db.scalars(query.where(Person.archived_at.is_(None),
        Person.exclude_from_member_maps.is_not(True)).options(
        load_only(Person.id, Person.first_name, Person.last_name),
        selectinload(Person.addresses).joinedload(PeopleAddress.address).load_only(
            Address.type, Address.latitude, Address.longitude, Address.city, Address.country),
        selectinload(Person.households).load_only(Household.id).joinedload(Household.address).load_only(
            Address.latitude, Address.longitude, Address.city, Address.country)
    ).order_by(Person.last_name, Person.first_name, Person.id)).all()
    areas = {}
    unplaced = 0
    lookup_available = bool(settings.flocki_geoapify_api_key)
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
            unplaced += 1
            continue
        areas.setdefault((*cell, precision), []).append(" ".join(filter(None, (person.first_name, person.last_name))))
    return {"name": name, "unplaced": unplaced, "areas": [
        {"south": lat / 100, "west": lng / 100, "precision": precision, "members": names}
        for (lat, lng, precision), names in sorted(areas.items())]}
