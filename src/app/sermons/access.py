"""Use account identities, not a free-text preacher name, for private content."""
import os

from fastapi import Depends, HTTPException

from src.app.database import get_db
from src.app.users.models.database.models import User
from src.app.users.routers.login import get_current_user


def is_admin(actor):
    configured = {part.strip().casefold() for part in os.getenv("FLOCKI_SERMON_ADMIN_EMAILS", "admin@flocki.org").split(",") if part.strip()}
    return bool(actor and actor.email and actor.email.casefold() in configured)


def get_sermon_actor(claims=Depends(get_current_user), db=Depends(get_db)):
    user = db.query(User).filter(User.email == claims.username).one_or_none()
    if not user:
        raise HTTPException(status_code=403, detail="Account not available")
    return user


def require_admin(actor=Depends(get_sermon_actor)):
    if not is_admin(actor):
        raise HTTPException(status_code=403, detail="Administrator access required")
    return actor


def manuscripts_enabled():
    # Deployments must first review account credentials and designated admins.
    return os.getenv("FLOCKI_SERMON_MANUSCRIPTS_ENABLED", "").casefold() == "true"


def can_read_private(actor, sermon, leader_id):
    person_id = actor.person_id
    return manuscripts_enabled() and (is_admin(actor) or
        (person_id is not None and person_id in (sermon.preacher_id, leader_id)))


def can_write_private(actor, sermon):
    return manuscripts_enabled() and (is_admin(actor) or
        (actor.person_id is not None and actor.person_id == sermon.preacher_id))
