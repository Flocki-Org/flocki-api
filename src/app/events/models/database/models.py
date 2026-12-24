from datetime import UTC, datetime

from sqlalchemy import DDL, Boolean, CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, JSON, String, Text, Time, event
from sqlalchemy import false
from sqlalchemy.orm import relationship

from src.app.database import Base
from src.app.groups.models.database.models import Group  # noqa: F401
from src.app.media.models.database.models import MediaItem  # noqa: F401
from src.app.people.models.database.models import Address, Person  # noqa: F401
from src.app.sermons.models import Sermon  # noqa: F401
from src.app.worship.models.database.models import Song  # noqa: F401


def _naive_utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


class EventType(Base):
    __tablename__ = "event_types"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    description = Column(Text)
    colour = Column(String)
    has_order_of_service = Column(Boolean, nullable=False, default=False)
    tracks_attendance = Column(Boolean, nullable=False, default=False)
    # "church" uses the church address by default; "address" asks for a full address record.
    default_location = Column(String, nullable=False, default="address")
    display_order = Column(Integer, nullable=False, default=0)
    active = Column(Boolean, nullable=False, default=True)
    # Set only for types Flocki preloaded, so default ministry links survive a rename.
    seed_key = Column(String(40))
    created_at = Column(DateTime, default=_naive_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_naive_utcnow, onupdate=_naive_utcnow, nullable=False)
    __table_args__ = (
        Index("ux_event_types_name", "tenant_id", "name", unique=True),
        Index("ux_event_types_seed_key", "tenant_id", "seed_key", unique=True),
    )


class EventTypeMinistry(Base):
    """An event series belongs to every ministry its event type is linked to."""

    __tablename__ = "event_type_ministries"
    event_type_id = Column(Integer, ForeignKey("event_types.id", ondelete="CASCADE"), primary_key=True)
    department_id = Column(Integer, ForeignKey("ministries.id", ondelete="CASCADE"), primary_key=True)
    __table_args__ = (Index("ix_event_type_ministries_ministry", "department_id"),)


class AttendanceChange(Base):
    __tablename__ = "attendance_changes"
    id = Column(Integer, primary_key=True)
    occurrence_id = Column(Integer, ForeignKey("event_occurrences.id"), nullable=False, index=True)
    actor_id = Column(Integer, nullable=False)
    changed = Column(DateTime, default=_naive_utcnow)
    snapshot = Column(JSON, nullable=False)


class AttendanceVisitor(Base):
    __tablename__ = "attendance_visitors"
    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("groups.id"), index=True)
    origin = Column(Integer, ForeignKey("event_occurrences.id"), nullable=False)
    name = Column(String, nullable=False)
    person_id = Column(Integer, ForeignKey("people.id"))


class EventSeries(Base):
    attendance_mode = Column(String)
    """The definition of an event. A once-off event is a series without a frequency."""

    __tablename__ = "event_series"
    id = Column(Integer, primary_key=True)
    event_type_id = Column(Integer, ForeignKey("event_types.id"), nullable=False)
    group_id = Column(Integer, ForeignKey("groups.id"))
    title = Column(String, nullable=False)
    description = Column(Text)
    image_id = Column(Integer, ForeignKey("media_items.id"))
    use_church_address = Column(Boolean, nullable=False, default=False)
    address_id = Column(Integer, ForeignKey("addresses.id"))
    venue = Column(String)
    venue_id = Column(Integer, ForeignKey("venues.id"), index=True)
    venue_builtin = Column(String(12))
    rotation_changes = Column(JSON)
    venue_mode = Column(String(8), nullable=False, default="fixed", server_default="fixed")
    online_url = Column(String)
    # Church-local wall-clock times, so 09:00 stays 09:00 across daylight-saving changes.
    start_date = Column(Date, nullable=False)
    start_time = Column(Time)
    end_time = Column(Time)
    all_day = Column(Boolean, nullable=False, default=False)
    website_public = Column(Boolean, nullable=False, default=False, server_default=false())
    website_immediate = Column(Boolean, nullable=False, default=False, server_default=false())
    website_details = Column(Text)
    frequency = Column(String)
    interval = Column(Integer, nullable=False, default=1)
    by_weekday = Column(String)
    by_set_pos = Column(String)
    until = Column(Date)
    status = Column(String, nullable=False, default="active")
    archived_at = Column(DateTime)
    created_by_user_id = Column(Integer)
    created_at = Column(DateTime, default=_naive_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_naive_utcnow, onupdate=_naive_utcnow, nullable=False)
    event_type = relationship("EventType")
    group = relationship("Group")
    image = relationship("MediaItem", foreign_keys=[image_id])
    address = relationship("Address", foreign_keys=[address_id])
    occurrences = relationship("EventOccurrence", back_populates="series", cascade="all, delete-orphan")
    template_items = relationship(
        "ServicePlanItem",
        primaryjoin="and_(EventSeries.id == ServicePlanItem.series_id, ServicePlanItem.occurrence_id.is_(None))",
        order_by="ServicePlanItem.position",
        viewonly=True,
    )
    __table_args__ = (
        CheckConstraint("venue_mode IN ('fixed', 'rotating')", name="ck_event_series_venue_mode"),
        Index("ix_event_series_type", "event_type_id"),
        Index("ix_event_series_group", "group_id"),
        Index("ix_event_series_status", "status"),
        Index("ix_event_series_dates", "start_date", "until"),
    )


class EventOccurrence(Base):
    attendance_mode = Column(String)
    attendance_data = Column(JSON)
    attendance_helpers = Column(JSON)
    attendance_group = Column(Integer)
    attendance_version = Column(Integer)
    """A saved date of a series. Only created once a date has something of its own."""

    __tablename__ = "event_occurrences"
    notification_final_digest = Column(String(64))
    id = Column(Integer, primary_key=True)
    series_id = Column(Integer, ForeignKey("event_series.id"), nullable=False)
    original_date = Column(Date, nullable=False)
    title = Column(String)
    description = Column(Text)
    image_id = Column(Integer, ForeignKey("media_items.id"))
    moved_to_date = Column(Date)
    start_time = Column(Time)
    end_time = Column(Time)
    location_override = Column(Boolean, nullable=False, default=False)
    use_church_address = Column(Boolean)
    address_id = Column(Integer, ForeignKey("addresses.id"))
    venue = Column(String)
    venue_id = Column(Integer, ForeignKey("venues.id"), index=True)
    venue_builtin = Column(String(12))
    online_url = Column(String)
    status = Column(String, nullable=False, default="scheduled")
    cancel_reason = Column(Text)
    plan_status = Column(String, nullable=False, default="draft")
    plan_initialised = Column(Boolean, nullable=False, default=False)
    service_theme = Column(String(120))
    worship_team_group_id = Column(Integer, ForeignKey("groups.id", ondelete="SET NULL"))
    service_leader_id = Column(Integer, ForeignKey("people.id", ondelete="SET NULL"))
    service_leader_slot_id = Column(Integer)
    final_leader_id = Column(Integer)
    leader_review = Column(Boolean, default=False)
    created_at = Column(DateTime, default=_naive_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_naive_utcnow, onupdate=_naive_utcnow, nullable=False)
    series = relationship("EventSeries", back_populates="occurrences")
    image = relationship("MediaItem", foreign_keys=[image_id])
    address = relationship("Address", foreign_keys=[address_id])
    plan_items = relationship(
        "ServicePlanItem",
        back_populates="occurrence",
        order_by="ServicePlanItem.position",
        cascade="all, delete-orphan",
    )
    __table_args__ = (
        Index("ux_event_occurrence_series_date", "series_id", "original_date", unique=True),
        Index("ix_event_occurrence_moved", "moved_to_date"),
        Index("ix_event_occurrence_status", "status"),
    )



class CoverageRequest(Base):
    __tablename__ = "roster_coverage_requests"
    id = Column(Integer, primary_key=True)
    occurrence_id = Column(Integer, ForeignKey("event_occurrences.id", ondelete="CASCADE"), nullable=False)
    department_id = Column(Integer, ForeignKey("ministries.id", ondelete="CASCADE"), nullable=False)
    requester_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=_naive_utcnow, nullable=False)
    __table_args__ = (Index("ux_roster_coverage_occurrence_ministry", "occurrence_id", "department_id", unique=True),)


class MinistryRosterSettings(Base):
    """A designated ordinary group for each ministry roster."""

    __tablename__ = "ministry_roster_settings"
    purpose = Column(String, primary_key=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False)

class ServicePlanItem(Base):
    """An order-of-service line. Belongs to a series template or to one occurrence, never both."""

    __tablename__ = "service_plan_items"
    id = Column(Integer, primary_key=True)
    series_id = Column(Integer, ForeignKey("event_series.id"))
    occurrence_id = Column(Integer, ForeignKey("event_occurrences.id"))
    position = Column(Integer, nullable=False, default=0)
    item_type = Column(String, nullable=False)
    title = Column(String)
    song_id = Column(Integer, ForeignKey("songs.id"))
    song_key = Column(String)
    scripture_reference = Column(String)
    person_id = Column(Integer, ForeignKey("people.id"))
    person_name = Column(String)
    duration_minutes = Column(Integer)
    notes = Column(Text)
    leader_cue = Column(String(300))
    section_id = Column(String(80))
    section_title = Column(String(80))
    timing_key = Column(String(80))
    during_item_key = Column(String(80))
    roster_assignment_id = Column(Integer, ForeignKey("ministry_duty_assignments.id", ondelete="SET NULL"))
    assignment_response = relationship(
        "ServiceItemAssignmentResponse", uselist=False, cascade="all, delete-orphan", passive_deletes=True,
    )
    created_at = Column(DateTime, default=_naive_utcnow, nullable=False)
    updated_at = Column(DateTime, default=_naive_utcnow, onupdate=_naive_utcnow, nullable=False)
    occurrence = relationship("EventOccurrence", back_populates="plan_items")
    sermon_id = Column(Integer, ForeignKey("sermons.id", ondelete="SET NULL"))
    sermon = relationship("Sermon")
    song = relationship("Song")
    person = relationship("Person")
    assigned_group_id = Column(Integer, ForeignKey("groups.id", ondelete="SET NULL"))
    assigned_group = relationship("Group")
    skip_worship_team_default = Column(Boolean, default=False)
    skip_leader_default = Column(Boolean, default=False)
    __table_args__ = (
        Index("ix_service_plan_items_series", "series_id"),
        Index("ix_service_plan_items_occurrence", "occurrence_id"),
        Index("ix_service_plan_items_song", "song_id"),
        Index("ix_service_plan_items_assigned_group", "assigned_group_id"),
        Index("ux_service_plan_items_sermon", "sermon_id", unique=True),
    )


class ServiceItemAssignmentResponse(Base):
    """Manually recorded planning response. Not viewer, account, or activity history."""

    __tablename__ = "service_item_assignment_responses"
    item_id = Column(Integer, ForeignKey("service_plan_items.id", ondelete="CASCADE"), primary_key=True)
    response = Column(JSON, nullable=False)


# Do not expose notes or responses through clients with only Supabase Data API roles.
event.listen(
    ServiceItemAssignmentResponse.__table__, "after_create",
    DDL("ALTER TABLE service_item_assignment_responses ENABLE ROW LEVEL SECURITY").execute_if(dialect="postgresql"),
)


class NamedServiceTemplate(Base):
    __tablename__ = "named_service_templates"

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    name_key = Column(String(360), nullable=False)
    items = Column(JSON, nullable=False)
    __table_args__ = (Index("named_service_templates_name_key_key", "tenant_id", "name_key", unique=True),)
