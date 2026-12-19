"""One published service leader per occurrence. Draft replacements are independent rows."""

from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from src.app.access.ministry import affiliations, roster_ids
from src.app.access.service import scopes_for
from src.app.departments.ministry_types import SERVICE_LEADING
from src.app.departments.models.database.models import Department
from src.app.events.models.database.models import EventOccurrence, EventSeries
from src.app.notifications.models import Notice
from src.app.people.models.database.models import Person
from src.app.rosters.models import DutyAssignment, DutyReply
from src.app.rosters.service import personal_response

PURPOSE = "service_leader"


def ministry(db, *, active=True, lock=False):
    query = select(Department).where(Department.ministry_key == SERVICE_LEADING)
    if active:
        query = query.where(Department.active.is_(True))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.scalar(query)


def member_ids(mid):
    a = affiliations()
    return select(a.c.person_id).where(a.c.department_id == mid, a.c.position == "member")


def eligible(db, mid, pid):
    return bool(pid and db.scalar(select(Person.id).where(Person.id == pid, Person.id.in_(member_ids(mid)))))


def leads(pid):
    """SQL predicate shared by plan lists, individual reads, edits and song history."""
    occ = EventOccurrence
    duty = DutyAssignment
    a = affiliations()
    member = (
        select(a.c.person_id)
        .where(a.c.ministry_key == SERVICE_LEADING, a.c.position == "member", a.c.person_id == pid)
        .exists()
    )
    active = select(Department.id).where(Department.ministry_key == SERVICE_LEADING, Department.active.is_(True))
    roster = (
        select(duty.id)
        .outerjoin(DutyReply, and_(DutyReply.assignment_id == duty.id, DutyReply.person_id == pid))
        .where(
            duty.id == occ.service_leader_slot_id,
            duty.state == "published",
            duty.person_id == pid,
            duty.service_original_date == occ.original_date,
            duty.service_series_id == occ.series_id,
            or_(duty.response.is_(None), duty.response != "withdrawn"),
            duty.department_id.in_(active.where(Department.roster_enabled.is_(True))),
            duty.purpose == PURPOSE,
            or_(DutyReply.response.is_(None), DutyReply.response != "declined"),
        )
        .correlate(occ)
        .exists()
    )
    manual = and_(
        occ.service_leader_slot_id.is_(None), active.where(Department.roster_enabled.is_(False)).exists()
    )
    return and_(
        occ.service_leader_id == pid,
        occ.status != "cancelled",
        member,
        or_(roster, manual),
        occ.series_id.in_(select(EventSeries.id).where(EventSeries.archived_at.is_(None))),
    )


def can_assign(db, actor, mid):
    return mid in roster_ids(db, actor.person_id, write=True) or any(
        "global"
        in scopes_for(
            db, actor.person_id, p, user_id=getattr(actor, "user_id", None) or getattr(actor, "id", None)
        )
        for p in ("services.assign_leader", "departments.edit")
    )


def lookup(db, series_id, day, state):
    return db.scalar(
        select(DutyAssignment)
        .where(
            DutyAssignment.service_series_id == series_id,
            DutyAssignment.service_original_date == day,
            DutyAssignment.purpose == PURPOSE,
            DutyAssignment.state == state,
        )
        .with_for_update()
    )


def check(db, department, data):
    if not data.service_series_id or not eligible(db, department.id, data.person_id):
        raise HTTPException(422, "Choose a service and one active Service Leading member")


def retire(db, slot):
    """Retain previous answers for audit, making every old invitation unusable."""
    from sqlalchemy import delete

    slot.state = "cancelled"
    slot.revision += 1
    for reply in slot.replies:
        reply.delivery = "cancelled"
        reply.token_hash = reply.destination_hash = None
    db.execute(
        delete(Notice).where(Notice.target_type.in_(("roster_duty", "leader_review")), Notice.target_id == slot.id)
    )


def notify(db, slot):
    from src.app.access.ministry import sources
    from src.app.access.models import PersonRole, Role, RoleGrant
    from src.app.users.models.database.models import User

    s = sources()

    managers = (
        select(s.c.person_id)
        .join(RoleGrant, RoleGrant.role_id == s.c.role_id)
        .where(
            s.c.department_id == slot.department_id,
            RoleGrant.permission == "ministry.roster_manage",
            RoleGrant.scope == "ministry",
        )
    )
    admins = select(PersonRole.person_id).join(Role).where(Role.key == "superadmin")
    for uid in db.scalars(
        select(User.id).where(User.enabled.is_(True), User.person_id.in_(admins.union(managers)))
    ):
        if not db.scalar(
            select(Notice.id).where(
                Notice.target_type == "leader_review", Notice.target_id == slot.id, Notice.user_id == uid
            )
        ):
            db.add(
                Notice(
                    user_id=uid,
                    section="ministries",
                    kind="leader_review",
                    target_type="leader_review",
                    target_id=slot.id,
                )
            )


def set_leader(db, occ, slot, pid):
    if occ.plan_status == "final" and occ.service_leader_id != pid:
        if not occ.leader_review:
            occ.final_leader_id = occ.service_leader_id
        occ.leader_review = occ.final_leader_id != pid
        if slot and occ.leader_review:
            notify(db, slot)
    occ.service_leader_id = pid
    occ.service_leader_slot_id = slot.id if slot and slot.state != "cancelled" else None


def reconcile(db, slot):
    if slot.purpose != PURPOSE:
        return
    occ = db.scalar(
        select(EventOccurrence).where(EventOccurrence.service_leader_slot_id == slot.id).with_for_update()
    )
    if not occ:
        return
    declined = personal_response(slot) == "declined" or slot.response == "withdrawn"
    set_leader(db, occ, slot, None if declined or slot.state == "cancelled" else slot.person_id)
    if declined and slot.state == "published" and not occ.leader_review:
        notify(db, slot)


def publish(service, slot, *, invite=True):
    from src.app.rosters.replies import publish_duty

    db = service.dao.db
    old = lookup(db, slot.service_series_id, slot.service_original_date, "published")
    if slot.replaces_id != (old.id if old else None):
        raise HTTPException(409, "Leader changed. Review the roster before publishing.")
    if old:
        retire(db, old)
        db.flush()
    series = service.dao.get_series(slot.service_series_id)
    if not series or series.archived_at:
        raise HTTPException(409, "Service is no longer available")
    occ = service._materialise(series, slot.service_original_date, commit=False)
    db.flush()
    db.refresh(occ, with_for_update=True)
    if occ.status == "cancelled":
        raise HTTPException(409, "Service has been cancelled")
    if invite:
        publish_duty(db, slot)
    else:
        slot.state = "published"
    set_leader(db, occ, slot, slot.person_id)


def change(service, department, series_id, day, payload):
    db = service.dao.db
    if payload.person_id and not eligible(db, department.id, payload.person_id):
        raise HTTPException(422, "Choose a current Service Leading member")
    series = service.dao.get_series(series_id)
    if not series or series.archived_at:
        raise HTTPException(404, "Service unavailable")
    view = service.get_occurrence(series_id, day)
    if view.status == "cancelled" or not view.event_type.has_order_of_service:
        raise HTTPException(409, "Choose an active service")
    if department.roster_enabled:
        old = lookup(db, series_id, day, "published")
        if (payload.slot_id, payload.revision) != ((old.id, old.revision) if old else (None, None)):
            raise HTTPException(409, "The roster changed. Refresh the plan.")
        if lookup(db, series_id, day, "draft"):
            raise HTTPException(409, "Review the draft in the roster before changing this leader.")
        if payload.person_id:
            if old and old.person_id == payload.person_id and old.response != "withdrawn":
                raise HTTPException(409, "This person is already rostered")
            row = DutyAssignment(
                department_id=department.id,
                purpose=PURPOSE,
                label="Lead service",
                person_id=payload.person_id,
                service_series_id=series_id,
                service_original_date=day,
                replaces_id=payload.slot_id,
            )
            db.add(row)
            db.flush()
            publish(service, row)
        elif old:
            retire(db, old)
            reconcile(db, old)
        else:
            set_leader(db, service._materialise(series, day, commit=False), None, None)
    else:
        occ = service._materialise(series, day, commit=False)
        db.flush()
        db.refresh(occ, with_for_update=True)
        set_leader(db, occ, None, payload.person_id)
    db.commit()
    return service._service_leader_person(db.get(Person, payload.person_id)) if payload.person_id else None


def annotate(db, rows):
    department = ministry(db)
    if not department:
        return
    ids = [r.id for r in rows if r.id]
    details = {
        occ.id: (person, slot)
        for occ, person, slot in db.execute(
            select(EventOccurrence, Person, DutyAssignment)
            .select_from(EventOccurrence)
            .outerjoin(Person, Person.id == EventOccurrence.service_leader_id)
            .outerjoin(DutyAssignment, DutyAssignment.id == EventOccurrence.service_leader_slot_id)
            .where(EventOccurrence.id.in_(ids))
        )
    }
    members = set(db.scalars(member_ids(department.id)))
    for row in rows:
        row.leader_enabled = True
        person, slot = details.get(row.id, (None, None))
        if person and person.id not in members:
            row.leader_reply = "unavailable"
        elif person:
            row.leader_name = " ".join(filter(None, (person.first_name, person.last_name)))
        if slot and not row.leader_reply:
            row.leader_reply = "unavailable" if slot.response == "withdrawn" else personal_response(slot)


def legacy_preview(db, department):
    from src.app.rosters.replies import local_now

    from sqlalchemy import func

    from src.app.departments.models.database.models import DepartmentGroup
    from src.app.events.models.database.models import MinistryRosterSettings
    from src.app.groups.models.database.models import Group, GroupMembership

    settings = db.get(MinistryRosterSettings, "service_leaders")
    group = db.get(Group, settings.group_id) if settings else None
    blocked = bool(
        group
        and (
            group.status != "active"
            or group.archived_at
            or group.department_id not in (None, department.id)
            or db.scalar(
                select(DepartmentGroup.id)
                .where(DepartmentGroup.group_id == group.id, DepartmentGroup.department_id != department.id)
                .limit(1)
            )
        )
    )
    add = bool(group and not blocked and group.department_id is None)
    members = set(db.scalars(member_ids(department.id)))
    extra = (
        set(
            db.scalars(
                select(GroupMembership.person_id)
                .join(Person)
                .where(
                    GroupMembership.group_id == group.id,
                    GroupMembership.status == "active",
                    GroupMembership.date_left.is_(None),
                    Person.archived_at.is_(None),
                )
            )
        )
        if add
        else set()
    )
    pending = []
    for occ, person in db.execute(
        select(EventOccurrence, Person)
        .join(Person, Person.id == EventOccurrence.service_leader_id)
        .join(EventSeries, EventSeries.id == EventOccurrence.series_id)
        .where(
            EventOccurrence.status != "cancelled",
            EventSeries.archived_at.is_(None),
            EventOccurrence.service_leader_slot_id.is_(None),
            func.coalesce(EventOccurrence.moved_to_date, EventOccurrence.original_date) >= local_now().date(),
        )
        .order_by(EventOccurrence.original_date, EventOccurrence.id)
    ):
        conflict = any(lookup(db, occ.series_id, occ.original_date, status) for status in ("draft", "published"))
        pending.append(
            dict(
                id=occ.id,
                person_id=person.id,
                day=occ.moved_to_date or occ.original_date,
                name=" ".join(filter(None, [person.first_name, person.last_name])),
                eligible=bool(department.roster_enabled and person.id in members | extra and not conflict),
            )
        )
    return dict(
        group_id=group.id if group else None,
        group_name=group.name if group else None,
        link=add,
        blocked=blocked,
        new_members=sorted(extra - members),
        assignments=pending,
    )


def import_legacy(service, department, reviewed):
    from src.app.audit.daos.auditDAO import AuditDAO
    from src.app.groups.models.database.models import Group

    db = service.dao.db
    preview = legacy_preview(db, department)
    if reviewed != fingerprint(preview):
        raise HTTPException(409, "The legacy group or service assignments changed. Review again.")
    if preview["link"]:
        db.get(Group, preview["group_id"]).department_id = department.id
        db.flush()
    imported = []
    for item in preview["assignments"]:
        if not item["eligible"]:
            continue
        occ = db.get(EventOccurrence, item["id"])
        slot = DutyAssignment(
            department_id=department.id,
            service_series_id=occ.series_id,
            service_original_date=occ.original_date,
            person_id=occ.service_leader_id,
            purpose=PURPOSE,
            label="Lead service",
        )
        db.add(slot)
        db.flush()
        publish(service, slot, invite=False)
        imported.append(occ.id)
    AuditDAO(db).record(
        "ministry_access",
        department.id,
        "import_leaders",
        {
            "group": preview["group_id"],
            "linked": preview["link"],
            "occurrences": imported,
        },
        actor_user_id=db.info.get("notification_actor"),
    )
    db.commit()
    return {"imported": len(imported)}


def fingerprint(data):
    import hashlib
    import json

    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def withdraw_ineligible(db):
    """An invitation must not become usable again after leaving and rejoining."""
    from sqlalchemy import func
    from src.app.rosters.replies import local_now

    department = ministry(db)
    if not department:
        return
    query = (
        select(DutyAssignment)
        .join(EventOccurrence, EventOccurrence.service_leader_slot_id == DutyAssignment.id)
        .where(
            DutyAssignment.department_id == department.id,
            DutyAssignment.state == "published",
            DutyAssignment.purpose == PURPOSE,
            or_(DutyAssignment.response.is_(None), DutyAssignment.response != "withdrawn"),
            func.coalesce(EventOccurrence.moved_to_date, EventOccurrence.original_date) >= local_now().date(),
            ~DutyAssignment.person_id.in_(member_ids(department.id)),
        )
        .with_for_update(of=DutyAssignment)
    )
    for slot in db.scalars(query):
        slot.response = "withdrawn"
        slot.revision += 1
        for reply in slot.replies:
            reply.token_hash = reply.destination_hash = None
            reply.delivery = "obsolete"
        reconcile(db, slot)
