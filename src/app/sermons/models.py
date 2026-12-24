from sqlalchemy import Column, ForeignKey, Index, Integer, LargeBinary, String, Text
from sqlalchemy.orm import deferred, relationship

from src.app.database import Base


class SermonSeries(Base):
    __tablename__ = "sermon_series"
    id = Column(Integer, primary_key=True)
    name = Column(String(160), nullable=False)
    name_key = Column(Text, nullable=False)
    bible_book = Column(String(80))
    description = Column(Text)
    __table_args__ = (Index("sermon_series_name_key_key", "tenant_id", "name_key", unique=True),)


class Sermon(Base):
    __tablename__ = "sermons"
    id = Column(Integer, primary_key=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    title = Column(Text)
    passage = Column(Text)
    preacher_id = Column(Integer, ForeignKey("people.id", ondelete="SET NULL"))
    preacher_name = Column(Text)
    series_id = Column(Integer, ForeignKey("sermon_series.id", ondelete="SET NULL"), index=True)
    service_notes = Column(Text)
    summary = Column(Text)
    manuscript = deferred(Column(Text))
    outline = deferred(Column(Text))
    youtube_url = Column(String(500))
    image = deferred(Column(LargeBinary))
    image_present = Column(Integer, nullable=False, default=0, server_default="0")
    share_ready = Column(Integer, nullable=False, default=0, server_default="0")
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    # Used only to pair existing service rows with the canonical sermon at migration.
    legacy_plan_item_id = Column(Integer, unique=True)
    series = relationship("SermonSeries")
    preacher = relationship("Person")
