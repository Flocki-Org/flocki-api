"""Private, on-demand reports; a saved definition never grants source access."""
from datetime import date, datetime, timedelta
from decimal import Decimal
import csv
import io
import base64
import hashlib
import hmac
import json
from threading import BoundedSemaphore

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select, text, func
from sqlalchemy.exc import DBAPIError

from src.app.i18n import language, current, tr
from src.app.audit.models.database.models import AuditLog
from src.app.database import get_db
from src.app.config import settings
from src.app.tenancy.context import current_tenant_id
from src.app.notifications.models import now
from src.app.sermons.access import get_sermon_actor
from .catalogue import allowed, registry
from src.app.access.service import is_superadmin
from src.app.events.models.database.models import EventSeries
from .compiler import compile_report
from .models import ReportDefinition
from .schemas import Definition, RunInput, SaveInput, Group, Relation

DB = Depends(get_db)
Actor = Depends(get_sermon_actor)
RUN_SLOTS = BoundedSemaphore(2)


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/reports", tags=["Reports"], dependencies=[Depends(private)])


def guard(db, actor, permission="reports.view"):
    if not allowed(db, actor, "reports.view") or not allowed(db, actor, permission):
        raise HTTPException(403, "Reporting permission required")


def resolve(db, actor, definition, as_of):
    if definition.attendance is not None and (definition.dataset not in ("people", "attendance", "meetings", "visitors") or not is_superadmin(db, actor.person_id)):
        raise HTTPException(403, "Attendance reporting requires administrator access")
    if definition.dataset in ("attendance","meetings","visitors") and definition.attendance is None:
        raise HTTPException(422, "Choose an attendance event series")
    dataset = registry(db, actor, as_of, attendance=definition.attendance,requested_dataset=definition.dataset).get(definition.dataset)
    if dataset is None:
        raise HTTPException(403, "You do not have access to this report dataset")
    return dataset, compile_report(dataset, definition)


def template(key, title, description, dataset, columns, conditions, sort):
    return dict(key=key, title=tr(title), description=tr(description), definition=dict(schema_version=1, dataset=dataset,
        columns=columns, filters=dict(logic="all", children=[dict(field=f, op=o, value=v) for f,o,v in conditions]),
        sort=[dict(field=f, direction=d) for f,d in sort]))


@router.get("/catalogue")
def catalogue(db=DB, actor=Actor):
    guard(db, actor)
    datasets = registry(db, actor, now(), catalogue_only=True)
    templates = [
        template("follow-up", "People waiting for follow-up", "Active flow enrollments older than 14 days.", "flows",
                 ["person.name", "flow.name", "flow.step", "flow.age", "flow.due"],
                 [("flow.status", "eq", "active"), ("flow.age", "gt", 14)], [("flow.age", "desc")]),
        template("overdue-flow", "Overdue follow-ups", "Active enrollments past their effective deadline.", "flows",
                 ["person.name", "flow.name", "flow.step", "flow.due", "flow.age"],
                 [("flow.overdue", "eq", True)], [("flow.due", "asc")]),
        template("stuck-task", "Tasks stuck in progress", "Open tasks in their current column for more than 14 days.", "tasks",
                 ["task.title", "task.ministry", "task.column", "task.assignee", "task.age"],
                 [("task.completed", "eq", False), ("task.age", "gt", 14)], [("task.age", "desc")]),
        template("unknown-task-age", "Tasks with unknown column age", "Legacy open tasks without recorded column-entry time.", "tasks",
                 ["task.title", "task.ministry", "task.column", "task.updated"],
                 [("task.completed", "eq", False), ("task.entered", "not_set", None)], []),
        template("overdue-tasks", "Overdue ministry tasks", "Open tasks past their due date.", "tasks",
                 ["task.title", "task.ministry", "task.assignee", "task.due"],
                 [("task.overdue", "eq", True)], [("task.due", "asc")]),
        template("directory", "People directory", "Choose profile fields and filter the active directory.", "people",
                 ["person.name", "person.lifecycle", "person.membership"], [], [("person.name", "asc")]),
    ]
    series = []
    if "attendance" in datasets:
        series = [dict(id=s.id, label=s.title) for s in db.scalars(select(EventSeries).where(
            EventSeries.status=="active").order_by(EventSeries.title).limit(500))]
        templates.extend([
            template("sunday-follow-up","Sunday attendance follow-up","No recorded attendance in the selected 42-day window; requires adequate named registers.","attendance",
                     ["person.name","attendance.last_present","attendance.present","attendance.usable"],[("attendance.no_presence","eq",True)],[]),
            template("study-absence","Bible study confirmed absences","Explicit absences at the last three actual meetings. Choose a Bible study series.","attendance",
                     ["person.name","attendance.absent","attendance.apologies","attendance.last_present"],[("attendance.consecutive_absences","eq",True)],[]),
            template("attendance-trends","Attendance trends","Compare actual meetings and known totals. Missing registers remain unknown.","meetings",
                     ["meeting.date","meeting.coverage","meeting.room_count","meeting.known_minimum","meeting.first_time"],[],[("meeting.date","asc")]),
            template("first-time-visitors","First-time visitors needing follow-up","Verified linked people explicitly marked first-time visitors, with no recorded non-draft flow enrollment. Choose an event series.","visitors",
                     ["person.name","visitor.first_date","flow.has_enrollment"],[("flow.has_enrollment","eq",False)],[("visitor.first_date","desc")]),
            template("combined-follow-up","Attendance and overdue follow-ups","People with no recorded presence and an overdue active People Flow.","people",
                     ["person.name","attendance.last_present","flow.has_overdue","attendance.usable"],[("attendance.no_presence","eq",True),("flow.has_overdue","eq",True)],[]),
        ])
    if "people" in datasets and "active_flow" in datasets["people"].relations:
        people_waiting=template("people-waiting","People stuck in a flow","One row per person with an active flow waiting more than 14 days. Add flow and step conditions to the same enrollment.","people",
            ["person.name","person.membership","flow.has_active","flow.has_overdue"],[],[("person.name","asc")])
        people_waiting["definition"]["filters"]["children"]=[{"relation":"active_flow","quantifier":"exists","where":{
            "logic":"all","children":[{"field":"flow.age","op":"gt","value":14}]}}]
        templates.append(people_waiting)
    if "people" in datasets and "group_membership" in datasets["people"].relations:
        # Deliberately unselected: the user must choose a group. Never infer a
        # default by name or use an arbitrary tenant-specific ID.
        not_in_group=template("not-in-group","People not in a selected group","Find people who are not currently in a particular group or automatic ministry container. Choose the group before running.","people",
            ["person.name","person.lifecycle","person.membership"],[],[("person.name","asc")])
        not_in_group["definition"]["filters"]["children"]=[{"relation":"group_membership","quantifier":"none","where":{
            "logic":"all","children":[{"field":"group.id","op":"eq","value":None}]}}]
        templates.append(not_in_group)
    if "flows" in datasets:
        bottleneck=template("flow-bottlenecks","Flow bottlenecks","Count active enrollments by current step and review the longest waits.","flows",
            ["person.name","flow.name","flow.step","flow.age"],[("flow.status","eq","active")],[("flow.age","desc")])
        bottleneck["definition"]["group_by"]="flow.step_id"
        templates.append(bottleneck)
    if "tasks" in datasets:
        work=template("task-workload","Task workload","Open tasks grouped by assigned person.","tasks",
            ["task.title","task.assignee","task.ministry","task.due"],[("task.completed","eq",False)],[("task.due","asc")])
        work["definition"]["group_by"]="task.assignee_id"
        templates.append(work)
    return dict(attendance_series=series,datasets=[dict(key=d.key, label=tr(d.label), grain=tr(d.grain), defaults=d.defaults,
        fields=[f.metadata(key) for key,f in d.fields.items()],
        relations=[r.metadata(key) for key,r in d.relations.items()]) for d in datasets.values()],
        templates=[t for t in templates if t["definition"]["dataset"] in datasets],
        can_create=allowed(db, actor, "reports.create"),
        can_export=allowed(db, actor, "reports.export") and allowed(db, actor, "people.export"))


def execute(db, actor, definition, limit, offset=0, as_of=None):
    as_of = as_of or now()
    if not RUN_SLOTS.acquire(blocking=False):
        raise HTTPException(429, "Reports are busy. Try again shortly.")
    try:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout = '8000ms'"))
        dataset, statement = resolve(db, actor, definition, as_of)
        results = db.execute(statement.limit(limit + 1).offset(offset)).mappings().all()
        summary = None
        if definition.group_by:
            field = dataset.fields[definition.group_by]
            expression = field.expression
            from .compiler import predicate
            count = func.count(dataset.identity)
            groups = db.execute(dataset.query.with_only_columns(expression, count, maintain_column_froms=True)
                .where(predicate(definition.filters, dataset)).group_by(expression)
                .order_by(count.desc(), expression.asc().nulls_last()).limit(21)).all()
            summary = dict(field=field.metadata(definition.group_by), groups=[
                dict(value=serial(value), count=n) for value,n in groups[:20]], truncated=len(groups)>20)
        trend = None
        if dataset.key == "meetings":
            # Bound recurrence expansion including moved occurrences.
            # Chart from the same authorized, filtered meeting query; never
            # derive totals from paginated detail or substitute 0 for null.
            from .compiler import predicate
            from .attendance import MAX_SCOPE_OCCURRENCES
            keys=("meeting.date","meeting.coverage","meeting.room_count","meeting.known_minimum")
            expr=[dataset.fields[k].expression for k in keys]
            points=db.execute(dataset.query.with_only_columns(dataset.identity,*expr,maintain_column_froms=True)
                .where(predicate(definition.filters,dataset))
                .order_by(expr[0],dataset.identity).limit(MAX_SCOPE_OCCURRENCES)).all()
            trend=[dict(key=key,date=serial(day),coverage=coverage,room_count=serial(room),known_minimum=serial(minimum))
                   for key,day,coverage,room,minimum in points]
        columns = [dataset.fields[k].metadata(k) for k in definition.columns]
        rows = [dict(key=r["_row"], cells={key: serial(r[key]) for key in definition.columns},
                     link=f"{dataset.link}{r['_link']}"+("/tasks" if dataset.key=="tasks" else "") if dataset.link else None) for r in results[:limit]]
        return dict(dataset=dataset.key, grain=tr(dataset.grain), as_of=as_of.isoformat()+"Z", columns=columns,
                    rows=rows, summary=summary, trend=trend, next_offset=offset+limit if len(results)>limit and offset+limit <= 10000 else None,
                    warnings=(dataset.warnings or []) + (["Legacy task column ages may be unknown. Blank ages are not counted as stuck tasks."]
                        if dataset.key == "tasks" else []))
    except DBAPIError:
        db.rollback()
        raise HTTPException(503, "Report could not complete. Try a narrower report.") from None
    finally:
        RUN_SLOTS.release()


def serial(value):
    if isinstance(value, datetime):
        return value.isoformat()+"Z"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


@router.post("/attendance/backfill")
def index_attendance(db=DB, actor=Actor):
    guard(db, actor, "reports.create")
    if not is_superadmin(db, actor.person_id):
        raise HTTPException(403, "Administrator access required")
    from .attendance import backfill
    return backfill(db, 50)


def fingerprint(definition):
    return hashlib.sha256(json.dumps(definition.model_dump(),sort_keys=True,separators=(",",":")).encode()).hexdigest()


def signed_run(actor, definition, as_of):
    raw=json.dumps([str(current_tenant_id()),actor.id,fingerprint(definition),as_of.isoformat()],separators=(",",":")).encode()
    sig=hmac.digest(settings.flocki_secret_key.encode(),b"reports-run-v1:"+raw,"sha256")
    return base64.urlsafe_b64encode(raw+sig).decode()


def run_time(token, actor, definition):
    try:
        blob=base64.b64decode(token,altchars=b"-_",validate=True)
        if base64.urlsafe_b64encode(blob).decode()!=token:
            raise ValueError()
        raw,sig=blob[:-32],blob[-32:]
        expected=hmac.digest(settings.flocki_secret_key.encode(),b"reports-run-v1:"+raw,"sha256")
        if not hmac.compare_digest(sig,expected):
            raise ValueError()
        tenant,uid,digest,stamp=json.loads(raw)
        as_of=datetime.fromisoformat(stamp)
        if (tenant!=str(current_tenant_id()) or uid!=actor.id or digest!=fingerprint(definition)
                or not now()-timedelta(minutes=30)<=as_of<=now()):
            raise ValueError()
        return as_of
    except (ValueError,TypeError,UnicodeError):
        raise HTTPException(422,"Report preview expired or changed. Run it again.") from None


@router.post("/run")
def run(payload: RunInput, db=DB, actor=Actor):
    guard(db, actor)
    if payload.offset and not payload.run_token:
        raise HTTPException(422,"Run the report before requesting another page.")
    as_of=run_time(payload.run_token,actor,payload.definition) if payload.run_token else now()
    result=execute(db, actor, payload.definition, payload.limit, payload.offset, as_of)
    result["run_token"]=signed_run(actor,payload.definition,as_of)
    return result


def own(db, actor, report_id, lock=False):
    q = select(ReportDefinition).where(ReportDefinition.id == report_id,
                                      ReportDefinition.owner_user_id == actor.id)
    report = db.scalar(q.with_for_update() if lock else q)
    if report is None:
        raise HTTPException(404, "Report unavailable")
    return report


def view(db, actor, report, datasets=None, authorized_series=None):
    try:
        definition = Definition.model_validate(report.definition)
        if datasets is None:
            resolve(db, actor, definition, now())
        else:
            if definition.attendance is not None and (authorized_series is None or definition.attendance.series_id not in authorized_series):
                raise ValueError("Unavailable attendance scope")
            if definition.dataset in ("attendance","meetings","visitors") and definition.attendance is None:
                raise ValueError("Missing attendance scope")
            dataset=datasets.get(definition.dataset)
            if dataset is None:
                raise ValueError("Unavailable dataset")
            def has_attendance(group):
                return any(has_attendance(c) if isinstance(c,Group) else
                           has_attendance(c.where) if isinstance(c,Relation) else
                           c.field.startswith("attendance.") for c in group.children)
            if definition.attendance is None and (has_attendance(definition.filters) or any(k.startswith("attendance.") for k in definition.columns)
                    or any(s.field.startswith("attendance.") for s in definition.sort) or (definition.group_by or "").startswith("attendance.")):
                raise ValueError("Missing attendance scope")
            compile_report(dataset,definition)
        visible = True
    except (HTTPException, ValueError):
        visible = False
    return dict(id=report.id, title=report.title, description=report.description, revision=report.revision,
                favourite=report.favourite, definition=report.definition if visible else None,
                available=visible, updated_at=report.updated_at)


@router.get("")
def listing(db=DB, actor=Actor):
    guard(db, actor)
    reports = db.scalars(select(ReportDefinition).where(ReportDefinition.owner_user_id == actor.id)
                         .order_by(ReportDefinition.favourite.desc(), ReportDefinition.updated_at.desc()).limit(200)).all()
    datasets=registry(db,actor,now(),catalogue_only=True)
    series=set(db.scalars(select(EventSeries.id).where(EventSeries.status=="active"))) if "attendance" in datasets else None
    return [view(db, actor, report,datasets,series) for report in reports]


def audit(db, actor, report, action):
    db.add(AuditLog(entity_type="report", entity_id=report.id, actor_user_id=actor.id, action=action, summary={}))


@router.post("", status_code=201)
def create(payload: SaveInput, db=DB, actor=Actor):
    guard(db, actor, "reports.create")
    resolve(db, actor, payload.definition, now())
    if len(db.scalars(select(ReportDefinition.id).where(ReportDefinition.owner_user_id == actor.id).limit(200)).all()) >= 200:
        raise HTTPException(422, "Remove an old report before creating another")
    report = ReportDefinition(owner_user_id=actor.id, title=payload.title, description=payload.description,
                              definition=payload.definition.model_dump(), favourite=payload.favourite)
    db.add(report)
    db.flush()
    audit(db, actor, report, "create")
    db.commit()
    return view(db, actor, report)


@router.put("/{report_id}")
def update(report_id: int, payload: SaveInput, db=DB, actor=Actor):
    guard(db, actor, "reports.create")
    report = own(db, actor, report_id, lock=True)
    if payload.revision != report.revision:
        raise HTTPException(409, "Report changed. Reload before saving.")
    resolve(db, actor, payload.definition, now())
    report.title, report.description = payload.title, payload.description
    report.definition, report.favourite = payload.definition.model_dump(), payload.favourite
    report.revision += 1
    audit(db, actor, report, "edit")
    db.commit()
    return view(db, actor, report)


@router.delete("/{report_id}", status_code=204)
def delete(report_id: int, db=DB, actor=Actor):
    guard(db, actor, "reports.create")
    report = own(db, actor, report_id, lock=True)
    audit(db, actor, report, "delete")
    db.delete(report)
    db.commit()
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


def safe_csv(value):
    if value is None:
        return ""
    if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))):
        return "'" + value
    return value


@router.post("/export")
def export(definition: Definition, db=DB, actor=Actor, translated: bool = False):
    guard(db, actor, "reports.export")
    # Export begins with the established People export boundary only. Custom
    # fields require a distinct export-policy decision and are excluded.
    def non_directory_filter(group):
        return any(non_directory_filter(item) if isinstance(item, Group) else
                   isinstance(item, Relation) or not item.field.startswith("person.") or
                   item.field.startswith("person.custom.") for item in group.children)
    if (definition.dataset != "people" or definition.attendance is not None or definition.group_by is not None or not allowed(db, actor, "people.export")
        or any(not k.startswith("person.") or k.startswith("person.custom.") for k in definition.columns)
        or non_directory_filter(definition.filters)
        or any(not item.field.startswith("person.") or item.field.startswith("person.custom.") for item in definition.sort)):
        raise HTTPException(403, "This report cannot be exported")
    with language(current.get() if translated else "en"):
        result = execute(db, actor, definition, 5000)
    if result["next_offset"] is not None:
        raise HTTPException(422, "Narrow your report to fewer than 5,000 rows before exporting")
    sink = io.StringIO()
    writer = csv.writer(sink)
    writer.writerow([safe_csv(c["label"]) for c in result["columns"]])
    for row in result["rows"]:
        writer.writerow([safe_csv(row["cells"][key]) for key in definition.columns])
    db.add(AuditLog(entity_type="report", entity_id=0, actor_user_id=actor.id, action="export", summary={}))
    db.commit()
    return Response(sink.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="flocki-report.csv"', "Cache-Control": "private, no-store"})
