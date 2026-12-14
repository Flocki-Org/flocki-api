"""Ministry schedules are independent of service plan creation."""
from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, String, Time, func

from src.app.database import Base


class DutyAssignment(Base):
    __tablename__ = "ministry_duty_assignments"
    id = Column(Integer, primary_key=True)
    department_id = Column(Integer, ForeignKey("departments.id"), nullable=False)
    service_series_id = Column(Integer, ForeignKey("event_series.id", ondelete="CASCADE"))
    service_original_date = Column(Date)
    duty_date = Column(Date)
    start_time = Column(Time)
    label = Column(String(120), nullable=False)
    plan_item_kind = Column(String(24))
    person_id = Column(Integer, ForeignKey("people.id"))
    group_id = Column(Integer, ForeignKey("groups.id"))
    state = Column(String(16), nullable=False, default="draft")
    # A published assignment is not evidence of a personal RSVP.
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
        Index("ix_ministry_duty_service", "service_series_id", "service_original_date", "state"),
        Index("ix_ministry_duty_department", "department_id", "duty_date", "service_original_date"),
    )
