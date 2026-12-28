"""Roster publication, current audience and personal replies."""
from datetime import datetime, time, timedelta
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, tuple_

from src.app.departments.models.database.models import Department
from src.app.departments.organisation import group_ids, group_members, member_ids
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.i18n import MessageError
from src.app.notifications.models import Notice, now
from src.app.people.models.database.models import Person
from src.app.people_flows.service import live, label
from src.app.rosters.models import DutyAssignment, DutyReply
from src.app.rosters.service import enabled_duties, ministry_groups, personal_response, linked_people
from src.app.users.models.database.models import User

Choice = Literal["accepted", "tentative", "declined"]
ZONE = ZoneInfo("Africa/Johannesburg")


def local_now():
    return datetime.now(ZONE).replace(tzinfo=None)


def upcoming(day, start, at):
    return day > at.date() or (day == at.date() and (not start or start > at.time()))


def assignees(slot):
    if slot.purpose == "lineup":
        return select(Person).where(False)
    people = select(Person).where(*live)
    if slot.person_id:
        if slot.purpose in ("position", "service_leader"):
            if slot.response == "withdrawn":
                return people.where(False)
            people = people.where(Person.id.in_(member_ids(slot.department_id)))
        return people.where(Person.id == slot.person_id)
    return people.where(
        Person.id.in_(group_members(slot.group_id).where(
            GroupMembership.group_id.in_(ministry_groups(slot.department_id))
        ))
    ).order_by(Person.first_name, Person.last_name, Person.id)


def clear_invitations(db, slot):
    slot.replies.clear()
    db.execute(delete(Notice).where(Notice.target_type == "roster_duty", Notice.target_id == slot.id))
    slot.response = slot.response_source = slot.responded_at = None
    from src.app.telegram.rosters import invalidate_assignment
    invalidate_assignment(db, slot.id)


def publish_duty(db, slot, *, rescheduled=False):
    """Queue in the roster transaction. No Slack or email I/O here."""
    from .records import log
    people = list(db.scalars(assignees(slot)))
    for old in slot.replies:
        if old.response:
            log(db, slot, 'Previous reply · ' + old.response, old.person_id)
    log(db, slot, 'Rescheduled' if rescheduled else 'Invited')
    clear_invitations(db, slot)
    slot.state = "published"
    stamp = now()
    slot.replies = [DutyReply(person_id=p.id, next_attempt=stamp) for p in people]
    accounts = db.scalars(select(User.id).where(User.enabled.is_(True), User.person_id.in_([p.id for p in people])))
    for user_id in accounts:
        db.add(Notice(user_id=user_id, section="ministries", kind="roster_assigned",
                      target_type="roster_duty", target_id=slot.id))


def group_status(db, slot, away):
    current_members = set(db.scalars(assignees(slot).with_only_columns(Person.id)))
    accepted = {r.person_id for r in slot.replies if r.response == "accepted"}
    needs_cover = bool(current_members.intersection(away))
    return bool(current_members) and current_members <= accepted and not needs_cover, needs_cover


def delivery_status(slot, pid):
    return next((r.delivery for r in slot.replies if r.person_id == pid), "unsent")


def team_replies(db, slot, away=(), linked=None):
    people = list(db.scalars(assignees(slot)))
    if linked is None:
        linked = linked_people(db, (p.id for p in people))
    return [dict(name=label(p), person_id=p.id, delivery=delivery_status(slot, p.id),
                 unavailable=p.id in away, response=personal_response(slot, p.id),
                 response_expected=p.id in linked) for p in people]


def summary(db, slot, day, start, title=None):
    team = slot.group_id
    if slot.purpose == "position":
        from src.app.rosters.lineups import serving_team
        team = serving_team(db, slot)
    return dict(label=slot.label, ministry=db.get(Department, slot.department_id).name,
                team=db.get(Group, team).name if team else None,
                date=day, time=start, service=title, **({"note": slot.note} if slot.note else {}))


def my_assignments(service, actor, offset, *, count_only=False):
    db = service.dao.db
    at = local_now()
    start = at.date() + timedelta(days=offset)
    end = start + timedelta(days=29)
    pid = actor.person_id
    result = dict(count=0) if count_only else dict(start=start, end=end, linked=False, assignments=[])
    if not pid or not db.scalar(select(Person.id).where(Person.id == pid, *live)):
        return result
    if not count_only:
        result["linked"] = True
        from src.app.rosters.models import RosterAbsence
        from .lineups import absent_people
        periods = list(db.scalars(
            select(RosterAbsence).where(RosterAbsence.person_id == pid, RosterAbsence.finish > at).order_by(RosterAbsence.start)))
        result["absences"] = [dict(id=r.id, start=r.start, finish=r.finish) for r in periods]
    services = {(s.series_id, s.original_date): s for s in service.list_occurrences(
        start, end, include_cancelled=False, order_of_service_only=False)}
    teams = group_ids(pid)
    slots = db.scalars(select(DutyAssignment).join(Department).where(
        *enabled_duties(), DutyAssignment.state == "published",
        or_(DutyAssignment.person_id == pid, DutyAssignment.group_id.in_(teams)),
        or_(DutyAssignment.duty_date.between(start, end),
            tuple_(DutyAssignment.service_series_id, DutyAssignment.service_original_date).in_(list(services))),
    ))
    for slot in slots:
        if (slot.group_id or slot.purpose) and not db.scalar(assignees(slot).where(Person.id == pid)):
            continue
        occurrence = services.get((slot.service_series_id, slot.service_original_date))
        day, clock = (occurrence.date, occurrence.start_time) if occurrence else (slot.duty_date, slot.start_time)
        if upcoming(day, clock, at):
            response = personal_response(slot, pid)
            if count_only:
                result["count"] += int(not response)
                continue
            result["assignments"].append(dict(
                id=slot.id, revision=slot.revision, response=response,
                unavailable=bool(absent_people(db, slot, [pid], periods, occurrence)),
                **summary(db, slot, day, clock, occurrence.title if occurrence else None)))
            if slot.purpose == "service_leader" and occurrence and occurrence.id:
                result["assignments"][-1]["plan_key"] = occurrence.id
    if count_only:
        return result
    leaders = {s.id: s for s in services.values() if s.id}
    if any("plan_key" in row for row in result["assignments"]):
        from src.app.events.permissions import visible_occurrences
        allowed = {s.id for s in visible_occurrences(db, actor, list(leaders.values()), services_only=True)}
        for row in result["assignments"]:
            key = row.pop("plan_key", None)
            if key in allowed:
                row.update(series_id=leaders[key].series_id, original_date=leaders[key].original_date)
    result["assignments"].sort(key=lambda row: (row["date"], row["time"] or time.min, row["id"]))
    return result


def current(service, slot_id, pid, *, lock=False):
    """Resolve again on every send, preview and write, following moved services."""
    from src.app.events.services.eventService import NoOccurrenceException, NoSeriesException

    db = service.dao.db
    query = select(DutyAssignment).join(Department).where(
        *enabled_duties(), DutyAssignment.id == slot_id, DutyAssignment.state == "published")
    if lock:
        query = query.with_for_update(of=DutyAssignment).execution_options(populate_existing=True)
    slot = db.scalar(query)
    if not slot or not pid or not (person := db.scalar(assignees(slot).where(Person.id == pid))):
        return None
    day, clock, title = slot.duty_date, slot.start_time, None
    if slot.service_series_id:
        try:
            occurrence = service.get_occurrence(slot.service_series_id, slot.service_original_date)
        except (NoSeriesException, NoOccurrenceException):
            return None
        if (occurrence.status == "cancelled"
                or service.dao.get_series(slot.service_series_id).archived_at):
            return None
        day, clock, title = occurrence.date, occurrence.start_time, occurrence.title
    if not upcoming(day, clock, local_now()):
        return None
    return slot, person, summary(db, slot, day, clock, title)


def record(db, slot, pid, choice, *, source=None, commit=True):
    if choice != "declined":
        from .lineups import absent_people
        if absent_people(db, slot, [pid]):
            raise HTTPException(409, "You marked this time as unavailable. Update your availability before accepting.")
    reply = next((r for r in slot.replies if r.person_id == pid), None)
    if not reply:  # Legacy publication or a newly joined team member.
        reply = DutyReply(person_id=pid)
        slot.replies.append(reply)
    from .records import log
    log(db, slot, choice.capitalize() if not source else f"{choice.capitalize()} · {source}", pid)
    if choice == "declined" and reply.response != "declined" and slot.purpose != "service_leader":
        from .leading import notify
        notify(db, slot, kind="roster_decline")
    reply.response, reply.responded_at = choice, now()
    reply.delivery, reply.token_hash, reply.destination_hash = "answered", None, None
    if slot.purpose == "service_leader":
        from src.app.rosters.leading import reconcile
        reconcile(db, slot)
    if commit:
        db.commit()
    else:
        db.flush()
    return {"response": choice}


def signed_in_reply(service, actor, slot_id, data):
    context = current(service, slot_id, actor.person_id, lock=True)
    if not context:
        raise MessageError(404, "roster.assignment_unavailable", "Assignment unavailable")
    slot, person, details = context
    if slot.revision != data.revision or details["date"] != data.date or details["time"] != data.time:
        raise MessageError(409, "roster.assignment_changed", "The assignment changed. Refresh your assignments.")
    return record(service.dao.db, slot, person.id, data.response)


def token_digest(token):
    return sha256(token.encode()).hexdigest()


def invitation(service, data, *, save=False):
    from src.app.rosters.delivery import destination_matches

    db = service.dao.db
    digest = token_digest(data.token)
    ids = db.execute(select(DutyReply.assignment_id, DutyReply.person_id).where(
        DutyReply.token_hash == digest, DutyReply.response.is_(None))).first()
    context = current(service, *ids, lock=save) if ids else None
    invalid = MessageError(410, "roster.invitation_unavailable", "This invitation has been used or is no longer available.")
    if not context:
        raise invalid
    slot, person, details = context
    # The slot lock serialises both channels, in-app changes and republishing.
    reply = next((r for r in slot.replies if r.person_id == person.id), None)
    if (not reply or reply.response or reply.token_hash != digest
            or not destination_matches(db, person, reply)):
        raise invalid
    if not save:
        return {**details, "display_locale": reply.delivery_locale} if reply.delivery_locale else details
    if details["date"] != data.date or details["time"] != data.time:
        raise MessageError(409, "roster.invitation_changed", "The schedule changed. Review it before confirming.")
    return record(db, slot, person.id, data.response)
