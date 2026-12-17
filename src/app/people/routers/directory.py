from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.access.people_privacy import DirectoryRoute
from src.app.access.service import require_global
from src.app.database import get_db
from src.app.people.models.directory import (
    DEFAULT_COLUMNS,
    DIRECTORY_COLUMNS,
    DirectoryView,
    DirectoryViewInput,
    SavedPeopleView,
)
from src.app.people.routers.catalogue import build_people_filters
from src.app.people.services.directory_export import ExportTooLarge, export_people
from src.app.users.models.database.models import User
from src.app.users.models.login import TokenData
from src.app.users.routers.login import get_current_user

router = APIRouter(prefix="/people/directory", tags=["People"], route_class=DirectoryRoute)
MAX_VIEWS = 50
PRIVATE_HEADERS = {"Cache-Control": "private, no-store"}


def account_id(actor: TokenData = Depends(get_current_user)) -> int:
    if actor.user_id is None:
        raise HTTPException(403, "A signed-in account is required to save People views")
    return actor.user_id


def owned_view(db, user_id, view_id):
    saved = db.query(SavedPeopleView).filter_by(user_id=user_id, id=view_id).one_or_none()
    if saved is None:
        raise HTTPException(404, "People view not found")
    return saved


def write_view(db, saved, payload):
    saved.name = payload.name
    saved.name_key = payload.name.casefold()
    saved.settings = payload.settings.model_dump(mode="json")
    db.add(saved)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "A People view already has that name") from exc
    return saved


@router.get("/views", response_model=list[DirectoryView])
def list_views(user_id: int = Depends(account_id), db: Session = Depends(get_db)):
    return db.query(SavedPeopleView).filter_by(user_id=user_id).order_by(SavedPeopleView.name_key).all()


@router.post("/views", response_model=DirectoryView, status_code=201)
def create_view(payload: DirectoryViewInput, user_id: int = Depends(account_id), db: Session = Depends(get_db)):
    # Serialize create operations for each account on PostgreSQL to enforce the cap.
    db.query(User.id).filter(User.id == user_id).with_for_update().one_or_none()
    if db.query(SavedPeopleView).filter_by(user_id=user_id).count() >= MAX_VIEWS:
        raise HTTPException(409, "Remove a saved People view before creating another")
    return write_view(db, SavedPeopleView(user_id=user_id), payload)


@router.put("/views/{view_id}", response_model=DirectoryView)
def update_view(view_id: int, payload: DirectoryViewInput, user_id: int = Depends(account_id),
                db: Session = Depends(get_db)):
    return write_view(db, owned_view(db, user_id, view_id), payload)


@router.delete("/views/{view_id}", status_code=204)
def delete_view(view_id: int, user_id: int = Depends(account_id), db: Session = Depends(get_db)):
    db.delete(owned_view(db, user_id, view_id))
    db.commit()
    return Response(status_code=204, headers=PRIVATE_HEADERS)


@router.get("/export", response_class=Response)
def download_directory(columns: str | None = Query(default=None, max_length=200),
                       filters=Depends(build_people_filters), db: Session = Depends(get_db),
                       actor: TokenData = Depends(get_current_user)):
    require_global(db, actor.person_id, "people.export", user_id=actor.user_id)
    keys = DEFAULT_COLUMNS if columns is None else tuple(key.strip() for key in columns.split(","))
    if not keys or len(set(keys)) != len(keys) or any(key not in DIRECTORY_COLUMNS for key in keys):
        raise HTTPException(422, "Choose valid People directory columns without duplicates")
    try:
        data = export_people(db, filters, keys)
    except ExportTooLarge as exc:
        raise HTTPException(422, "Too many matching people. Add filters before exporting.") from exc
    return Response(
        content="\ufeff" + data,
        media_type="text/csv",
        headers={**PRIVATE_HEADERS, "Content-Disposition": 'attachment; filename="flocki-people.csv"'},
    )
