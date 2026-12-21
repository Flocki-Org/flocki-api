"""Read-only Bible study planning. Never return registers, street text or anonymous visitors."""
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import load_only, selectinload

from src.app.departments.organisation import memberships
from src.app.events.attendance import started, tz
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.ministry_links import ministry_type_ids
from src.app.events.models.database.models import AttendanceVisitor, EventOccurrence
from src.app.events.services.eventService import EventService
from src.app.groups.map_places import VenueLayer, first_home, person_name, point
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.daos.peopleQuery import exclude_closed_records
from src.app.people.models.database.models import Household, PeopleAddress, Person
from src.app.venues.models import Venue


def attendance_summary(db, meetings, people_groups):
    """Only a complete set of individual marks supports 'no recorded attendance'."""
    saved = {row.id: row for row in db.scalars(select(EventOccurrence).where(
        EventOccurrence.id.in_([v.id for v in meetings if v.id])))}
    visitor_ids = {entry["visitor_id"] for row in saved.values()
                   for entry in ((row.attendance_data or {}).get("published") or {}).get("extra", [])
                   if entry.get("visitor_id")}
    visitors = dict(db.execute(select(AttendanceVisitor.id, AttendanceVisitor.person_id)
                               .where(AttendanceVisitor.id.in_(visitor_ids))).all())
    present, checked, expected = defaultdict(set), defaultdict(int), defaultdict(int)
    for meeting in meetings:
        row = saved.get(meeting.id)
        gid = row.attendance_group if row and row.attendance_version else meeting.group_id
        if gid != meeting.group_id:
            expected[meeting.group_id] += 1
            continue
        expected[gid] += 1
        data = (row and row.attendance_data) or {}
        register = data.get("published")
        if not register:
            continue
        for member, mark in zip(data.get("members", []), register.get("marks", [])):
            if mark == 1:
                present[member["id"]].add(gid)
            elif mark in (2, 3):
                checked[member["id"], gid] += 1
        for guest in register.get("extra", []):
            pid = guest.get("person_id") or visitors.get(guest.get("visitor_id"))
            if pid:
                present[pid].add(gid)

    def summary(pid):
        groups = people_groups[pid]
        if present[pid]:
            return "present"
        if groups and all(expected[g] and checked[pid, g] == expected[g] for g in groups):
            return "none"
        return "unknown"

    return summary


def study_venues(db, groups, upcoming):
    layer = VenueLayer(db, exact=True)
    excluded = select(Person.id).where(or_(
        Person.exclude_from_member_maps.is_(True), Person.archived_at.is_not(None),
        Person.lifecycle_status.in_(["archived", "deceased"]),
    ))
    hidden = set(db.scalars(select(Venue.id).where(
        Venue.address_source == "person", or_(Venue.person_id.is_(None), Venue.person_id.in_(excluded)))))
    seen = set()
    for view in upcoming:
        if view.series_id in seen:
            continue
        seen.add(view.series_id)
        if view.venue_id not in hidden:
            layer.add_occurrence(view)
        for venue in view.possible_venues:
            if venue.id not in hidden:
                layer.add_venue(venue.id, venue.name, {"group_id": view.group_id, "title": view.title,
                                                       "option": True, "id": view.series_id})
    for group in groups:
        use = {"group_id": group.id, "title": group.name, "option": True, "id": None}
        for venue in group.venues:
            if venue.id not in hidden:
                layer.add_venue(venue.id, venue.name, use)
        if group.meeting_address:
            address = group.meeting_address
            layer._pin(("address", address.id), venue_id=None, name=group.meeting_location or group.name,
                       source="address", row=address, home=address.type == "home", use=use)

    result = []
    for row in layer.pins.values():
        confirmed = {s["group_id"] for s in row["series"] if not s.get("option")}
        options = {s["group_id"] for s in row["series"]} - confirmed
        for gid in sorted(confirmed | options, key=lambda value: value or 0):
            result.append(dict(name=row["name"], latitude=row["latitude"], longitude=row["longitude"],
                               group_id=gid, option=gid in options))
    return result, [row["name"] for row in layer.unplaced.values()]


def planning_data(db, ministry_id, group_query, period, can_read_attendance):
    groups = db.scalars(select(Group).where(Group.id.in_(group_query.with_only_columns(Group.id)))
                        .options(selectinload(Group.meeting_address)).order_by(Group.name, Group.id)).all()
    ids = {g.id for g in groups}
    people_groups, sizes = defaultdict(set), defaultdict(set)
    for pid, gid in db.execute(memberships().where(GroupMembership.group_id.in_(ids))):
        sizes[gid].add(pid)
        people_groups[pid].add(gid)

    people = db.scalars(exclude_closed_records(select(Person)).where(
        Person.archived_at.is_(None), Person.exclude_from_member_maps.is_not(True)).options(
        load_only(Person.id, Person.first_name, Person.last_name, Person.lifecycle_status, Person.membership_status),
        selectinload(Person.addresses).joinedload(PeopleAddress.address),
        selectinload(Person.households).load_only(Household.id).joinedload(Household.address),
    ).order_by(Person.last_name, Person.first_name, Person.id)).all()

    today = datetime.now(tz).date()
    first = today - timedelta(days=period - 1) if can_read_attendance else today
    types = ministry_type_ids(db, ministry_id)
    meetings = EventService(EventDAO(db)).list_occurrences(first, today + timedelta(days=90),
                                                           type_ids=list(types) or None, include_cancelled=False)
    # Prefer configured event types, so e.g. a social hosted by a study doesn't count as a meeting.
    studies = [v for v in meetings if v.group_id in ids or (v.group_id is None and v.event_type.id in types)]
    venues, missing = study_venues(db, groups, [v for v in studies if v.date >= today])
    if can_read_attendance:
        summary = attendance_summary(db, [v for v in studies if v.group_id in ids and started(v)], people_groups)

    rows = []
    for person in people:
        where = point(first_home(person))
        rows.append(dict(id=person.id, name=person_name(person), group_ids=sorted(people_groups[person.id]),
                         lifecycle=person.lifecycle_status, membership=person.membership_status,
                         latitude=where[0] if where else None, longitude=where[1] if where else None,
                         attendance=summary(person.id) if can_read_attendance else None))
    return dict(groups=[dict(id=g.id, name=g.name, size=len(sizes[g.id])) for g in groups],
                venues=venues, missing_venues=missing, people=rows, attendance_available=can_read_attendance)
