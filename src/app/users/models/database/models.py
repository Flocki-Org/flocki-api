from sqlalchemy import Boolean, Column, DDL, DateTime, Integer, LargeBinary, String, UniqueConstraint, ForeignKey, event, true
from sqlalchemy.orm import relationship

from src.app.database import Base

class User(Base):
    __tablename__ = 'users'
    ui_locale = Column(String(16))
    id = Column(Integer, primary_key=True, index=True)
    first_name = Column(String)
    last_name = Column(String)
    email = Column(String)
    mobile_number = Column(String)
    password = Column(String)
    enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    person_id = Column(Integer, ForeignKey('people.id'))
    __table_args__ = (UniqueConstraint('tenant_id', 'email', name='users_uc'), UniqueConstraint('tenant_id', 'person_id', name='person_id_uc'))


class BrowserSession(Base):
    __tablename__ = "browser_sessions"

    token_hash = Column(String(64), primary_key=True)
    session_id = Column(String(36), nullable=False, unique=True)
    previous_token_hash = Column(String(64), nullable=True, unique=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    password_hash_digest = Column(String(64), nullable=False)
    expires_at = Column(DateTime, nullable=False)


class AccountLink(Base):
    __tablename__ = "account_links"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(12), nullable=False)
    issued_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime)
    cancelled_at = Column(DateTime)


class ProfileAvatar(Base):
    __tablename__ = "user_profile_avatars"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    version = Column(String(32), nullable=False)
    jpeg = Column(LargeBinary, nullable=False)


for table in (User.__table__, BrowserSession.__table__, AccountLink.__table__, ProfileAvatar.__table__):
    event.listen(table, "after_create", DDL(f"ALTER TABLE {table.name} ENABLE ROW LEVEL SECURITY").execute_if(dialect="postgresql"))
