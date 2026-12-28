"""Ministry schedules are independent of service plan creation."""
from sqlalchemy import ForeignKeyConstraint, CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, String, Time, func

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
    note = Column(String(500))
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
    delivery_locale = Column(String(16))
    assignment_id = Column(Integer, ForeignKey("ministry_duty_assignments.id", ondelete="CASCADE"), primary_key=True)
    person_id = Column(Integer, ForeignKey("people.id", ondelete="CASCADE"), primary_key=True)
    response = Column(String(16))
    responded_at = Column(DateTime)
    delivery = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt = Column(DateTime)
    token_hash = Column(String(64), unique=True)
    destination_hash = Column(String(64))
    outcome = Column(String(16))
    last_error = Column(String(180))
    correlation_id = Column(String(32))
    provider_message_id = Column(String(64))
    claim_token = Column(String(32))
    lease_expires_at = Column(DateTime)
    updated_at = Column(DateTime)
    sent_at = Column(DateTime)
    __table_args__ = (
        CheckConstraint("response IS NULL OR response IN ('accepted', 'tentative', 'declined')",
                        name="ck_duty_reply_choice"),
        Index("ix_duty_reply_due", "delivery", "next_attempt"),
        Index("ix_duty_reply_lease", "delivery", "lease_expires_at"),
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


class Position(Base):
    __tablename__ = "roster_positions"
    ministry_id = Column(Integer, ForeignKey("ministries.id"), primary_key=True)
    name = Column(String(64), primary_key=True)
    ordering = Column(Integer, nullable=False)


class Capability(Base):
    __tablename__ = "roster_capabilities"
    ministry_id = Column(Integer, primary_key=True)
    position = Column(String(64), primary_key=True)
    person_id = Column(Integer, ForeignKey("people.id", ondelete="CASCADE"), primary_key=True)
    __table_args__ = (ForeignKeyConstraint(["ministry_id", "position"],
                      ["roster_positions.ministry_id", "roster_positions.name"], ondelete="CASCADE"),)


class DefaultSeat(Base):
    __tablename__ = "roster_defaults"
    ministry_id = Column(Integer, primary_key=True)
    team = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    ordinal = Column(Integer, primary_key=True)
    position = Column(String(64), nullable=False)
    person_id = Column(Integer, ForeignKey("people.id", ondelete="SET NULL"))
    __table_args__ = (ForeignKeyConstraint(["ministry_id", "position"],
                      ["roster_positions.ministry_id", "roster_positions.name"], ondelete="CASCADE"),)


class RosterOmission(Base):
    """Only an explicit decision for one occurrence, keyed by its stable original date."""
    __tablename__ = "roster_omissions"
    ministry_id = Column(Integer, ForeignKey("ministries.id", ondelete="CASCADE"), primary_key=True)
    series = Column(Integer, ForeignKey("event_series.id", ondelete="CASCADE"), primary_key=True)
    day = Column(Date, primary_key=True)


class LineupSeat(Base):
    __tablename__ = "roster_seats"
    parent = Column(Integer, ForeignKey("team_lineups.assignment_id", ondelete="CASCADE"), primary_key=True)
    phase = Column(String(10), primary_key=True)
    ordinal = Column(Integer, primary_key=True)
    slot = Column(Integer, nullable=False)
    team = Column(Integer, ForeignKey("groups.id"), nullable=False)
    position = Column(String(64), nullable=False)
    person_id = Column(Integer, ForeignKey("people.id", ondelete="SET NULL"), index=True)
    assignment = Column(Integer, ForeignKey("ministry_duty_assignments.id", ondelete="SET NULL"), unique=True)


class RosterHistory(Base):
    __tablename__ = "roster_history"
    id = Column(Integer, primary_key=True)
    ministry_id = Column(Integer, ForeignKey("ministries.id"), nullable=False, index=True)
    duty_id = Column(Integer, ForeignKey("ministry_duty_assignments.id", ondelete="SET NULL"))
    series = Column(Integer)
    day = Column(Date)
    actor_id = Column(Integer)
    person_id = Column(Integer)
    label = Column(String(120))
    action = Column(String(80), nullable=False)
    created = Column(DateTime, nullable=False, server_default=func.now())
