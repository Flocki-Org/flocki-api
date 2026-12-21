"""Reusable locations. A member's home is a reference, not a copied address."""
from sqlalchemy import DECIMAL, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, LargeBinary, String, Table, false

from src.app.database import Base


class Venue(Base):
    __tablename__ = "venues"

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    address_source = Column(String(12), nullable=False)
    address = Column(String(500))
    owner_group_id = Column(Integer, ForeignKey("groups.id", ondelete="SET NULL"), index=True)
    has_image = Column(Boolean, nullable=False, default=False, server_default=false())
    person_id = Column(Integer, ForeignKey("people.id", ondelete="SET NULL"), index=True)
    # Only a manual venue stores its own point. Church and home venues use their address rows.
    latitude = Column(DECIMAL(10, 8))
    longitude = Column(DECIMAL(11, 8))
    geocode_status = Column(String(12))
    geocode_attempts = Column(Integer)
    geocode_retry_at = Column(DateTime)

    __table_args__ = (
        CheckConstraint("address_source IN ('church', 'manual', 'person')", name="ck_venue_address_source"),
        CheckConstraint(
            "(address_source = 'manual' AND address IS NOT NULL AND person_id IS NULL) "
            "OR (address_source = 'person' AND address IS NULL) "
            "OR (address_source = 'church' AND address IS NULL AND person_id IS NULL)", name="ck_venue_address_fields"
        ),
    )


group_venues = Table(
    "group_venues", Base.metadata,
    Column("group_id", ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
    Column("venue_id", ForeignKey("venues.id", ondelete="CASCADE"), primary_key=True, index=True),
)

class VenueImage(Base):
    __tablename__ = "venue_images"
    venue_id = Column(Integer, ForeignKey("venues.id", ondelete="CASCADE"), primary_key=True)
    data = Column(LargeBinary, nullable=False)
