from __future__ import annotations

import os
from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from PIL import Image, ImageOps
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.datastructures import Headers

from src.app.access.service import bootstrap_superadmin
from src.app.church.models.church import CreateChurch
from src.app.church.models.database.models import Church
from src.app.database import SessionLocal, get_db
from src.app.departments.ministry_types import BUILTIN_TYPES, custom_key
from src.app.departments.models.database.models import Department
from src.app.events.ministry_links import link_defaults_for_ministry
from src.app.media.models.database.models import MediaItem
from src.app.media.services.mediaService import MediaService
from src.app.people.models.database.models import Address, Person
from src.app.people.models.people import CreateAddress
from src.app.seed import ReferenceSeed
from src.app.tenancy.context import require_tenant, setup_session
from src.app.tenancy.gateway import secrets_match
from src.app.tenancy.models import Tenant
from src.app.tenancy.provisioning import consume, exchange_token, issue_token, require_setup_session
from src.app.tenancy.session import bind_control_session, bind_setup_session
from src.app.users.models.database.models import User
from src.app.users.services.passwordUtil import PasswordUtil

router = APIRouter(tags=["Tenant"])
DB = Depends(get_db)
LOGO_MAX_BYTES = 6 * 1024 * 1024
LOGO_MAX_PIXELS = 24_000_000


class BootstrapView(BaseModel):
    default_locale: str = "en"
    slug: str
    status: str
    name: str | None
    is_demo: bool = False


class IssueTokenInput(BaseModel):
    admin_email: EmailStr


class ExchangeInput(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    email: EmailStr


class ExchangeView(BaseModel):
    setup_session: str
    email: str
    expires_at: str


class SetupAdmin(BaseModel):
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(min_length=1, max_length=80)
    email: EmailStr
    mobile_number: str = Field(min_length=1, max_length=40)
    password: str


class SetupChurch(CreateChurch):
    address: CreateAddress | None = None


class MinistryChoice(BaseModel):
    ministry_key: str | None = None
    name: str | None = None
    custom_type_label: str | None = None


class SetupInput(BaseModel):
    admin: SetupAdmin
    church: SetupChurch
    ministries: list[MinistryChoice] = Field(default_factory=list, max_length=30)


def _password_ok(password: str) -> None:
    encoded = password.encode()
    if len(password) < 12 or len(encoded) > 72:
        raise HTTPException(422, "Password must be at least 12 characters and at most 72 bytes")


def _setup_session_token(authorization: str, header_session: str) -> str:
    scheme, _, token = authorization.partition(" ")
    bearer = token.strip() if scheme.casefold() == "bearer" else ""
    return bearer or header_session.strip()


def _validated_logo(file: UploadFile) -> UploadFile:
    data = file.file.read(LOGO_MAX_BYTES + 1)
    if len(data) > LOGO_MAX_BYTES:
        raise HTTPException(413, "Images must be under 6 MB")
    output = BytesIO()
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > LOGO_MAX_PIXELS:
                raise ValueError()
            image.thumbnail((1920, 1920))
            normal = ImageOps.exif_transpose(image).convert("RGBA")
            normal.info.clear()
            normal.save(output, "WEBP", quality=85)
    except (ValueError, OSError, Image.DecompressionBombError) as error:
        raise HTTPException(422, "Choose a JPEG, PNG or WebP up to 24 megapixels") from error
    output.seek(0)
    return UploadFile(output, filename=uuid4().hex + ".webp", headers=Headers({"content-type": "image/webp"}))


@router.get("/tenant/bootstrap", response_model=BootstrapView, response_model_exclude_defaults=True)
def bootstrap(db: Session = DB):
    tenant = require_tenant()
    church = None if tenant.status == "pending_setup" else db.scalar(select(Church).limit(1))
    name = church.name if church and church.name else tenant.slug
    return BootstrapView(default_locale=church.default_locale if church else "en", slug=tenant.slug, status=tenant.status, name=name, is_demo=tenant.is_demo)


@router.post("/internal/provisioning/tokens")
def create_provisioning_token(
    payload: IssueTokenInput,
    authorization: str = Header(default=""),
):
    expected = os.getenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", "")
    scheme, _, provided = authorization.partition(" ")
    if scheme.casefold() != "bearer" or len(expected) < 32 or not secrets_match(provided.strip(), expected):
        raise HTTPException(403, "Forbidden")
    db = SessionLocal()
    try:
        bind_control_session(db)
        token = issue_token(db, admin_email=str(payload.admin_email))
    finally:
        db.close()
    return {"expires_in_hours": 24, "token": token}


@router.post("/tenant/setup/exchange", response_model=ExchangeView)
def exchange(payload: ExchangeInput):
    db = SessionLocal()
    try:
        bind_control_session(db)
        session, email, expires_at = exchange_token(db, token=payload.token, email=str(payload.email))
    finally:
        db.close()
    return ExchangeView(
        setup_session=session,
        email=email,
        expires_at=expires_at.replace(tzinfo=UTC).isoformat(),
    )


@router.post("/tenant/setup/logo")
def upload_logo(
    email: EmailStr = Form(...),
    file: UploadFile = File(...),
    authorization: str = Header(default=""),
    setup_session_header: str = Header(default="", alias="X-Flocki-Setup-Session"),
    media: MediaService = Depends(MediaService),
):
    control = SessionLocal()
    try:
        bind_control_session(control)
        require_setup_session(control, _setup_session_token(authorization, setup_session_header), str(email))
    finally:
        control.close()
    item = media.upload_image(_validated_logo(file), "logo.webp", "Church logo")
    return {"id": item.id}


@router.post("/tenant/setup/complete", status_code=201)
def complete_setup(
    payload: SetupInput,
    authorization: str = Header(default=""),
    setup_session_header: str = Header(default="", alias="X-Flocki-Setup-Session"),
):
    _password_ok(payload.admin.password)
    tenant = require_tenant()
    session_token = _setup_session_token(authorization, setup_session_header)
    db = SessionLocal()
    try:
        bind_setup_session(db)
        # Serialize activation per tenant, including requests using different setup tokens.
        registry = db.scalar(select(Tenant).where(Tenant.id == tenant.id).with_for_update())
        credential = require_setup_session(db, session_token, str(payload.admin.email))
        if registry is None or registry.status != "pending_setup":
            raise HTTPException(409, "Tenant is not awaiting setup")
        if db.scalar(select(Church.id).limit(1)) is not None or db.scalar(select(User.id).limit(1)) is not None:
            raise HTTPException(409, "Tenant is not awaiting setup")
        logo_id = payload.church.logo_image_id
        if logo_id is not None and db.get(MediaItem, logo_id) is None:
            raise HTTPException(422, "Church logo is not available")
        address_id = payload.church.address_id
        if payload.church.address is not None:
            address_id = _create_address(db, payload.church.address)
        elif address_id is not None and db.get(Address, address_id) is None:
            raise HTTPException(422, "Church address is not available")
        with setup_session():
            passwords = PasswordUtil()
            person = Person(
                first_name=payload.admin.first_name,
                last_name=payload.admin.last_name,
                email=str(payload.admin.email).casefold(),
                mobile_number=payload.admin.mobile_number,
            )
            db.add(person)
            db.flush()
            user = User(
                first_name=payload.admin.first_name,
                last_name=payload.admin.last_name,
                email=str(payload.admin.email).casefold(),
                mobile_number=payload.admin.mobile_number,
                password=passwords.hash_pwd(payload.admin.password),
                person_id=person.id,
            )
            db.add(user)
            db.flush()
            church = Church(
                created=datetime.now(),
                name=payload.church.name,
                default_locale=payload.church.default_locale,
                website=str(payload.church.website) if payload.church.website else None,
                email=str(payload.church.email) if payload.church.email else None,
                phone=payload.church.phone,
                description=payload.church.description,
                address_id=address_id,
                logo_image_id=logo_id,
            )
            db.add(church)
            db.flush()
            ReferenceSeed(db=db).seed(commit=False, default_ministry=False)
            for choice in payload.ministries:
                key, name = _ministry_identity(choice)
                if db.scalar(select(Department.id).where(Department.ministry_key == key).limit(1)):
                    continue
                ministry = Department(name=name, active=True, ministry_key=key, show_in_main_menu=True)
                db.add(ministry)
                db.flush()
                if key:
                    link_defaults_for_ministry(db, ministry.id, key)
            bootstrap_superadmin(db, user.id, commit=False)
            if registry.is_demo:
                # Seed only a positively marked, empty pending workspace.
                # No tenant activation or invitation consumption until all
                # synthetic records have been created successfully.
                from src.app.tenancy.demo_seed import seed_demo_data
                seed_demo_data(db, admin_person_id=person.id, admin_user_id=user.id, church_id=church.id)
            consume(credential)
            updated = db.execute(
                text(
                    "UPDATE tenants SET status = 'active', updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = :tenant_id AND status = 'pending_setup'"
                ),
                {"tenant_id": str(tenant.id)},
            )
            if updated.rowcount != 1:
                raise HTTPException(409, "Tenant is not awaiting setup")
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    return {"status": "active"}


def _create_address(db: Session, address: CreateAddress) -> int:
    place = " ".join(((address.street or ""), (address.suburb or ""), (address.city or ""))).strip()
    if not place:
        raise HTTPException(422, "An address needs a street, suburb, or city")
    if not (address.country or "").strip():
        raise HTTPException(422, "An address needs a country")
    row = Address(
        type=address.type or "church",
        building=address.building,
        unit=address.unit,
        street_number=address.street_number,
        street=address.street,
        suburb=address.suburb,
        city=address.city,
        province=address.province,
        country=address.country,
        postal_code=address.postal_code,
        latitude=address.latitude,
        longitude=address.longitude,
    )
    db.add(row)
    db.flush()
    return row.id


def _ministry_identity(choice: MinistryChoice) -> tuple[str | None, str]:
    key = choice.ministry_key
    if key == "custom":
        label = (choice.custom_type_label or "").strip()
        if not label:
            raise HTTPException(422, "Custom ministry type is required")
        key = custom_key(label)
        name = (choice.name or label).strip()
    elif key:
        if key not in BUILTIN_TYPES:
            raise HTTPException(422, "Unknown ministry type")
        name = (choice.name or BUILTIN_TYPES[key]).strip()
    else:
        name = (choice.name or choice.custom_type_label or "").strip()
        key = custom_key(name) if name else None
    if not name:
        raise HTTPException(422, "Ministry name is required")
    return key, name
