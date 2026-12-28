from datetime import datetime

from sqlalchemy import Column, Integer, String, Date, ForeignKey, DateTime, UniqueConstraint
from src.app.database import Base
from sqlalchemy.orm import relationship

class Church(Base):
    __tablename__ = 'church'
    default_locale = Column(String(16), nullable=False, server_default="en", default="en")
    id = Column(Integer, primary_key=True, index=True)
    created = Column(DateTime, nullable=False)
    website = Column(String)
    email = Column(String)
    phone = Column(String)
    logo_image_id = Column(Integer, ForeignKey('media_items.id'))
    address_id = Column(Integer, ForeignKey('addresses.id'))
    name = Column(String)
    description = Column(String)
    logo_image = relationship("MediaItem", backref="church")
    address = relationship("Address", backref="church")
    __table_args__ = (UniqueConstraint("tenant_id", name="ux_church_tenant"),)
