"""After-service observations, separate from editable plans and their templates."""
from sqlalchemy import Column, DDL, ForeignKey, Integer, String, event

from src.app.database import Base


class ServiceHandover(Base):
    __tablename__ = "service_handovers"

    occurrence_id = Column(Integer, ForeignKey("event_occurrences.id", ondelete="CASCADE"), primary_key=True)
    # The linked note remains on its original service and is not included in the copied plan.
    source_occurrence_id = Column(Integer, ForeignKey("event_occurrences.id", ondelete="SET NULL"))
    note = Column(String(2000))


# Block direct Data API access, including on Supabase projects with public default grants.
# Flocki's authenticated API uses the server-side database role.
event.listen(
    ServiceHandover.__table__, "after_create",
    DDL("ALTER TABLE service_handovers ENABLE ROW LEVEL SECURITY").execute_if(dialect="postgresql"),
)
