from sqlalchemy import (JSON, Date, Column, DateTime, ForeignKey, ForeignKeyConstraint, Index,
                        Integer, String, UniqueConstraint, event, DDL, text)
from src.app.database import Base
from src.app.notifications.models import now


class Flow(Base):
    __tablename__ = "people_flows"
    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    description = Column(String, nullable=False)
    state = Column(String, default="draft", nullable=False)
    revision = Column(Integer, default=1, nullable=False)
    options = Column(JSON, nullable=False)
    creator = Column(Integer, nullable=False)
    created = Column(DateTime, default=now, nullable=False)
    updated = Column(DateTime, default=now, onupdate=now, nullable=False)


class Step(Base):
    __tablename__ = "people_flow_steps"
    id = Column(Integer, primary_key=True)
    flow = Column(Integer, ForeignKey("people_flows.id"), nullable=False)
    position = Column(Integer, nullable=False)
    name = Column(String(120), nullable=False)
    instructions = Column(String, nullable=False)
    actions = Column(JSON, nullable=False)
    owner = Column(String(32))
    due_days = Column(Integer)
    __table_args__ = (UniqueConstraint("flow", "position"), UniqueConstraint("flow", "id"))


class Run(Base):
    __tablename__ = "people_flow_enrolments"
    id = Column(Integer, primary_key=True)
    flow = Column(Integer, ForeignKey("people_flows.id"), nullable=False)
    person = Column(Integer, ForeignKey("people.id"), nullable=False)
    step = Column(Integer, nullable=False)
    credits = Column(JSON, nullable=False, default=list)
    status = Column(String, default="active", nullable=False)
    version = Column(Integer, default=1, nullable=False)
    entered = Column(DateTime, default=now, nullable=False)
    assignee = Column(String(32))
    deadline = Column(Date)
    ended = Column(DateTime)
    __table_args__ = (
        ForeignKeyConstraint(["flow", "step"], ["people_flow_steps.flow", "people_flow_steps.id"]),
        Index("uq_flow_active", "flow", "person", unique=True,
              sqlite_where=text("status='active'"), postgresql_where=text("status='active'")),
        Index("ix_flow_board", "flow", "step", "status", "entered", "id"),
        Index("ix_flow_profile", "person", "status"),
    )


class Entry(Base):
    __tablename__ = "people_flow_events"
    id = Column(Integer, primary_key=True)
    run = Column(Integer, ForeignKey("people_flow_enrolments.id"), nullable=False)
    actor = Column(Integer, nullable=False)
    command = Column(String(36), nullable=False)
    request = Column(JSON, nullable=False)
    previous = Column(Integer, ForeignKey("people_flow_steps.id"))
    destination = Column(Integer, ForeignKey("people_flow_steps.id"), nullable=False)
    operation = Column(String, nullable=False)
    at = Column(DateTime, default=now, nullable=False)
    result = Column(JSON, nullable=False)
    __table_args__ = (UniqueConstraint("actor", "command"), Index("ix_flow_history", "run", "at"))


class Delivery(Base):
    __tablename__ = "people_flow_deliveries"
    entry = Column(Integer, ForeignKey("people_flow_events.id"), primary_key=True)
    recipient = Column(Integer, primary_key=True)
    notice = Column(Integer, ForeignKey("notification_inbox.id", ondelete="SET NULL"))


class Revision(Base):
    """Append-only snapshots. Null flow identifies church defaults."""
    __tablename__ = "people_flow_revisions"
    id = Column(Integer, primary_key=True)
    flow = Column(Integer, ForeignKey("people_flows.id"))
    actor = Column(Integer, nullable=False)
    at = Column(DateTime, default=now, nullable=False)
    snapshot = Column(JSON, nullable=False)


class CardComment(Base):
    __tablename__ = "people_flow_comments"
    id = Column(Integer, primary_key=True)
    run = Column(Integer, ForeignKey("people_flow_enrolments.id"), nullable=False)
    actor = Column(Integer, nullable=False)
    author = Column(String, nullable=False)
    step_name = Column(String(120), nullable=False)
    body = Column(String(4000), nullable=False)
    at = Column(DateTime, default=now, nullable=False)
    __table_args__ = (Index("ix_flow_comments_run_id", "run", "id"),)


for model in (Flow, Step, Run, Entry, Delivery, Revision, CardComment):
    table = model.__table__
    for statement in (f"ALTER TABLE {table.name} ENABLE ROW LEVEL SECURITY",
                      f"REVOKE ALL ON TABLE {table.name} FROM PUBLIC"):
        event.listen(table, "after_create", DDL(statement).execute_if(dialect="postgresql"))
