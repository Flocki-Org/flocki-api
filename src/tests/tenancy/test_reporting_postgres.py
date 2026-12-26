"""Actual RLS and cross-tenant FK tests; executed by PostgreSQL CI."""
from uuid import UUID, uuid4
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from src.app.database import SessionLocal
from src.app.reporting.models import ReportDefinition
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.session import bind_request_session
from src.app.users.models.database.models import User


def ctx(tenant, slug):
    return TenantContext(UUID(tenant), slug, "active")


def test_report_definition_tenant_isolation(initialized_app_database):
    suffix=uuid4().hex
    with tenant_context(ctx(CITYCHURCH_ID,"citychurch")), SessionLocal() as db:
        bind_request_session(db)
        user=User(email=f"report-{suffix}@example.invalid",enabled=True)
        db.add(user);db.flush()
        report=ReportDefinition(owner_user_id=user.id,title="Private",definition={"dataset":"people"})
        db.add(report);db.flush()
        report_id, owner_id=report.id,user.id
        db.commit()
    with tenant_context(ctx(MIDRAND_ID,"midrandchapel")), SessionLocal() as db:
        bind_request_session(db)
        assert db.get(ReportDefinition,report_id) is None
        assert db.scalar(text("SELECT count(*) FROM report_definitions WHERE id=:id"),{"id":report_id})==0
        db.add(ReportDefinition(owner_user_id=owner_id,title="Cross tenant",definition={}))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
    with tenant_context(ctx(CITYCHURCH_ID,"citychurch")), SessionLocal() as db:
        bind_request_session(db)
        assert db.scalar(select(ReportDefinition.id).where(ReportDefinition.id==report_id))==report_id
        db.delete(db.get(ReportDefinition,report_id))
        db.delete(db.get(User,owner_id))
        db.commit()


def test_related_flow_scope_is_tenant_safe_on_postgres(initialized_app_database):
    from datetime import timedelta
    from fastapi import HTTPException
    from src.app.access.models import Role, RoleGrant, PersonRole
    from src.app.people.models.database.models import Person
    from src.app.people_flows.models import Flow, Run, Step
    from src.app.reporting.schemas import Definition, RunInput
    from src.app.reporting import router as api
    suffix=uuid4().hex
    tenants=[ctx(CITYCHURCH_ID,"citychurch"),ctx(MIDRAND_ID,"midrandchapel")]
    fixtures=[]
    try:
        for tenant in tenants:
            with tenant_context(tenant),SessionLocal() as db:
                bind_request_session(db)
                person=Person(first_name="Reporting synthetic "+suffix)
                db.add(person);db.flush()
                user=User(person_id=person.id,email=f"relation-{suffix}@example.invalid",enabled=True)
                role=Role(key="report-"+suffix,name="Report "+suffix,name_key="report "+suffix,
                          grants=[RoleGrant(permission=permission,scope="global") for permission in (
                              "people.view","people_flows.view","reports.view")])
                db.add_all([user,role]);db.flush()
                db.add(PersonRole(person_id=person.id,role_id=role.id))
                flow=Flow(name="Example flow "+suffix,description="",options={},creator=user.id,state="published")
                db.add(flow);db.flush()
                step=Step(flow=flow.id,name="Follow up",position=0,instructions="",actions=[])
                db.add(step);db.flush()
                run=Run(flow=flow.id,step=step.id,person=person.id,entered=api.now()-timedelta(days=20),status="active")
                db.add(run);db.flush()
                fixtures.append((person.id,user.id,role.id,flow.id,step.id,run.id))
                db.commit()
        for i,tenant in enumerate(tenants):
            pid,uid,_,fid,_,_=fixtures[i]
            foreign_fid=fixtures[1-i][3]
            with tenant_context(tenant),SessionLocal() as db:
                bind_request_session(db)
                actor=db.get(User,uid)
                # Actual PostgreSQL elapsed-time SQL and correlated EXISTS.
                query=Definition.model_validate(dict(dataset="people",columns=["person.name"],filters={"children":[
                    {"relation":"active_flow","where":{"children":[{"field":"flow.id","op":"eq","value":fid},
                        {"field":"flow.age","op":"gt","value":14}]}}]}))
                assert [row["key"] for row in api.run(RunInput(definition=query),db,actor)["rows"]]==[pid]
                query.filters.children[0].where.children[0].value=foreign_fid
                with pytest.raises(HTTPException) as exc:
                    api.run(RunInput(definition=query),db,actor)
                assert exc.value.status_code==422
    finally:
        for tenant,(pid,uid,rid,fid,sid,run_id) in zip(tenants,fixtures):
            with tenant_context(tenant),SessionLocal() as db:
                bind_request_session(db)
                for model,id_ in ((Run,run_id),(Step,sid),(Flow,fid),(User,uid),(Person,pid),(Role,rid)):
                    row=db.get(model,id_)
                    if row:
                        db.delete(row)
                        db.flush()
                db.commit()
