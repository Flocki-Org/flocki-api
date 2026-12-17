from sqlalchemy import Boolean, Column, DDL, ForeignKey, Index, Integer, String, event
from sqlalchemy.orm import relationship

from src.app.database import Base


class Role(Base):
    __tablename__ = "access_roles"

    id = Column(Integer, primary_key=True)
    key = Column(String(80), nullable=False, unique=True)
    name = Column(String(80), nullable=False)
    name_key = Column(String(250), nullable=False, unique=True)
    description = Column(String(500), nullable=False, default="")
    system = Column(Boolean, nullable=False, default=False)
    bootstrap_complete = Column(Boolean, nullable=False, default=False)
    grants = relationship("RoleGrant", cascade="all, delete-orphan", passive_deletes=True, lazy="selectin")


class RoleGrant(Base):
    __tablename__ = "access_role_grants"

    role_id = Column(Integer, ForeignKey("access_roles.id", ondelete="CASCADE"), primary_key=True)
    permission = Column(String(90), primary_key=True)
    scope = Column(String(24), primary_key=True)


class PersonRole(Base):
    __tablename__ = "access_person_roles"

    person_id = Column(Integer, ForeignKey("people.id", ondelete="CASCADE"), primary_key=True)
    role_id = Column(Integer, ForeignKey("access_roles.id", ondelete="CASCADE"), primary_key=True)
    __table_args__ = (Index("ix_access_person_roles_role_id", "role_id"),)


class AccountRole(Base):
    __tablename__ = "access_account_roles"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role_id = Column(Integer, ForeignKey("access_roles.id", ondelete="CASCADE"), primary_key=True)
    __table_args__ = (Index("ix_access_account_roles_role_id", "role_id"),)


class GroupAccessRole(Base):
    __tablename__ = "access_group_roles"
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    role_id = Column(Integer, ForeignKey("access_roles.id"), primary_key=True, index=True)


for model in (GroupAccessRole, Role, RoleGrant, PersonRole, AccountRole):
    table = model.__table__
    # Default grants on a Supabase project must not expose the access-control tables.
    event.listen(table, "after_create", DDL(f"ALTER TABLE {table.name} ENABLE ROW LEVEL SECURITY").execute_if(dialect="postgresql"))
    event.listen(table, "after_create", DDL(f"REVOKE ALL ON TABLE {table.name} FROM PUBLIC").execute_if(dialect="postgresql"))
