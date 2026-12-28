"""Persistent catalogue, event envelopes and notification delivery records."""
from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint

from src.app.database import Base
from src.app.notifications.models import now


class DomainEventType(Base):
    __tablename__ = "domain_event_types"
    key = Column(String(64), primary_key=True)
    label = Column(String(120), nullable=False)
    scope_kind = Column(String(16), nullable=False)


class EmailTemplate(Base):
    __tablename__ = "notification_email_templates"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), nullable=False)
    subject = Column(String(180), nullable=False)
    heading = Column(String(160), nullable=False)
    body = Column(String(6000), nullable=False)
    footer = Column(String(300), nullable=False)
    button = Column(String(60), nullable=False)
    accent = Column(String(7), nullable=False)
    __table_args__ = (Index("notification_email_templates_name_key", "tenant_id", "name", unique=True),)


class Rule(Base):
    __tablename__ = "domain_notification_rules"
    step_id = Column(Integer, index=True)
    column_id = Column(Integer, index=True)
    notify_actor = Column(Boolean, default=True)
    template_id = Column(Integer, ForeignKey("notification_email_templates.id"))
    id = Column(Integer, primary_key=True)
    event_type = Column(String(64), ForeignKey("domain_event_types.key"), nullable=False)
    scope_id = Column(Integer, nullable=True)
    scope_role_id = Column(Integer)
    target_kind = Column(String(32), nullable=False)
    target_id = Column(String(64), nullable=False)
    enabled = Column(Boolean, default=True, nullable=False)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=now, nullable=False)
    updated_at = Column(DateTime, default=now, onupdate=now, nullable=False)
    __table_args__ = (Index("ix_domain_rules_type_enabled", "event_type", "enabled"),)


class DomainEvent(Base):
    __tablename__ = "domain_events"
    id = Column(Integer, primary_key=True)
    event_type = Column(String(64), ForeignKey("domain_event_types.key"), nullable=False)
    entered_step_id = Column(Integer)
    completed_step_id = Column(Integer)
    entered_column_id = Column(Integer)
    left_column_id = Column(Integer)
    entity_id = Column(Integer, nullable=False)
    actor_id = Column(Integer)
    scope_id = Column(Integer)
    scope_role_id = Column(Integer)
    created_at = Column(DateTime, default=now, nullable=False)
    rule_cursor = Column(Integer, default=0, nullable=False)
    audience_rule_id = Column(Integer)
    audience_cursor = Column(Integer)
    dispatched_at = Column(DateTime)
    __table_args__ = (Index("ix_domain_events_pending", "dispatched_at", "id"),)


class Delivery(Base):
    __tablename__ = "domain_notification_deliveries"
    delivery_locale = Column(String(16))
    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, ForeignKey("domain_events.id", ondelete="CASCADE"), nullable=False)
    rule_id = Column(Integer)
    target_kind = Column(String(32), nullable=False)
    target_id = Column(String(64), nullable=False)
    status = Column(String(16), default="pending", nullable=False)
    access_key = Column(String(64))
    next_attempt = Column(DateTime, default=now, nullable=False)
    attempts = Column(Integer, default=0, nullable=False)
    outcome = Column(String(16))
    last_error = Column(String(180))
    correlation_id = Column(String(32))
    provider_message_id = Column(String(64))
    telegram_destination = Column(String(64))
    claim_token = Column(String(32))
    lease_expires_at = Column(DateTime)
    updated_at = Column(DateTime, default=now, onupdate=now)
    sent_at = Column(DateTime)
    __table_args__ = (
        UniqueConstraint("tenant_id", "event_id", "target_kind", "target_id"),
        Index("ix_domain_deliveries_due", "status", "next_attempt", "id"),
        Index("ix_domain_deliveries_lease", "status", "lease_expires_at"),
        Index("ux_domain_deliveries_access_key", "access_key", unique=True),
    )


# Avoid an ambiguous SQLAlchemy class registry alongside Calendar's EventType.
EventType = DomainEventType


class AccessRequest(Base):
    __tablename__ = "domain_notification_access_requests"
    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, ForeignKey("domain_events.id", ondelete="CASCADE"), nullable=False)
    delivery_id = Column(Integer, ForeignKey("domain_notification_deliveries.id", ondelete="CASCADE"),
                         nullable=False)
    requester_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime, default=now, nullable=False)
    __table_args__ = (UniqueConstraint("event_id", "requester_id"),)


class EmailVersion(Base):
    __tablename__ = "notification_email_versions"
    id = Column(Integer, primary_key=True)
    template_id = Column(Integer, ForeignKey("notification_email_templates.id", ondelete="CASCADE"), index=True)
    created_at = Column(DateTime, default=now, nullable=False)
    author = Column(Integer)
    snapshot = Column(JSON, nullable=False)


class EmailCounter(Base):
    __tablename__ = "notification_email_counters"
    key = Column(String(100), primary_key=True)
    count = Column(Integer, nullable=False)


class EmailSuppression(Base):
    __tablename__ = "notification_email_suppressions"
    digest = Column(String(64), primary_key=True)
    reason = Column(String(30), nullable=False)
