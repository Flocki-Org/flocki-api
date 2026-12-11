"""Shared authenticated actor and role-backed sermon access."""

from fastapi import Depends, HTTPException
from sqlalchemy.orm import object_session

from src.app.database import get_db
from src.app.users.models.database.models import User
from src.app.users.routers.login import get_current_user


def is_admin(actor):
    from src.app.access.service import is_superadmin

    if actor is None or not isinstance(actor, User):
        return False
    db = object_session(actor)
    return db is not None and is_superadmin(db, actor.person_id)


def get_sermon_actor(claims=Depends(get_current_user), db=Depends(get_db)):
    account_id = getattr(claims, "user_id", None) or getattr(claims, "id", None)
    user = db.get(User, account_id) if account_id is not None else None
    if not user:
        raise HTTPException(status_code=401, detail="Account not available")
    return user


def require_admin(actor=Depends(get_sermon_actor)):
    if not is_admin(actor):
        raise HTTPException(status_code=403, detail="Administrator access required")
    return actor
