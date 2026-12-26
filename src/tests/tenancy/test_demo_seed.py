from uuid import uuid4

from sqlalchemy import select, func

from src.app.tenancy.context import TenantContext, tenant_context, setup_session
from src.app.tenancy.session import bind_control_session, bind_setup_session
from src.app.tenancy.models import Tenant
from src.app.tenancy.demo_seed import seed_demo_data
from src.app.database import SessionLocal
from src.app.seed import ReferenceSeed
from src.app.people.models.database.models import Person, Household
from src.app.church.models.database.models import Church
from src.app.users.models.database.models import User
from src.app.departments.models.database.models import Department
from src.app.departments.ministry_types import BUILTIN_TYPES
from src.app.events.models.database.models import EventOccurrence, EventSeries
from src.app.events.recurrence import WEEKDAYS, dates_between, schedule_from_series
from src.app.rosters.models import DutyAssignment
from src.app.ministry_tasks.models import TaskCard
from src.app.people_flows.models import Run
from src.app.sermons.models import Sermon
from src.app.worship.models.database.models import Song
from src.app.domain_events.models import DomainEvent, Delivery
from src.app.website.models import Website
from datetime import datetime, timedelta
import pytest


def test_demo_seed_is_transactional_and_tenant_scoped(initialized_app_database):
    uid=uuid4()
    slug="demo-"+uid.hex[:12]
    with SessionLocal() as db:
        bind_control_session(db)
        db.add(Tenant(id=uid, slug=slug, status="pending_setup", is_demo=True))
        db.commit()
    try:
        with tenant_context(TenantContext(uid,slug,"pending_setup",True)), setup_session():
            with SessionLocal() as db:
                bind_setup_session(db)
                person=Person(first_name="Fixture",last_name="Admin")
                db.add(person)
                db.flush()
                user=User(first_name="Fixture",last_name="Admin",email="demo@example.org",person_id=person.id)
                church=Church(name="Fixture church",created=datetime.now())
                db.add_all([user,church])
                db.flush()
                ReferenceSeed(db).seed(commit=False,default_ministry=False)
                seed_demo_data(db,admin_person_id=person.id,admin_user_id=user.id,church_id=church.id)
                for cls,minimum in [(Person,37),(Household,12),(Department,len(BUILTIN_TYPES)),
                                    (EventOccurrence,10),(DutyAssignment,50),(TaskCard,40),
                                    (Run,6),(Sermon,5),(Song,8),(Website,1)]:
                    assert db.scalar(select(func.count()).select_from(cls))>=minimum, cls.__name__
                # New fictional demos have examples that exercise reports:
                # unknown legacy tenure, a known stuck task and an old run.
                tasks=list(db.scalars(select(TaskCard)))
                assert any(t.column_entered_at is None for t in tasks)
                assert any(t.column_entered_at is not None and
                           (t.updated_at-t.column_entered_at).days>=14 for t in tasks)
                runs=list(db.scalars(select(Run)))
                assert any((datetime.utcnow()-r.entered).days>=14 for r in runs)
                series_rows = list(db.scalars(select(EventSeries)))
                assert len(series_rows) == 8
                assert sum(series.frequency == "weekly" for series in series_rows) == 5
                for series in series_rows:
                    start = series.start_date
                    days = dates_between(schedule_from_series(series), start, start + timedelta(days=14))
                    if series.frequency == "weekly":
                        assert series.by_weekday == WEEKDAYS[start.weekday()]
                        assert days == [start, start + timedelta(days=7), start + timedelta(days=14)]
                    else:
                        assert series.by_weekday is None
                        assert days == [start]
                registers = [o.attendance_data["published"] for o in db.scalars(select(EventOccurrence))
                             if o.attendance_data and o.attendance_data.get("published")]
                assert len(registers) == 5
                for register in registers:
                    assert register["room"] == register["marks"].count(1) + register["anonymous"]
                assert db.scalar(select(func.count()).select_from(User))==1
                assert not db.scalar(select(DomainEvent.id).where(DomainEvent.dispatched_at.is_(None)))
                assert not db.scalar(select(Delivery.id).where(Delivery.status=="pending"))
                with pytest.raises(RuntimeError,match="empty"):
                    seed_demo_data(db,admin_person_id=person.id,admin_user_id=user.id,church_id=church.id)
                db.rollback()
            with SessionLocal() as db:
                bind_setup_session(db)
                assert db.scalar(select(func.count()).select_from(Person))==0
    finally:
        with SessionLocal() as db:
            bind_control_session(db)
            db.delete(db.get(Tenant,uid))
            db.commit()
