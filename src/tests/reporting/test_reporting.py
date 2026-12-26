from datetime import datetime, timedelta
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.app.database import Base
from src.app.access.models import Role, PersonRole
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User
from src.app.people_flows.models import Flow, Run, Step
from src.app.ministry_tasks.models import TaskCard, TaskColumn
from src.app.departments.models.database.models import Department
from src.app.reporting import router as api
from src.app.reporting.schemas import Definition, RunInput, SaveInput


@pytest.fixture
def sample(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        as_of = datetime(2026, 12, 26, 12)
        monkeypatch.setattr(api, "now", lambda: as_of)
        db.add_all([Person(id=i, first_name=f"Person {i}") for i in range(1, 5)])
        db.add_all([User(id=i, person_id=i) for i in (1, 2, 3)])
        db.add(Role(id=1, name="Admin", name_key="admin", key="superadmin"))
        db.flush()
        db.add_all([PersonRole(person_id=i, role_id=1) for i in (1, 2)])
        db.add(Department(id=1, name="Welcome", tasks_enabled=True))
        db.add_all([TaskColumn(id=1, ministry_id=1, name="Progress", position=1),
                    TaskColumn(id=2, ministry_id=1, name="Completed", position=2, marks_completed=True)])
        db.add_all([TaskCard(id=i, ministry_id=1, column_id=column, title=f"Task {i}", created_by=1,
                            column_entered_at=as_of-timedelta(days=age) if age else None)
                    for i, column, age in [(1,1,15),(2,1,3),(3,1,None),(4,2,20)]])
        db.add(Flow(id=1, name="Visitors", description="", options={}, creator=1, state="published"))
        db.add(Step(id=1, flow=1, name="Follow up", position=0, instructions="", actions=[], due_days=14))
        db.add_all([Run(id=i, flow=1, step=1, person=i, entered=as_of-timedelta(days=age), status=status)
                    for i, age, status in [(1,15,"active"),(2,3,"active"),(3,20,"completed")]])
        db.commit()
        yield db, db.get(User, 1), db.get(User, 2), db.get(User, 3)


def definition(db, actor, key):
    return Definition.model_validate(next(t["definition"] for t in api.catalogue(db, actor)["templates"] if t["key"] == key))


def test_templates_age_and_unknown(sample):
    db, a, _, _ = sample
    for key, rows in [("follow-up", [1]),("stuck-task",[1]),("unknown-task-age",[3]),("overdue-flow",[1])]:
        result = api.run(RunInput(definition=definition(db,a,key)),db,a)
        assert [r["key"] for r in result["rows"]] == rows


def test_saved_reports_are_private_and_revision_checked(sample):
    db, a, b, c = sample
    payload = SaveInput(title="My report", definition=definition(db,a,"directory"))
    created = api.create(payload,db,a)
    assert api.listing(db,b) == []
    with pytest.raises(HTTPException) as e:
        api.update(created["id"],payload,db,b)
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        api.update(created["id"],payload,db,a)
    assert e.value.status_code == 409
    assert api.update(created["id"], payload.model_copy(update={"revision":1}),db,a)["revision"] == 2
    with pytest.raises(HTTPException) as e:
        api.catalogue(db,c)
    assert e.value.status_code == 403


def test_filters_reject_unknown_and_escape_wildcards(sample):
    db, a, _, _ = sample
    raw = dict(dataset="people",columns=["person.name"],filters={"children":[{"field":"person.name","op":"contains","value":"%"}]})
    assert not api.run(RunInput(definition=Definition.model_validate(raw)),db,a)["rows"]
    raw["filters"]["children"][0]["field"] = "person.pastoral_notes"
    with pytest.raises(HTTPException) as e:
        api.run(RunInput(definition=Definition.model_validate(raw)),db,a)
    assert e.value.status_code == 422


def test_task_move_resets_age_only_on_real_move(sample,monkeypatch):
    from src.app.ministry_tasks import service
    from src.app.trello import outbox
    monkeypatch.setattr(outbox,"enqueue_task_event",lambda *args, **kwargs: None)
    db, a, _, _ = sample
    card = db.get(TaskCard,1)
    entered = card.column_entered_at
    service.update_task(db,ministry_id=1,card_id=1,version=card.version,changes={"title":"Edited"},notify=False)
    assert card.column_entered_at == entered
    service.update_task(db,ministry_id=1,card_id=1,version=card.version,changes={"column_id":1,"position":7},notify=False)
    assert card.column_entered_at == entered
    service.update_task(db,ministry_id=1,card_id=1,version=card.version,changes={"column_id":2},notify=False)
    assert card.column_entered_at > entered


def test_spreadsheet_formula_is_neutralized():
    assert api.safe_csv(" =1+1") == "' =1+1"
    assert api.safe_csv("Normal") == "Normal"


def test_attendance_presence_absence_and_incomplete_scope(sample):
    from datetime import date
    from src.app.events.models.database.models import EventType, EventSeries, EventOccurrence
    from src.app.reporting.attendance import project, backfill
    from src.app.reporting.schemas import AttendanceScope
    db, a, _, _ = sample
    for person in db.scalars(__import__('sqlalchemy').select(Person)):
        person.lifecycle_status = "member"
    db.add(EventType(id=1,name="Service",tracks_attendance=True))
    db.add(EventSeries(id=1,event_type_id=1,title="Sunday",start_date=date(2026,11,29),frequency="weekly",attendance_mode="both"))
    db.flush()
    for i,day in enumerate([date(2026,11,29),date(2026,12,6),date(2026,12,13),date(2026,12,20)],1):
        row=EventOccurrence(id=i,series_id=1,original_date=day,attendance_mode="both",attendance_version=1,
            attendance_data={"members":[{"id":1},{"id":2},{"id":3}],"published":{"marks":[2,1,3],"extra":[]}})
        db.add(row)
        db.flush()
        project(db,row)
    db.commit()
    scope=AttendanceScope(series_id=1,days=42,min_meetings=4)
    q=definition(db,a,"sunday-follow-up").model_copy(update={"attendance":scope})
    assert {r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]} == {1,3,4}
    q=definition(db,a,"study-absence").model_copy(update={"attendance":scope})
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]] == [1]
    cross=definition(db,a,"combined-follow-up").model_copy(update={"attendance":scope})
    assert [r["key"] for r in api.run(RunInput(definition=cross),db,a)["rows"]] == [1]
    # A draft does not replace the published evidence, but a stale version
    # must block conclusions until the historical projection catches up.
    row=db.get(EventOccurrence,4)
    row.attendance_version=2
    row.attendance_data=dict(row.attendance_data,draft={"marks":[1,1,1]})
    db.commit()
    result=api.run(RunInput(definition=q),db,a)
    assert not result["rows"]
    assert any("need indexing" in w for w in result["warnings"])
    assert backfill(db,50)["processed"] == 1
    assert backfill(db,50)["processed"] == 0
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]] == [1]
    # Missing future/actual register must break the sequence.
    row.attendance_mode="room"
    db.commit()
    assert not api.run(RunInput(definition=q),db,a)["rows"]


def test_attendance_parser_does_not_assume_unknown_mark():
    from src.app.reporting.attendance import parsed
    assert parsed({"members":[{"id":9}],"published":{"marks":[0]}})[1][0]["mark"]==0
    with pytest.raises(ValueError):
        parsed({"members":[{"id":9}],"published":{"marks":[]}})


def test_http_routes_and_validation(sample):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.app.database import get_db
    from src.app.sermons.access import get_sermon_actor
    # Exercise request parsing and authorization on an isolated, thread-safe
    # test database with real SQLAlchemy models.
    from sqlalchemy.pool import StaticPool
    engine = create_engine("sqlite://",connect_args={"check_same_thread":False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Person(id=1,first_name="Test"))
        db.add(User(id=1,person_id=1))
        db.add(Role(id=1,key="superadmin",name="Admin",name_key="admin"))
        db.flush()
        db.add(PersonRole(person_id=1,role_id=1))
        db.commit()
    app=FastAPI()
    app.include_router(api.router)
    def session():
        with Session(engine) as db:
            yield db
    actor=User(id=1,person_id=1,enabled=True)
    app.dependency_overrides[get_db]=session
    app.dependency_overrides[get_sermon_actor]=lambda:actor
    from src.app.tenancy.context import citychurch_context, tenant_context
    with tenant_context(citychurch_context()), TestClient(app) as client:
        res=client.get("/reports/catalogue")
        assert res.status_code==200
        assert res.headers["Cache-Control"]=="private, no-store"
        definition={"dataset":"people","columns":["person.name"],"filters":{"children":[]}}
        assert client.post("/reports/run",json={"definition":definition}).status_code==200
        assert client.post("/reports/run",json={"definition":dict(definition,columns=["password"])}).status_code==422
        assert client.post("/reports/run",json={"definition":definition,"limit":201}).status_code==422
        actor.enabled=False
        assert client.get("/reports/catalogue").status_code==403


def test_group_counts_and_reference_filters(sample):
    db,a,_,_=sample
    q=definition(db,a,"flow-bottlenecks")
    result=api.run(RunInput(definition=q),db,a)
    assert result["summary"]["groups"]==[{"value":1,"count":2}]
    assert not result["summary"]["truncated"]
    q=Definition.model_validate(dict(dataset="tasks",columns=["task.title"],
        filters={"children":[{"field":"task.ministry_id","op":"eq","value":1}]}))
    assert len(api.run(RunInput(definition=q),db,a)["rows"])==4
    q.filters.children[0].value=123456
    with pytest.raises(HTTPException):
        api.run(RunInput(definition=q),db,a)


def test_page_token_is_actor_and_definition_bound(sample):
    db,a,b,_=sample
    q=definition(db,a,"directory")
    first=api.run(RunInput(definition=q,limit=1),db,a)
    next_page=api.run(RunInput(definition=q,offset=1,limit=1,run_token=first["run_token"]),db,a)
    assert first["as_of"]==next_page["as_of"]
    assert first["rows"][0]["key"]!=next_page["rows"][0]["key"]
    with pytest.raises(HTTPException):
        api.run(RunInput(definition=q,offset=1,limit=1,run_token=first["run_token"]),db,b)
    with pytest.raises(HTTPException):
        api.run(RunInput(definition=q,offset=1,limit=1,run_token=first["run_token"]+"a"),db,a)


def test_attendance_meeting_reports_preserve_missing_zero_and_moved(sample):
    from datetime import date
    from src.app.events.models.database.models import EventType, EventSeries, EventOccurrence
    from src.app.reporting.attendance import project
    from src.app.reporting.schemas import AttendanceScope
    db,a,_,_=sample
    db.add(EventType(id=12,name="Service"))
    db.add(EventSeries(id=12,event_type_id=12,title="Sunday",start_date=date(2026,12,6),frequency="weekly",attendance_mode="both"))
    db.flush()
    row=EventOccurrence(id=12,series_id=12,original_date=date(2026,12,6),moved_to_date=date(2026,12,7),
        attendance_mode="both",attendance_version=1,attendance_data={"members":[],"published":{
        "marks":[],"extra":[],"room":0,"anonymous":0,"first":0}})
    db.add(row);db.flush();project(db,row)
    db.add(EventOccurrence(id=13,series_id=12,original_date=date(2026,12,13),status="cancelled"))
    db.commit()
    q=definition(db,a,"attendance-trends").model_copy(update={"attendance":AttendanceScope(series_id=12,days=42)})
    result=api.run(RunInput(definition=q),db,a)
    assert len(result["rows"])==2
    assert result["rows"][0]["cells"]["meeting.date"]=="2026-12-07"
    assert result["rows"][0]["cells"]["meeting.room_count"]==0
    assert result["rows"][1]["cells"]["meeting.date"]=="2026-12-20"
    assert result["rows"][1]["cells"]["meeting.room_count"] is None
    # Trend is independent of table pagination, preserves the explicit zero,
    # and represents the missing register as unknown.
    page=api.run(RunInput(definition=q,limit=1),db,a)
    assert len(page["rows"])==1
    assert [(p["date"],p["room_count"]) for p in page["trend"]]==[("2026-12-07",0),("2026-12-20",None)]
    q.filters.children.append(__import__("src.app.reporting.schemas",fromlist=["Condition"]).Condition(field="meeting.room_count",op="is_set"))
    assert len(api.run(RunInput(definition=q),db,a)["trend"])==1


def test_typed_custom_fields_and_multi_select(sample):
    from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldOption, CustomFieldTab, CustomFieldValue
    db,a,_,_=sample
    tab=CustomFieldTab(name="Training",sensitive=False)
    db.add(tab);db.flush()
    number=CustomFieldDefinition(name="Years",field_type="number",entity_type="person",tab_id=tab.id)
    multi=CustomFieldDefinition(name="Training topics",field_type="multi_select",entity_type="person",tab_id=tab.id)
    db.add_all([number,multi]);db.flush()
    db.add_all([CustomFieldOption(field_id=multi.id,value=v,label=v.title()) for v in ["a","b"]])
    db.add_all([CustomFieldValue(field_id=number.id,entity_type="person",entity_id=1,value_number=12),
                CustomFieldValue(field_id=number.id,entity_type="person",entity_id=2,value_number=2),
                CustomFieldValue(field_id=multi.id,entity_type="person",entity_id=1,value_json=["a","b"]),
                CustomFieldValue(field_id=multi.id,entity_type="person",entity_id=2,value_json=["b"])])
    db.commit()
    num=f"person.custom.{number.id}";key=f"person.custom.{multi.id}"
    q=Definition.model_validate(dict(dataset="people",columns=["person.name",key],
        filters={"children":[{"field":num,"op":"gt","value":10},{"field":key,"op":"all_of","value":["a","b"]}]}))
    rows=api.run(RunInput(definition=q),db,a)["rows"]
    assert [r["key"] for r in rows]==[1]
    assert rows[0]["cells"][key]==["a","b"]
    q.filters.children=[q.filters.children[1].model_copy(update={"op":"none_of","value":["a"]})]
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]]==[2]
    tab.sensitive=True;db.commit()
    with pytest.raises(HTTPException):
        api.run(RunInput(definition=q),db,a)


def test_related_flow_filters_require_one_matching_enrollment_and_deduplicate(sample):
    from src.app.reporting.schemas import Relation, Group
    db,a,_,_=sample
    # Person 1 is old in flow 1 and recently entered flow 2.
    # Person 2 is recent in flow 1 but old in flow 2.
    db.add(Flow(id=2,name="Membership",description="",options={},creator=1,state="published"))
    db.add(Step(id=2,flow=2,name="Interview",position=0,instructions="",actions=[],due_days=14))
    db.add_all([Run(id=4,flow=2,step=2,person=1,entered=api.now()-timedelta(days=3),status="active"),
                Run(id=5,flow=2,step=2,person=2,entered=api.now()-timedelta(days=25),status="active")])
    db.commit()
    q=Definition.model_validate(dict(dataset="people",columns=["person.name"],filters={"children":[
        {"relation":"active_flow","quantifier":"exists","where":{"children":[
            {"field":"flow.id","op":"eq","value":2},{"field":"flow.age","op":"gt","value":14}]}}]}))
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]]==[2]
    condition=q.filters.children[0]
    # Different relation nodes may intentionally match different enrollments,
    # but a Person still appears only once.
    q.filters.children=[condition.model_copy(update={"where":Group(children=[condition.where.children[0]])}),
                        condition.model_copy(update={"where":Group(children=[condition.where.children[1]])})]
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]]==[1,2]
    q.filters.children=[condition.model_copy(update={"quantifier":"none"})]
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]]==[1,3,4]
    saved=api.create(SaveInput(title="Relational report",definition=q),db,a)
    assert saved["available"] and api.listing(db,a)[0]["definition"]["filters"]["children"][0]["relation"]=="active_flow"
    q.filters.children=[condition]
    with pytest.raises(HTTPException) as exc:
        api.export(q,db,a)
    assert exc.value.status_code==403


def test_group_membership_relation_uses_current_rollups_and_fails_closed(sample):
    from src.app.groups.models.database.models import Group as OrgGroup, GroupMembership
    from src.app.access.models import RoleGrant
    db,a,_,restricted=sample
    from sqlalchemy import select
    db.add_all([OrgGroup(id=2,name="Study North",department_id=1),
                OrgGroup(id=3,name="Study South",department_id=1)])
    db.flush()
    combined_id=db.scalar(select(OrgGroup.id).where(OrgGroup.department_id==1,OrgGroup.automatic.is_(True)))
    assert combined_id is not None
    db.add_all([GroupMembership(group_id=2,person_id=1),GroupMembership(group_id=3,person_id=1),
                GroupMembership(group_id=2,person_id=2,status="inactive"),
                GroupMembership(group_id=3,person_id=3)])
    role=Role(id=2,key="report-reader",name="Report reader",name_key="report reader",
              grants=[RoleGrant(permission=p,scope="global") for p in ("people.view","reports.view")])
    db.add(role);db.flush();db.add(PersonRole(person_id=restricted.person_id,role_id=role.id))
    db.commit()
    q=Definition.model_validate(dict(dataset="people",columns=["person.name"],filters={"children":[
        {"relation":"group_membership","quantifier":"exists","where":{"children":[
            {"field":"group.id","op":"eq","value":combined_id}]}}]}))
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]]==[1,3]
    rel=q.filters.children[0]
    q.filters.children=[rel.model_copy(update={"quantifier":"none"})]
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]]==[2,4]
    datasets=api.catalogue(db,restricted)["datasets"]
    assert next(d for d in datasets if d["key"]=="people")["relations"]==[]
    with pytest.raises(HTTPException) as exc:
        api.run(RunInput(definition=q),db,restricted)
    assert exc.value.status_code==422
    rel.where.children[0].value=99999
    with pytest.raises(HTTPException):
        api.run(RunInput(definition=q),db,a)


def test_empty_or_nested_related_scope_rejected():
    from pydantic import ValidationError
    for where in ({"children":[]},{"children":[{"relation":"active_flow","where":{"children":[
            {"field":"flow.id","op":"eq","value":1}]}}]}):
        with pytest.raises(ValidationError):
            Definition.model_validate(dict(dataset="people",columns=["person.name"],filters={"children":[
                {"relation":"active_flow","where":where}]}))


def test_first_visit_requires_verified_identity_and_rebuilds_old_projection(sample):
    from datetime import date
    from sqlalchemy import select
    from src.app.events.models.database.models import EventType, EventSeries, EventOccurrence, AttendanceVisitor
    from src.app.reporting.attendance import project, backfill
    from src.app.reporting.models import AttendanceMeeting
    from src.app.reporting.schemas import AttendanceScope
    db,a,_,_=sample
    db.get(Person,4).lifecycle_status="visitor"
    db.add(EventType(id=15,name="Service",tracks_attendance=True))
    db.add(EventSeries(id=15,event_type_id=15,title="Sunday",start_date=date(2026,12,20),attendance_mode="both"))
    db.flush()
    occurrence=EventOccurrence(id=15,series_id=15,original_date=date(2026,12,20),
            attendance_mode="both",attendance_version=1)
    db.add(occurrence);db.flush()
    db.add_all([AttendanceVisitor(id=15,origin=15,name="Linked already enrolled",person_id=1),
                AttendanceVisitor(id=16,origin=15,name="Unlinked first-time visitor"),
                AttendanceVisitor(id=17,origin=15,name="Not a first visit",person_id=2)])
    db.flush()
    occurrence.attendance_data={"members":[],"published":{"marks":[],"extra":[
        {"visitor_id":15,"first":True},{"visitor_id":16,"first":True},
        {"visitor_id":17,"first":False}],"anonymous":2,"first":1,"room":5}}
    project(db,occurrence);db.commit()
    q=definition(db,a,"first-time-visitors").model_copy(update={"attendance":AttendanceScope(series_id=15,days=14)})
    assert api.run(RunInput(definition=q),db,a)["rows"]==[]
    # The linkage is used at read time, not guessed by matching names.
    db.get(AttendanceVisitor,16).person_id=4
    db.commit()
    result=api.run(RunInput(definition=q),db,a)
    assert [r["key"] for r in result["rows"]]==[4]
    assert result["rows"][0]["cells"]["visitor.first_date"]=="2026-12-20"
    fact=db.scalar(select(AttendanceMeeting).where(AttendanceMeeting.occurrence_id==15))
    fact.projection_revision=1
    db.commit()
    assert api.run(RunInput(definition=q),db,a)["rows"]==[]
    assert backfill(db,50)["processed"]==1
    assert [r["key"] for r in api.run(RunInput(definition=q),db,a)["rows"]]==[4]
    assert backfill(db,50)["processed"]==0
