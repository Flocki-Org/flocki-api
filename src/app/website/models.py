"""One site per church schema. Each publication is an immutable document."""

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String, UniqueConstraint

from src.app.database import Base


class Website(Base):
    __tablename__ = "church_website"
    id = Column(Integer, primary_key=True)
    revision = Column(Integer, nullable=False)
    draft = Column(JSON, nullable=False)
    live = Column(Integer, ForeignKey("website_publications.id"))
    __table_args__ = (UniqueConstraint("tenant_id", name="ux_church_website_tenant"),)


class Publication(Base):
    __tablename__ = "website_publications"
    id = Column(Integer, primary_key=True)
    created = Column(DateTime, nullable=False)
    content = Column(JSON, nullable=False)


class WebsiteImage(Base):
    __tablename__ = "website_images"
    id = Column(Integer, ForeignKey("media_items.id"), primary_key=True)
    name = Column(String(150), nullable=False)
