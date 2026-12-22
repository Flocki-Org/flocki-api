"""Ministry schedules are independent of service plan creation."""
from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, String, Time, func

from sqlalchemy.orm import relationship

from src.app.database import Base


class DutyAssignment(Base):
    __tablename__ = "ministry_duty_assignments"
    id = Column(Integer, primary_key=True)
    department_id = Column(Integer, ForeignKey("ministries.id"), nullable=False)
    service_series_id = Column(Integer, ForeignKey("event_series.id", ondelete="CASCADE"))
    service_original_date = Column(Date)
    duty_date = Column(Date)
    start_time = Column(Time)
    label = Column(String(120), nullable=False)
    plan_item_kind = Column(String(24))
    purpose = Column(String(24))
    replaces_id = Column(Integer)
    person_id = Column(Integer, ForeignKey("people.id"))
    group_id = Column(Integer, ForeignKey("groups.id"))
    state = Column(String(16), nullable=False, default="draft")
    replies = relationship("DutyReply", cascade="all, delete-orphan", lazy="selectin")
    # Legacy fields. An automatic scheduling default is never a personal RSVP.
    response = Column(String(16))
    response_source = Column(String(16))
    responded_at = Column(DateTime)
    revision = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    __table_args__ = (
        CheckConstraint(
            "(service_series_id IS NOT NULL AND service_original_date IS NOT NULL AND duty_date IS NULL) OR "
            "(service_series_id IS NULL AND service_original_date IS NULL AND duty_date IS NOT NULL)",
            name="ck_duty_schedule",
        ),
        CheckConstraint(
            "(person_id IS NOT NULL AND group_id IS NULL) OR (person_id IS NULL AND group_id IS NOT NULL)",
            name="ck_duty_assignee",
        ),
        CheckConstraint("state IN ('draft', 'published', 'cancelled')", name="ck_duty_state"),
        CheckConstraint("response IS NULL OR response IN ('accepted', 'declined', 'withdrawn')", name="ck_duty_response"),
        CheckConstraint("response_source IS NULL OR response_source IN ('automatic', 'assignee')", name="ck_duty_response_source"),
        Index("ux_service_leader_duty", "service_series_id", "service_original_date", "state", unique=True,
              postgresql_where=(purpose == "service_leader") & (state != "cancelled"),
              sqlite_where=(purpose == "service_leader") & (state != "cancelled")),
        Index("ix_ministry_duty_service", "service_series_id", "service_original_date", "state"),
        Index("ix_ministry_duty_department", "department_id", "duty_date", "service_original_date"),
    )


class DutyReply(Base):
    """One invitation and answer per person, including individual team members."""
    __tablename__ = "ministry_duty_replies"
    assignment_id = Column(Integer, ForeignKey("ministry_duty_assignments.id", ondelete="CASCADE"), primary_key=True)
    person_id = Column(Integer, ForeignKey("people.id", ondelete="CASCADE"), primary_key=True)
    response = Column(String(16))
    responded_at = Column(DateTime)
    delivery = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt = Column(DateTime)
    token_hash = Column(String(64), unique=True)
    destination_hash = Column(String(64))
    __table_args__ = (
        CheckConstraint("response IS NULL OR response IN ('accepted', 'tentative', 'declined')",
                        name="ck_duty_reply_choice"),
        Index("ix_duty_reply_due", "delivery", "next_attempt"),
    )


class RosterPreferences(Base):
    __tablename__ = "roster_preferences"
    ministry_id = Column(Integer, ForeignKey("ministries.id"), primary_key=True)
    revision = Column(Integer, nullable=False)
    settings = Column(String, nullable=False)


class TeamLineup(Base):
    __tablename__ = "team_lineups"
    assignment_id = Column(Integer, ForeignKey("ministry_duty_assignments.id", ondelete="CASCADE"), primary_key=True)
    draft = Column(String)
    published = Column(String)


class RosterAbsence(Base):
    __tablename__ = "roster_absences"
    id = Column(Integer, primary_key=True)
    person_id = Column(Integer, ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True)
    start = Column(DateTime, nullable=False)
    finish = Column(DateTime, nullable=False)
