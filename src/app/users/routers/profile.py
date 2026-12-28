"""Self-service account details. Never accepts an account, person, or role ID."""
from io import BytesIO
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.database import get_db
from src.app.i18n import Locale
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import ProfileAvatar, User
from src.app.users.models.login import TokenData
from src.app.users.routers.login import CurrentAccount, auth_me, get_current_user, invalid_credentials
from src.app.users.services.authService import AuthService

router = APIRouter(tags=["My Profile"])
MAX_UPLOAD = 5 * 1024 * 1024
MAX_PIXELS = 20_000_000
PHOTO_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, max_length=32, pattern=r"^[0-9+().\s-]*$")]


class ProfileDetails(BaseModel):
    ui_locale: Locale | None = None
    model_config = ConfigDict(extra="forbid")
    first_name: Name
    last_name: Name
    mobile_number: Phone = ""


def lock_account(db: Session, actor: TokenData) -> User:
    account = db.scalar(select(User).where(User.id == actor.user_id, User.enabled.is_(True)).with_for_update())
    if account is None:
        raise invalid_credentials()
    return account


def prepare_avatar(data: bytes) -> bytes:
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "Choose a photo under 5 MB")
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > MAX_PIXELS:
                raise HTTPException(413, "Choose a photo under 20 megapixels")
            if getattr(image, "is_animated", False):
                raise HTTPException(422, "Choose a still JPEG, PNG or WebP photo")
            # Downscale before converting channels and strip original metadata.
            image.thumbnail((384, 384))
            frame = ImageOps.exif_transpose(image).convert("RGBA")
            canvas = Image.new("RGB", frame.size, "white")
            canvas.paste(frame, mask=frame.getchannel("A"))
            output = BytesIO()
            canvas.save(output, format="JPEG", quality=85, optimize=True)
            return output.getvalue()
    except Image.DecompressionBombError as exc:
        raise HTTPException(413, "Choose a photo under 20 megapixels") from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise HTTPException(422, "Choose a valid JPEG, PNG or WebP photo") from exc


@router.patch("/auth/me/profile", response_model=CurrentAccount)
def update_profile(payload: ProfileDetails, response: Response, actor: TokenData = Depends(get_current_user),
                   auth: AuthService = Depends(AuthService)):
    db = auth.user_DAO.db
    account = lock_account(db, actor)
    old_names = (account.first_name, account.last_name)
    account.first_name, account.last_name = payload.first_name, payload.last_name
    account.mobile_number = payload.mobile_number
    if "ui_locale" in payload.model_fields_set:
        account.ui_locale = payload.ui_locale
    if old_names != (payload.first_name, payload.last_name) and account.person_id is not None:
        person = db.get(Person, account.person_id)
        if person and person.archived_at is None:
            person.first_name, person.last_name = payload.first_name, payload.last_name
    db.commit()
    return auth_me(response, actor, auth)


@router.get("/auth/me/avatar")
def get_avatar(actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    avatar = db.get(ProfileAvatar, actor.user_id)
    if avatar is None:
        raise HTTPException(404, "No profile photo", headers=PHOTO_HEADERS)
    return Response(content=avatar.jpeg, media_type="image/jpeg", headers=PHOTO_HEADERS)


@router.put("/auth/me/avatar", response_model=CurrentAccount)
def set_avatar(file: UploadFile, response: Response, actor: TokenData = Depends(get_current_user),
               auth: AuthService = Depends(AuthService)):
    jpeg = prepare_avatar(file.file.read(MAX_UPLOAD + 1))
    db = auth.user_DAO.db
    account = lock_account(db, actor)
    avatar = db.get(ProfileAvatar, account.id)
    if avatar is None:
        avatar = ProfileAvatar(user_id=account.id)
        db.add(avatar)
    avatar.jpeg = jpeg
    avatar.version = uuid4().hex
    db.commit()
    return auth_me(response, actor, auth)


@router.delete("/auth/me/avatar", response_model=CurrentAccount)
def remove_avatar(response: Response, actor: TokenData = Depends(get_current_user),
                  auth: AuthService = Depends(AuthService)):
    db = auth.user_DAO.db
    account = lock_account(db, actor)
    avatar = db.get(ProfileAvatar, account.id)
    if avatar is not None:
        db.delete(avatar)
    db.commit()
    return auth_me(response, actor, auth)
