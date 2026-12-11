"""Limited reference data for planners, without granting directory access."""
from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from src.app.audit.models.database.models import AuditLog
from src.app.database import get_db
from src.app.groups.models.database.models import Group
from src.app.people.models.database.models import Person

router = APIRouter(tags=["Access reference data"])


@router.get("/access/assignment-people")
def people_lookup(response: Response, full_name: str = Query(min_length=2, max_length=80), db: Session = Depends(get_db)):
    term = full_name.strip()
    if len(term) < 2:
        return {"items": []}
    fields = (Person.first_name, Person.last_name, Person.preferred_name)
    query = select(Person.id, *fields).where(Person.archived_at.is_(None))
    for token in term.split()[:5]:
        query = query.where(or_(*(func.lower(func.coalesce(field, "")).contains(token.casefold(), autoescape=True) for field in fields)))
    response.headers["Cache-Control"] = "private, no-store"
    rows = db.execute(query.order_by(Person.last_name, Person.first_name, Person.id).limit(8))
    return {"items": [dict(row._mapping) for row in rows]}


@router.get("/access/assignment-groups")
def groups_lookup(response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    query = select(Group.id, Group.name).where(Group.archived_at.is_(None), Group.status == "active").order_by(Group.name, Group.id).limit(300)
    return {"items": [dict(row._mapping) for row in db.execute(query)]}


@router.get("/access/audit")
def access_audit(response: Response, limit: int = Query(50, ge=1, le=100), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    rows = db.scalars(select(AuditLog).where(AuditLog.entity_type.in_(("access_role", "person_roles", "access_account", "access_invite", "user_account", "person_access")))
                      .order_by(AuditLog.id.desc()).limit(limit)).all()
    return [{"id": row.id, "entity_type": row.entity_type, "entity_id": row.entity_id, "action": row.action,
             "actor_user_id": row.actor_user_id, "summary": row.summary, "created_at": row.created_at} for row in rows]
