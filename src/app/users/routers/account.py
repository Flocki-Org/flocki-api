"""Manage sign-in accounts separately from the directory and role assignments."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.audit.daos.auditDAO import AuditDAO
from src.app.database import get_db
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import AccountLink, User
from src.app.users.models.login import TokenData
from src.app.users.routers.login import get_current_user
from src.app.users.services.browserSessionService import BrowserSessionService, digest, now_utc
from src.app.users.services.passwordUtil import PasswordUtil


router = APIRouter(tags=["Accounts"])
INVITE_LIFETIME = timedelta(hours=72)
RESET_LIFETIME = timedelta(hours=1)


class InviteInput(BaseModel):
    person_id: int = Field(gt=0)
    email: EmailStr
    model_config = ConfigDict(extra="forbid")


class StandaloneInviteInput(BaseModel):
    email: EmailStr
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(min_length=1, max_length=80)
    model_config = ConfigDict(extra="forbid")

    @field_validator("first_name", "last_name", mode="before")
    @classmethod
    def strip_names(cls, value):
        return value.strip() if isinstance(value, str) else value


class AcceptInput(BaseModel):
    token: SecretStr
    password: SecretStr
    model_config = ConfigDict(extra="forbid")


class AccountEdit(BaseModel):
    enabled: bool
    model_config = ConfigDict(extra="forbid")


class PendingInvite(BaseModel):
    id: int
    expires_at: datetime


class AccountView(BaseModel):
    id: int
    person_id: int | None
    email: str | None
    first_name: str | None
    last_name: str | None
    enabled: bool
    setup_required: bool
    pending_invite: PendingInvite | None = None


class LinkResult(BaseModel):
    token: str
    expires_at: datetime
    invite_id: int
    kind: Literal["invite", "reset"]
    url: str | None = None


def _active_query():
    return select(AccountLink).where(
        AccountLink.cancelled_at.is_(None), AccountLink.consumed_at.is_(None),
        AccountLink.expires_at > now_utc(),
    )


def account_view(user: User, invite: AccountLink | None = None) -> AccountView:
    return AccountView(
        id=user.id, person_id=user.person_id, email=user.email, first_name=user.first_name,
        last_name=user.last_name, enabled=user.enabled, setup_required=not bool(user.password),
        pending_invite=PendingInvite(id=invite.id, expires_at=invite.expires_at.replace(tzinfo=UTC)) if invite else None,
    )


def _active_actor(db: Session, actor: TokenData, permission: str, *, lock=False):
    from src.app.access.service import lock_access_changes, require_global

    if lock:
        lock_access_changes(db)
    account = BrowserSessionService(db).current_account(actor.user_id, actor.session_id)
    if not account:
        raise HTTPException(401, "Invalid authentication credentials")
    require_global(db, account.person_id, permission, user_id=account.id)
    return account


def _person(db: Session, person_id: int) -> Person:
    person = db.get(Person, person_id)
    if not person or person.archived_at is not None:
        raise HTTPException(404, "Person not found")
    return person


def _account(db: Session, id: int) -> User:
    user = db.get(User, id)
    if not user:
        raise HTTPException(404, "Account not found")
    return user


def _require_target_access(db: Session, actor: User, person_id: int | None, *, user_id=None, credentials=False):
    from src.app.access.service import _has_ceiling, is_superadmin, load_grants, load_roles, require_can_manage_person

    if is_superadmin(db, actor.person_id):
        return
    if person_id is None:
        _has_ceiling(db, actor.person_id, load_grants(db, None, user_id=user_id), actor_user_id=actor.id)
    else:
        require_can_manage_person(db, actor.person_id, person_id, actor_user_id=actor.id)
    if credentials and load_roles(db, person_id, user_id=user_id):
        raise HTTPException(403, "Only a Superadmin can manage credentials for an account with roles.")


def _cancel_links(db: Session, user_id: int, *, kind: str | None = None):
    statement = update(AccountLink).where(
        AccountLink.user_id == user_id, AccountLink.consumed_at.is_(None), AccountLink.cancelled_at.is_(None),
    )
    if kind is not None:
        statement = statement.where(AccountLink.kind == kind)
    db.execute(statement.values(cancelled_at=now_utc()))


def _make_link(db: Session, user: User, actor: User, kind: Literal["invite", "reset"]) -> LinkResult:
    token = secrets.token_urlsafe(32)
    _cancel_links(db, user.id, kind=kind)
    expires = now_utc() + (INVITE_LIFETIME if kind == "invite" else RESET_LIFETIME)
    link = AccountLink(token_hash=digest(token), user_id=user.id, kind=kind, expires_at=expires, issued_by_user_id=actor.id)
    db.add(link)
    db.flush()
    AuditDAO(db).record("access_invite" if kind == "invite" else "access_account", user.id, kind + "_link_issued", actor_user_id=actor.id)
    db.commit()
    from src.app.tenancy.links import invite_link

    return LinkResult(
        token=token,
        expires_at=expires.replace(tzinfo=UTC),
        invite_id=link.id,
        kind=kind,
        url=invite_link(token, reset=kind == "reset"),
    )


def _invite_link(db: Session, id: int) -> AccountLink:
    link = db.get(AccountLink, id)
    if not link or link.kind != "invite" or link.consumed_at is not None or link.cancelled_at is not None:
        raise HTTPException(404, "Pending invite not found")
    return link


@router.get("/access/accounts", response_model=list[AccountView])
def list_accounts(response: Response, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    _active_actor(db, actor, "users.view")
    response.headers["Cache-Control"] = "no-store"
    invites = {row.user_id: row for row in db.scalars(
        select(AccountLink).where(AccountLink.kind == "invite", AccountLink.consumed_at.is_(None),
                                  AccountLink.cancelled_at.is_(None)).order_by(AccountLink.id)
    )}
    return [account_view(row, invites.get(row.id)) for row in db.scalars(select(User).order_by(User.id))]


@router.post("/access/invites", response_model=LinkResult, status_code=201)
def invite_person(payload: InviteInput, response: Response, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    operator = _active_actor(db, actor, "users.invite", lock=True)
    person = _person(db, payload.person_id)
    _require_target_access(db, operator, person.id, credentials=True)
    email = payload.email.strip().casefold()
    user = db.scalar(select(User).where(User.person_id == person.id))
    occupant = db.scalar(select(User).where(func.lower(User.email) == email).limit(1))
    if (occupant and (user is None or occupant.id != user.id)) or (user and (user.password or user.enabled)):
        raise HTTPException(409, "A sign-in account already exists for this person or email.")
    if user is None:
        user = User(person_id=person.id, first_name=person.first_name, last_name=person.last_name, enabled=False)
        db.add(user)
    user.email = email
    try:
        db.flush()
        response.headers["Cache-Control"] = "no-store"
        return _make_link(db, user, operator, "invite")
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(409, "A sign-in account already exists for this person or email.") from error


@router.post("/access/standalone-invites", response_model=LinkResult, status_code=201)
def invite_standalone(payload: StandaloneInviteInput, response: Response, actor: TokenData = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    operator = _active_actor(db, actor, "users.invite", lock=True)
    email = payload.email.strip().casefold()
    user = db.scalar(select(User).where(func.lower(User.email) == email).limit(1))
    conflict = "A sign-in account already exists for this email."
    if user:
        if user.person_id is not None or user.enabled or user.password:
            raise HTTPException(409, conflict)
        _require_target_access(db, operator, None, user_id=user.id, credentials=True)
    else:
        user = User(person_id=None, email=email, enabled=False)
        db.add(user)
    user.first_name, user.last_name = payload.first_name, payload.last_name
    try:
        db.flush()
        response.headers["Cache-Control"] = "no-store"
        return _make_link(db, user, operator, "invite")
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(409, conflict) from error


@router.post("/access/invites/{invite_id}/resend", response_model=LinkResult)
def resend_invite(invite_id: int, response: Response, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    operator = _active_actor(db, actor, "users.invite", lock=True)
    user = _account(db, _invite_link(db, invite_id).user_id)
    if user.person_id is not None:
        _person(db, user.person_id)
    _require_target_access(db, operator, user.person_id, user_id=user.id, credentials=True)
    if user.password or user.enabled:
        raise HTTPException(409, "This person has already set up their account.")
    response.headers["Cache-Control"] = "no-store"
    return _make_link(db, user, operator, "invite")


@router.delete("/access/invites/{invite_id}", status_code=204)
def cancel_invite(invite_id: int, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    operator = _active_actor(db, actor, "users.invite", lock=True)
    link = _invite_link(db, invite_id)
    user = _account(db, link.user_id)
    _require_target_access(db, operator, user.person_id, user_id=user.id, credentials=True)
    link.cancelled_at = now_utc()
    AuditDAO(db).record("access_invite", user.id, "invite_cancelled", actor_user_id=operator.id)
    db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.patch("/access/accounts/{id}", response_model=AccountView)
def edit_account(id: int, payload: AccountEdit, response: Response, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    from src.app.access.service import protect_last_superadmin

    operator = _active_actor(db, actor, "users.edit", lock=True)
    user = _account(db, id)
    _require_target_access(db, operator, user.person_id, user_id=user.id)
    if not payload.enabled and user.enabled:
        protect_last_superadmin(db, user)
    if payload.enabled and user.person_id is not None:
        _person(db, user.person_id)
    if payload.enabled and not user.password:
        raise HTTPException(409, "Send an invite so the person can set their own password.")
    if payload.enabled != user.enabled:
        user.enabled = payload.enabled
        if not user.enabled:
            BrowserSessionService(db).revoke_all(user.id)
            _cancel_links(db, user.id)
        AuditDAO(db).record("access_account", user.id, "account_enabled" if user.enabled else "account_disabled", actor_user_id=operator.id)
        db.commit()
    response.headers["Cache-Control"] = "no-store"
    return account_view(user)


@router.delete("/access/accounts/{id}", status_code=204)
def archive_account(id: int, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    from src.app.access.service import protect_last_superadmin

    operator = _active_actor(db, actor, "users.delete", lock=True)
    user = _account(db, id)
    _require_target_access(db, operator, user.person_id, user_id=user.id)
    protect_last_superadmin(db, user)
    # Preserve the Person, history and any approved role assignments; remove active access.
    user.enabled = False
    BrowserSessionService(db).revoke_all(user.id)
    _cancel_links(db, user.id)
    AuditDAO(db).record("access_account", user.id, "account_archived", actor_user_id=operator.id)
    db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/access/accounts/{id}/revoke-sessions", status_code=204)
def revoke_account_sessions(id: int, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    operator = _active_actor(db, actor, "users.revoke_sessions", lock=True)
    user = _account(db, id)
    _require_target_access(db, operator, user.person_id, user_id=user.id)
    BrowserSessionService(db).revoke_all(user.id)
    AuditDAO(db).record("access_account", user.id, "sessions_revoked", actor_user_id=operator.id)
    db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/access/accounts/{id}/reset-link", response_model=LinkResult)
def reset_link(id: int, response: Response, actor: TokenData = Depends(get_current_user), db: Session = Depends(get_db)):
    operator = _active_actor(db, actor, "users.invite", lock=True)
    user = _account(db, id)
    _require_target_access(db, operator, user.person_id, user_id=user.id, credentials=True)
    if not user.enabled or not user.password:
        raise HTTPException(409, "Only active accounts can reset their password.")
    response.headers["Cache-Control"] = "no-store"
    return _make_link(db, user, operator, "reset")


@router.post("/auth/accept-invite", status_code=204)
def accept_link(payload: AcceptInput, db: Session = Depends(get_db), password_utils: PasswordUtil = Depends(PasswordUtil)):
    from src.app.access.service import lock_access_changes

    code = payload.token.get_secret_value()
    password = payload.password.get_secret_value()
    bad_link = HTTPException(400, "This link is invalid or expired.", headers={"Cache-Control": "no-store"})
    if not 32 <= len(code) <= 128:
        raise bad_link
    if len(password) < 12 or len(password.encode("utf-8")) > 72:
        raise HTTPException(400, "Use at least 12 characters and at most 72 UTF-8 bytes.", headers={"Cache-Control": "no-store"})
    fingerprint = digest(code)
    if db.scalar(_active_query().where(AccountLink.token_hash == fingerprint)) is None:
        raise bad_link
    password_hash = password_utils.hash_pwd(password)
    lock_access_changes(db)
    link = db.scalar(_active_query().where(AccountLink.token_hash == fingerprint).with_for_update())
    if not link:
        raise bad_link
    user = db.get(User, link.user_id)
    person = db.get(Person, user.person_id) if user and user.person_id is not None else None
    if not user or (user.person_id is not None and (not person or person.archived_at is not None)):
        raise bad_link
    operator = db.get(User, link.issued_by_user_id) if link.issued_by_user_id is not None else None
    from src.app.access.service import require_global

    try:
        if not operator or not BrowserSessionService(db).account_is_eligible(operator):
            raise bad_link
        require_global(db, operator.person_id, "users.invite", user_id=operator.id)
        _require_target_access(db, operator, user.person_id, user_id=user.id, credentials=True)
    except HTTPException as error:
        raise bad_link from error
    if link.kind == "invite" and not user.enabled and not user.password:
        user.enabled = True
    elif not (link.kind == "reset" and user.enabled and user.password):
        raise bad_link
    user.password = password_hash
    link.consumed_at = now_utc()
    db.flush()
    _cancel_links(db, user.id)
    BrowserSessionService(db).revoke_all(user.id)
    AuditDAO(db).record("access_invite" if link.kind == "invite" else "access_account", user.id, "invite_accepted" if link.kind == "invite" else "password_reset", actor_user_id=user.id)
    db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
