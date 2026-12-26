from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, false
from src.app.database import Base
from src.app.database_types import portable_json
from src.app.notifications.models import now


class ReportDefinition(Base):
    __tablename__ = "report_definitions"
    id = Column(Integer, primary_key=True)
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(120), nullable=False)
    description = Column(String(500), nullable=False, default="")
    definition = Column(portable_json(), nullable=False)
    revision = Column(Integer, nullable=False, default=1)
    favourite = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=now)
    updated_at = Column(DateTime, nullable=False, default=now, onupdate=now)
    __table_args__ = (Index("ix_reports_owner_updated", "tenant_id", "owner_user_id", "updated_at"),)


class AttendanceMeeting(Base):
    __tablename__ = "report_attendance_meetings"
    id = Column(Integer, primary_key=True)
    occurrence_id = Column(Integer, ForeignKey("event_occurrences.id", ondelete="CASCADE"), nullable=False)
    source_version = Column(Integer, nullable=False)
    projection_revision = Column(Integer, nullable=False, default=1, server_default="1")
    valid = Column(Boolean, nullable=False)
    published = Column(Boolean, nullable=False)
    named_usable = Column(Boolean, nullable=False, default=False)
    mode = Column(String(20))
    named_present = Column(Integer)
    named_absent = Column(Integer)
    apologies = Column(Integer)
    anonymous = Column(Integer)
    first_time_guests = Column(Integer)
    known_minimum = Column(Integer)
    room_count = Column(Integer)
    __table_args__ = (Index("ux_report_meeting_occurrence", "tenant_id", "occurrence_id", unique=True),)


class AttendanceMark(Base):
    __tablename__ = "report_attendance_marks"
    id = Column(Integer, primary_key=True)
    meeting_id = Column(Integer, ForeignKey("report_attendance_meetings.id", ondelete="CASCADE"), nullable=False)
    person_id = Column(Integer, ForeignKey("people.id", ondelete="CASCADE"))
    visitor_id = Column(Integer, ForeignKey("attendance_visitors.id", ondelete="CASCADE"))
    mark = Column(Integer, nullable=False)
    expected = Column(Boolean, nullable=False)
    first_visit = Column(Boolean, nullable=False, default=False, server_default=false())
    __table_args__ = (
        Index("ix_report_mark_person", "tenant_id", "person_id", "meeting_id"),
        Index("ix_report_mark_visitor", "tenant_id", "visitor_id", "meeting_id"),
        Index("ix_report_mark_meeting", "tenant_id", "meeting_id"),
    )
