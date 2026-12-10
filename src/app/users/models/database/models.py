from sqlalchemy import Column, DateTime, Integer, String, UniqueConstraint, ForeignKey
from sqlalchemy.orm import relationship

from src.app.database import Base

class User(Base):
    __tablename__ = 'users'
    id = Column(Integer, primary_key=True, index=True)
    first_name = Column(String)
    last_name = Column(String)
    email = Column(String)
    mobile_number = Column(String)
    password = Column(String)
    person_id = Column(Integer, ForeignKey('people.id'))
    __table_args__ = (UniqueConstraint('email', name='users_uc'), UniqueConstraint('person_id', name='person_id_uc'))


class BrowserSession(Base):
    __tablename__ = "browser_sessions"

    token_hash = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    password_hash_digest = Column(String(64), nullable=False)
    expires_at = Column(DateTime, nullable=False)
