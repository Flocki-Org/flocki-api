"""Private preaching material belongs to Flocki’s existing administrator."""
from fastapi import Depends, HTTPException

from src.app.database import get_db
from src.app.users.models.database.models import User
from src.app.users.routers.login import get_current_user


def is_admin(actor):
    return bool(actor and actor.email and actor.email.casefold() == "admin@flocki.org")


def get_sermon_actor(claims=Depends(get_current_user), db=Depends(get_db)):
    user = db.query(User).filter(User.email == claims.username).one_or_none()
    if not user:
        raise HTTPException(status_code=403, detail="Account not available")
    return user


def require_admin(actor=Depends(get_sermon_actor)):
    if not is_admin(actor):
        raise HTTPException(status_code=403, detail="Administrator access required")
    return actor
