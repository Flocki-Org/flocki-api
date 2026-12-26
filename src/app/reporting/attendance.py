"""Read model of published register evidence. Never infer absence from silence."""
from datetime import timedelta
from dataclasses import dataclass
from sqlalchemy import and_, delete, func, or_, select, literal, case, union_all, Date, Integer, String
from fastapi import HTTPException

from src.app.events.models.database.models import EventOccurrence, EventSeries, AttendanceVisitor
from src.app.events.recurrence import dates_between, schedule_from_series
from src.app.people.models.database.models import Person
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.departments.organisation import automatic_sources
from .models import AttendanceMeeting, AttendanceMark

PROJECTION_REVISION = 2
MAX_SCOPE_OCCURRENCES = 400


def parsed(data):
    """Validate source identity/mark shape without copying names or notes."""
    reg = data.get("published") if isinstance(data, dict) else None
    if reg is None:
        return False, []
    if not isinstance(reg, dict):
        raise ValueError("Invalid register")
    members, marks = data.get("members"), reg.get("marks")
    if not isinstance(members, list) or not isinstance(marks, list) or len(members) != len(marks):
        raise ValueError("Invalid frozen register")
    records = []
    seen = set()
    for member, mark in zip(members, marks):
        pid = member.get("id") if isinstance(member,dict) else None
        if type(pid) is not int or pid <= 0 or pid in seen or type(mark) is not int or mark not in (0,1,2,3):
            raise ValueError("Invalid frozen register")
        seen.add(pid)
        records.append(dict(person_id=pid, visitor_id=None, mark=mark, expected=True, first_visit=False))
    visitors = set()
    extras = reg.get("extra", [])
    if not isinstance(extras, list):
        raise ValueError("Invalid register extras")
    for item in extras:
        if not isinstance(item,dict):
            raise ValueError("Invalid register extra")
        pid, vid = item.get("person_id"), item.get("visitor_id")
        first_visit = item.get("first",False)
        if type(first_visit) is not bool or (pid is not None and first_visit):
            raise ValueError("Invalid first-visit identity")
        if pid is not None:
            if type(pid) is not int or pid <= 0 or pid in seen or vid is not None:
                raise ValueError("Conflicting person identity")
            seen.add(pid)
        elif vid is not None:
            if type(vid) is not int or vid <= 0 or vid in visitors:
                raise ValueError("Conflicting visitor identity")
            visitors.add(vid)
        else:  # named but unlinked extra is not person evidence
            continue
        records.append(dict(person_id=pid, visitor_id=vid, mark=1, expected=False, first_visit=first_visit))
    return True, records


def project(db, row):
    """Replace one occurrence's projection atomically with the source write."""
    if not row.attendance_version:
        return
    db.flush()
    meeting = db.scalar(select(AttendanceMeeting).where(AttendanceMeeting.occurrence_id == row.id))
    if meeting is None:
        meeting = AttendanceMeeting(occurrence_id=row.id, source_version=row.attendance_version,
                                    valid=False, published=False)
        db.add(meeting)
        db.flush()
    db.execute(delete(AttendanceMark).where(AttendanceMark.meeting_id == meeting.id,
                                             AttendanceMark.tenant_id == row.tenant_id))
    meeting.source_version = row.attendance_version
    meeting.projection_revision = PROJECTION_REVISION
    meeting.mode = row.attendance_mode
    meeting.published = False
    meeting.named_usable = False
    meeting.valid = False
    for attr in ("named_present","named_absent","apologies","anonymous","first_time_guests","known_minimum","room_count"):
        setattr(meeting,attr,None)
    try:
        published, records = parsed(row.attendance_data or {})
        people = {r["person_id"] for r in records if r["person_id"]}
        visitors = {r["visitor_id"] for r in records if r["visitor_id"]}
        if people != set(db.scalars(select(Person.id).where(Person.id.in_(people)))):
            raise ValueError("Unknown person")
        visitor_rows = db.execute(select(AttendanceVisitor.id, AttendanceVisitor.person_id).where(
            AttendanceVisitor.id.in_(visitors), AttendanceVisitor.group_id == row.attendance_group,
            or_(AttendanceVisitor.group_id.is_not(None), AttendanceVisitor.origin == row.id))).all()
        if visitors != {r.id for r in visitor_rows}:
            raise ValueError("Unknown visitor")
        known = [r.person_id for r in visitor_rows if r.person_id]
        if len(set(known)) != len(known) or people.intersection(known):
            raise ValueError("Conflicting linked identity")
        meeting.valid, meeting.published = True, published
        if published and any(r["expected"] and r["mark"]==0 for r in records):
            raise ValueError("Published register contains unknown marks")
        reg = (row.attendance_data or {}).get("published") or {}
        if published:
            raw_marks=reg.get("marks",[])
            extras=reg.get("extra",[])
            anonymous,first,room=reg.get("anonymous",0),reg.get("first",0),reg.get("room")
            if (type(anonymous) is not int or anonymous<0 or type(first) is not int or not 0<=first<=anonymous
                    or room is not None and (type(room) is not int or room<0)):
                raise ValueError("Invalid totals")
            minimum=raw_marks.count(1)+len(extras)+anonymous
            if room is not None and room<minimum:
                raise ValueError("Inconsistent room count")
            meeting.named_present=raw_marks.count(1)+len(extras)
            meeting.named_absent=raw_marks.count(2)
            meeting.apologies=raw_marks.count(3)
            meeting.anonymous=anonymous
            meeting.first_time_guests=first+sum(bool(e.get("first")) for e in extras)
            meeting.known_minimum=minimum if row.attendance_mode!="room" else None
            meeting.room_count=room
        meeting.named_usable = published and (row.attendance_mode in ("names","group") or
            (row.attendance_mode=="both" and (bool(records) or reg.get("room")==0)))
        db.add_all(AttendanceMark(meeting_id=meeting.id, **r) for r in records)
    except ValueError:
        meeting.named_usable = False
        # Unusable evidence must remain visibly unavailable, not become zero.
        meeting.valid = False
    db.flush()


def backfill(db, limit):
    """Bounded repeatable batch. Lock source rows against simultaneous edits."""
    statement = select(EventOccurrence).outerjoin(AttendanceMeeting,
        AttendanceMeeting.occurrence_id == EventOccurrence.id).where(
        EventOccurrence.attendance_version > 0,
        or_(AttendanceMeeting.id.is_(None), AttendanceMeeting.source_version != EventOccurrence.attendance_version,
            AttendanceMeeting.projection_revision != PROJECTION_REVISION)
    ).order_by(EventOccurrence.id).limit(limit)
    if db.get_bind().dialect.name == "postgresql":
        statement = statement.with_for_update(of=EventOccurrence, skip_locked=True)
    rows = db.scalars(statement).all()
    for row in rows:
        project(db,row)
    db.commit()
    return {"processed":len(rows), "may_have_more":len(rows)==limit}


@dataclass
class ScopedMeeting:
    effective: object
    time: object
    original: object
    fact: object
    usable: bool
    stale: bool
    invalid: bool
    mode: str


def scope(db, options, as_of):
    """Expand only a single explicit series over a bounded, church-local window."""
    series = db.get(EventSeries, options.series_id)
    if not series or series.status != "active":
        raise HTTPException(422, "Choose an available attendance series")
    local = as_of + timedelta(hours=2)
    end = local.date()
    start = end - timedelta(days=options.days-1)
    scheduled = set(dates_between(schedule_from_series(series),start,end))
    rows = db.scalars(select(EventOccurrence).where(EventOccurrence.series_id==series.id,
        or_(EventOccurrence.original_date.between(start,end),EventOccurrence.moved_to_date.between(start,end)))
        .limit(MAX_SCOPE_OCCURRENCES+1)).all()
    if len(rows)>MAX_SCOPE_OCCURRENCES:
        raise HTTPException(422,"Too many attendance occurrences. Choose a shorter time window.")
    by_day = {r.original_date:r for r in rows}
    ids = [r.id for r in rows]
    facts = {m.occurrence_id:m for m in db.scalars(select(AttendanceMeeting).where(AttendanceMeeting.occurrence_id.in_(ids)))}
    events = []
    for day in scheduled | set(by_day):
        row = by_day.get(day)
        if day not in scheduled and not (row and (row.attendance_version or row.moved_to_date)):
            continue
        effective = (row.moved_to_date if row else None) or day
        if not start <= effective <= end or row and row.status=="cancelled":
            continue
        when = (row.start_time if row else None) or series.start_time
        if effective == end and when and when > local.time():
            continue
        mode = (row.attendance_mode if row else None) or series.attendance_mode or "off"
        if mode == "off":
            continue
        if (row.attendance_group if row and row.attendance_version else series.group_id):
            mode = "group"
        elif mode=="group":
            mode="both"
        fact = facts.get(row.id) if row else None
        stale = bool(row and row.attendance_version and (fact is None or fact.source_version != row.attendance_version or fact.projection_revision != PROJECTION_REVISION))
        invalid = bool(fact and not fact.valid)
        usable = bool(fact and fact.valid and fact.published and fact.named_usable and not stale and mode in ("names","both","group"))
        events.append(ScopedMeeting(effective,when or local.time().replace(hour=0,minute=0,second=0,microsecond=0),
            day,fact,usable,stale,invalid,mode))
    if len(events)>MAX_SCOPE_OCCURRENCES:
        raise HTTPException(422,"Too many attendance occurrences. Choose a shorter time window.")
    events.sort(key=lambda e:(e.effective,e.time,e.original),reverse=True)
    usable_ids=[e.fact.id for e in events if e.usable]
    recent=events[:options.consecutive]
    streak_ids=[e.fact.id for e in recent if e.usable]
    stale=sum(e.stale for e in events)
    invalid=sum(e.invalid for e in events)
    return series, events, usable_ids, streak_ids, stale, invalid, start, end


def person_metrics(db, options, as_of):
    from .catalogue import Field
    series, events, usable, streak, stale, invalid, start, end = scope(db,options,as_of)
    ready = not stale and not invalid and len(usable) >= options.min_meetings
    # A linked visitor contributes presence using their CURRENT verified link,
    # without writing duplicate marks into every historical register on conversion.
    identity = func.coalesce(AttendanceMark.person_id, AttendanceVisitor.person_id)
    source = AttendanceMark.__table__.outerjoin(AttendanceVisitor.__table__,
        and_(AttendanceMark.visitor_id==AttendanceVisitor.id,AttendanceMark.tenant_id==AttendanceVisitor.tenant_id))
    def count(mark, ids, expected=False):
        stmt = select(func.count(func.distinct(AttendanceMark.meeting_id))).select_from(source).where(
            AttendanceMark.tenant_id==Person.tenant_id, identity==Person.id,
            AttendanceMark.meeting_id.in_(ids),AttendanceMark.mark==mark)
        if expected:
            stmt=stmt.where(AttendanceMark.expected.is_(True))
        return stmt.correlate(Person).scalar_subquery()
    present = count(1,usable)
    absent = count(2,usable,True)
    apologies = count(3,usable,True)
    # Any positive record (including a later linked visitor) prevents a confirmed absence streak.
    last_absences=count(2,streak,True)
    last_presence=count(1,streak)
    streak_ready=not stale and not invalid and len(streak)==options.consecutive
    effective_date = func.coalesce(EventOccurrence.moved_to_date,EventOccurrence.original_date)
    last_present = select(func.max(effective_date)).select_from(source.join(AttendanceMeeting.__table__,
        AttendanceMark.meeting_id==AttendanceMeeting.id).join(EventOccurrence.__table__,
        AttendanceMeeting.occurrence_id==EventOccurrence.id)).where(AttendanceMark.tenant_id==Person.tenant_id,
        identity==Person.id,AttendanceMark.mark==1,AttendanceMark.meeting_id.in_(usable)).correlate(Person).scalar_subquery()
    fields = {
        "attendance.last_present":Field("Last recorded presence in window","date",last_present),
        "attendance.present":Field("Recorded presences","number",present),
        "attendance.absent":Field("Explicit absences","number",absent),
        "attendance.apologies":Field("Apologies","number",apologies),
        "attendance.no_presence":Field("No recorded presence","boolean",case((literal(ready),present==0))),
        "attendance.consecutive_absences":Field("Absent at last selected meetings","boolean",
            case((literal(streak_ready),and_(last_absences==options.consecutive,last_presence==0)))),
        "attendance.usable":Field("Usable named registers","number",literal(len(usable))),
    }
    if series.group_id:
        group=db.get(Group,series.group_id)
        if group and group.automatic:
            sources=automatic_sources().subquery()
            group_ids=select(sources.c.source_id).where(sources.c.group_id==series.group_id)
        else:
            group_ids=[series.group_id]
        population=Person.id.in_(select(GroupMembership.person_id).where(GroupMembership.group_id.in_(group_ids),
            GroupMembership.status=="active",or_(GroupMembership.date_left.is_(None),GroupMembership.date_left>end),
            or_(GroupMembership.current_period_start.is_(None),GroupMembership.current_period_start<=end)))
    else:
        population=Person.lifecycle_status.in_(["member","regular_attender"])
    warnings=[f"{start.isoformat()} to {end.isoformat()}: {len(usable)} usable named registers of {len(events)} actual meetings.",
              "No recorded presence is not proof of absence. Room totals and unidentified visitors are not person evidence."]
    if stale or invalid:
        warnings.append(f"{stale} registers need indexing and {invalid} contain invalid evidence. Absence conclusions are unavailable.")
    if not ready:
        warnings.append("Insufficient named-register evidence for a no-recorded-presence conclusion.")
    if not streak_ready:
        warnings.append("The recent confirmed absence sequence is incomplete.")
    return fields,population,warnings


def attendance_metadata():
    from .catalogue import Field
    return {key:Field(label,kind,literal(None)) for key,label,kind in [
        ("attendance.present","Recorded presences","number"),("attendance.absent","Explicit absences","number"),
        ("attendance.apologies","Apologies","number"),("attendance.no_presence","No recorded presence","boolean"),
        ("attendance.consecutive_absences","Absent at last selected meetings","boolean"),
        ("attendance.usable","Usable named registers","number"),("attendance.last_present","Last recorded presence in window","date")]}



def meeting_dataset(db, options, as_of, catalogue_only=False):
    from .catalogue import Dataset, Field
    # Calendar expansion is bounded to 365 days, not a scan of all registers.
    # Materialize only the occurrence keys/coverage; join existing facts in SQL
    # so filters and grouping never process all Person marks in Python.
    if catalogue_only:
        events=[]
        warnings=[]
    else:
        series,events,usable,streak,stale,invalid,start,end=scope(db,options,as_of)
        warnings=[f"{start.isoformat()} to {end.isoformat()}: {len(events)} actual meetings. Missing and invalid registers have unknown totals.",
            "Known minimum is not added to room headcount. Room headcount is shown only if explicitly recorded."]
    def record(event):
        fact=event.fact
        usable=bool(fact and fact.valid and fact.published and not event.stale)
        state="needs indexing" if event.stale else "invalid" if event.invalid else "published" if usable else "draft or missing"
        values=[event.original.isoformat(),event.effective,event.mode,state,fact.id if usable else None]
        return select(*(literal(v,type_=kind).label(key) for v,kind,key in zip(values,
            [String(),Date(),String(),String(),Integer()],["key","day","mode","coverage","fact_id"])))
    if events:
        parts=[record(event) for event in events]
        src=(union_all(*parts) if len(parts)>1 else parts[0]).subquery()
    else:
        src=select(literal("",String()).label("key"),literal(None,Date()).label("day"),
            literal("",String()).label("mode"),literal("",String()).label("coverage"),
            literal(None,Integer()).label("fact_id")).where(literal(False)).subquery()
    from src.app.tenancy.context import current_tenant_id
    fact=AttendanceMeeting.__table__
    q=select(src.c.key).select_from(src.outerjoin(fact,and_(src.c.fact_id==fact.c.id,fact.c.tenant_id==current_tenant_id())))
    fields={
        "meeting.date":Field("Meeting date","date",src.c.day),
        "meeting.mode":Field("Attendance mode","text",src.c.mode),
        "meeting.coverage":Field("Register status","text",src.c.coverage),
        "meeting.room_count":Field("Recorded room headcount","number",fact.c.room_count),
        "meeting.known_minimum":Field("Recorded known minimum","number",fact.c.known_minimum),
        "meeting.named_present":Field("Named presences","number",fact.c.named_present),
        "meeting.absent":Field("Explicit absences","number",fact.c.named_absent),
        "meeting.apologies":Field("Apologies","number",fact.c.apologies),
        "meeting.anonymous":Field("Anonymous guests","number",fact.c.anonymous),
        "meeting.first_time":Field("First-time guests","number",fact.c.first_time_guests),
    }
    return Dataset("meetings","Attendance by meeting","One row per actual attendance-enabled meeting",q,src.c.key,fields,
        ["meeting.date","meeting.coverage","meeting.room_count","meeting.known_minimum","meeting.first_time"],warnings=warnings)


def first_visit_dataset(db, options, as_of, people, catalogue_only=False):
    """Only verified, explicitly marked first visits; never identify anonymous guests."""
    from .catalogue import Dataset, Field
    warnings=[]
    if catalogue_only:
        first_date=literal(None,Date())
    else:
        _,events,usable,_,stale,invalid,start,end=scope(db,options,as_of)
        marks=AttendanceMark.__table__
        visitor=AttendanceVisitor.__table__
        meeting=AttendanceMeeting.__table__
        occurrence=EventOccurrence.__table__
        source=marks.join(visitor,and_(marks.c.visitor_id==visitor.c.id,marks.c.tenant_id==visitor.c.tenant_id)).join(
            meeting,and_(marks.c.meeting_id==meeting.c.id,marks.c.tenant_id==meeting.c.tenant_id)).join(
            occurrence,and_(meeting.c.occurrence_id==occurrence.c.id,meeting.c.tenant_id==occurrence.c.tenant_id))
        day=func.coalesce(occurrence.c.moved_to_date,occurrence.c.original_date)
        first_date=select(func.min(day)).select_from(source).where(
            marks.c.tenant_id==Person.tenant_id,visitor.c.person_id==Person.id,
            marks.c.first_visit.is_(True),marks.c.mark==1,marks.c.meeting_id.in_(usable)).correlate(Person).scalar_subquery()
        warnings=[f"{start.isoformat()} to {end.isoformat()}: {len(usable)} usable named registers of {len(events)} actual meetings.",
                  "Only explicitly flagged first visits with a verified linked Person are listed. Anonymous and unlinked guests are excluded; first visit means recorded in this selected window."]
        if stale or invalid:
            warnings.append(f"{stale} registers need indexing and {invalid} contain invalid evidence. The list may be incomplete.")
    fields={k:v for k,v in people.fields.items() if k in ("person.name","person.lifecycle","flow.has_active","flow.has_enrollment")}
    fields["visitor.first_date"]=Field("Recorded first-visit date","date",first_date)
    return Dataset("visitors","First-time visitors","One row per Person linked to an explicit first-time visit",
                   people.query.where(first_date.is_not(None)),Person.id,fields,
                   ["person.name","visitor.first_date","flow.has_enrollment"],"/people/",Person.id,warnings,people.relations)
