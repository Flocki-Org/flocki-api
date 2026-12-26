from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, Index, Integer, String, Text, false

from src.app.database import Base
from src.app.notifications.models import now


class TaskColumn(Base):
    __tablename__ = "ministry_task_columns"
    id = Column(Integer, primary_key=True)
    ministry_id = Column(Integer, ForeignKey("ministries.id"), nullable=False)
    name = Column(String(80), nullable=False)
    marks_completed = Column(Boolean, nullable=False, default=False, server_default=false())
    position = Column(Integer, nullable=False)
    __table_args__ = (Index("ix_ministry_task_columns_ministry", "ministry_id", "position", "id"),)


class TaskCard(Base):
    __tablename__ = "ministry_tasks"
    id = Column(Integer, primary_key=True)
    ministry_id = Column(Integer, ForeignKey("ministries.id"), nullable=False)
    column_id = Column(Integer, ForeignKey("ministry_task_columns.id"), nullable=False)
    title = Column(String(160), nullable=False)
    description = Column(Text)
    assignee_person_id = Column(Integer, ForeignKey("people.id"))
    due_on = Column(Date)
    position = Column(Integer, nullable=False, default=0)
    version = Column(Integer, nullable=False, default=1)
    created_by = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=now, nullable=False)
    # Legacy rows remain unknown until the next genuine movement.
    column_entered_at = Column(DateTime)
    updated_at = Column(DateTime, default=now, onupdate=now, nullable=False)
    __table_args__ = (Index("ix_ministry_tasks_board", "ministry_id", "column_id", "position", "id"),)


class TaskComment(Base):
    __tablename__ = "ministry_task_comments"
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("ministry_tasks.id"), nullable=False)
    actor = Column(Integer, nullable=False)
    author = Column(String, nullable=False)
    body = Column(String(4000), nullable=False)
    at = Column(DateTime, default=now, nullable=False)
    __table_args__ = (Index("ix_ministry_task_comments_task", "task_id", "id"),)
