from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String

from src.app.database import Base


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Subscription(Base):
    __tablename__ = "notification_subscriptions"
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    section = Column(String(32), primary_key=True)
    __table_args__ = (Index("ix_notification_subscriptions_section", "section"),)


class Watch(Base):
    __tablename__ = "notification_watches"
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    occurrence_id = Column(Integer, ForeignKey("event_occurrences.id", ondelete="CASCADE"), primary_key=True)
    __table_args__ = (Index("ix_notification_watches_occurrence", "occurrence_id"),)


class Notice(Base):
    __tablename__ = "notification_inbox"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    section = Column(String(32), nullable=False)
    kind = Column(String(48), nullable=False)
    target_id = Column(Integer, nullable=False)
    target_type = Column(String(32), nullable=False)
    created_at = Column(DateTime, default=now, nullable=False)
    read_at = Column(DateTime)
    __table_args__ = (
        Index("ix_notification_inbox_user_id", "user_id", "id"),
        Index("ix_notification_inbox_user_read", "user_id", "read_at"),
    )
