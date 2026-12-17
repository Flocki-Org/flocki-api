from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from src.app.database import Base
from src.app.access import service as access
from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User


def test_group_access_is_live_and_preserves_direct_roles():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Person(id=1), Person(id=2), Group(id=1, name="Elders"),
                    Role(id=1, key="superadmin", name="Admin", name_key="admin"),
                    Role(id=2, key="elder", name="Elder", name_key="elder",
                         grants=[RoleGrant(permission="groups.assign_leaders", scope="global")]),
                    Role(id=3, key="member", name="Member", name_key="member",
                         grants=[RoleGrant(permission="people.view", scope="global")])])
        db.flush()
        db.add_all([User(id=1, person_id=1), User(id=2, person_id=2),
                    PersonRole(person_id=1, role_id=1), PersonRole(person_id=2, role_id=3)])
        db.commit()
        actor = SimpleNamespace(person_id=1, user_id=1)
        with pytest.raises(HTTPException):
            access.assign_group_access(db, actor, 1, [1])
        access.assign_group_access(db, actor, 1, [2])
        db.info["notification_actor"] = 2
        db.add(GroupMembership(group_id=1, person_id=2))
        with pytest.raises(HTTPException):
            db.flush()
        db.rollback()
        db.info["notification_actor"] = 1
        member = GroupMembership(group_id=1, person_id=2)
        db.add(member)
        db.commit()
        assert access.get_person_access(db, 2).role_ids == [3]
        assert {r.key for r in access.load_roles(db, 2)} == {"member", "elder"}
        assert access.scopes_for(db, 2, "groups.assign_leaders") == {"global"}
        member.status = "inactive"
        db.commit()
        assert not access.scopes_for(db, 2, "groups.assign_leaders")
        assert access.scopes_for(db, 2, "people.view") == {"global"}
        member.status = "active"
        db.commit()
        db.delete(member)
        db.commit()
        assert [r.key for r in access.load_roles(db, 2)] == ["member"]
