from sqlalchemy import Column, ForeignKey, Integer

from src.app.database import Base
from src.app.database_types import portable_json
from src.app.users.models.database.models import User  # noqa: F401


class NavigationPreference(Base):
    __tablename__ = "navigation_preferences"
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    sections = Column(portable_json(), nullable=False)
