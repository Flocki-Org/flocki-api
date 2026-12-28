from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from google.auth.transport import requests
from google.oauth2 import id_token
from pydantic import BaseModel, SecretStr
from sqlalchemy import select

from src.app.access.leadership import managed_groups
from src.app.access.ministry import coordinator_groups, roster_ids
from src.app.rosters.service import led_ministry_ids
from src.app.users.models.database.models import ProfileAvatar

from src.app.config import settings
from src.app.people.models.people import BasicViewPerson
from src.app.users.models.login import AuthResponse, BrowserAuthResponse, BrowserRefreshRequest, BrowserRefreshResponse, Token, TokenData
from src.app.users.models.user import DisplayUser
from src.app.users.services.browserSessionService import BrowserSessionService, SESSION_LIFETIME, TRUSTED_DEVICE_LIFETIME, invalid_session
from ..services.authService import AuthService, InvalidAuthCredentials, InvalidPasswordException, NoUserException


router = APIRouter(tags=["Login"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")


def invalid_credentials() -> HTTPException:
    return HTTPException(401, "Invalid authentication credentials", headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})


@router.post("/login", response_model=AuthResponse)
def login(response: Response, request: OAuth2PasswordRequestForm = Depends(), auth_service: AuthService = Depends(AuthService)):
    try:
        response.headers["Cache-Control"] = "no-store"
        return auth_service.login_basic_auth(request.username, request.password)
    except (InvalidPasswordException, NoUserException) as error:
        raise invalid_credentials() from error


@router.post("/auth/web-login", response_model=BrowserAuthResponse)
def web_login(response: Response, request: OAuth2PasswordRequestForm = Depends(),
              auth_service: AuthService = Depends(AuthService)):
    try:
        response.headers["Cache-Control"] = "no-store"
        return auth_service.login_web(request.username, request.password)
    except (InvalidPasswordException, NoUserException) as error:
        raise invalid_credentials() from error


@router.post("/auth/refresh", response_model=BrowserRefreshResponse)
def refresh_browser_session(payload: BrowserRefreshRequest, response: Response,
                            sessions: BrowserSessionService = Depends(BrowserSessionService)):
    response.headers["Cache-Control"] = "no-store"
    return sessions.refresh(payload.refresh_token)


@router.post("/auth/logout", status_code=204)
def revoke_browser_session(payload: BrowserRefreshRequest, sessions: BrowserSessionService = Depends(BrowserSessionService)):
    sessions.revoke(payload.refresh_token)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


SESSION_COOKIE = "__Host-flocki-session"
COOKIE_FLAGS = dict(path="/", secure=True, httponly=True, samesite="strict")
# Cookie sessions are bound to the resolved tenant host, not the old Render web origin.
PRODUCTION_WEB_ORIGIN = "https://citychurch.flocki.cloud"


def require_browser_origin(request: Request):
    """Allow the first-party tenant app, not cross-site form submissions or sibling subdomains."""
    from src.app.tenancy.links import allowed_browser_origins

    allowed = allowed_browser_origins() - {"*", "null"}
    site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    origin_ok = origin in allowed if origin is not None else site == "same-origin"
    if (not origin_ok or request.headers.get("x-flocki-browser") != "1" or
            site not in (None, "same-origin")):
        raise HTTPException(403, "Browser origin is not allowed", headers={"Cache-Control": "no-store"})


def cookie_token(request: Request) -> str | None:
    token = request.cookies.get(SESSION_COOKIE, "")
    return token if 32 <= len(token) <= 128 else None


@router.get("/browser-auth/status")
def cookie_session_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"browser_session": "cookie"}


@router.post("/browser-auth/login", response_model=AuthResponse, dependencies=[Depends(require_browser_origin)])
def cookie_login(request: Request, response: Response, form: OAuth2PasswordRequestForm = Depends(),
                 trusted_device: bool = Form(False), auth_service: AuthService = Depends(AuthService)):
    try:
        login_result = auth_service.login_cookie(form.username, form.password, trusted_device)
    except (InvalidPasswordException, NoUserException) as error:
        raise invalid_credentials() from error
    prior = cookie_token(request)
    if prior:
        auth_service.sessions.revoke_cookie(prior)
    lifetime = TRUSTED_DEVICE_LIFETIME if trusted_device else SESSION_LIFETIME
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(SESSION_COOKIE, login_result.refresh_token,
                        max_age=int(lifetime.total_seconds()), **COOKIE_FLAGS)
    return AuthResponse.model_validate(login_result.model_dump(exclude={"refresh_token"}))


@router.post("/browser-auth/refresh", response_model=Token, dependencies=[Depends(require_browser_origin)])
def cookie_refresh(request: Request, response: Response, sessions: BrowserSessionService = Depends(BrowserSessionService)):
    token = cookie_token(request)
    if not token:
        raise invalid_session()
    response.headers["Cache-Control"] = "no-store"
    return Token(access_token=sessions.refresh_cookie(token), token_type="bearer")


@router.post("/browser-auth/logout", status_code=204, dependencies=[Depends(require_browser_origin)])
def cookie_logout(request: Request, sessions: BrowserSessionService = Depends(BrowserSessionService)):
    token = cookie_token(request)
    if token:
        sessions.revoke_cookie(token)
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(SESSION_COOKIE, **COOKIE_FLAGS)
    return response


class GoogleCredential(BaseModel):
    token: SecretStr


@router.post("/login_with_google_token", response_model=AuthResponse)
def verify_google_token(payload: GoogleCredential, response: Response, auth_service: AuthService = Depends(AuthService)):
    from src.app.tenancy.classification import CITYCHURCH_SLUG
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    client_id = settings.flocki_google_client_id
    if not client_id or tenant is None or tenant.slug != CITYCHURCH_SLUG:
        raise invalid_credentials()
    try:
        info = id_token.verify_oauth2_token(payload.token.get_secret_value(), requests.Request(), client_id)
        if info.get("email_verified") is not True or not isinstance(info.get("email"), str):
            raise invalid_credentials()
        response.headers["Cache-Control"] = "no-store"
        return auth_service.login(info["email"])
    except (ValueError, NoUserException, InvalidPasswordException) as error:
        raise invalid_credentials() from error


def get_current_user(token: str = Depends(oauth2_scheme), auth_service: AuthService = Depends(AuthService),
                     request: Request = None) -> TokenData:
    verified = getattr(request.state, "access_actor", None) if request is not None else None
    if isinstance(verified, TokenData):
        return verified
    try:
        return auth_service.get_current_user(token)
    except InvalidAuthCredentials as error:
        raise invalid_credentials() from error


class CurrentAccount(BaseModel):
    ui_locale: str | None = None
    effective_locale: str = "en"
    user: DisplayUser
    person: BasicViewPerson | None
    grants: list[dict]
    roles: list[dict]
    superadmin: bool
    can_record_attendance: bool = False
    led_study_ids: list[int] = []
    led_ministry_ids: list[int] = []
    roster_ministry_ids: list[int] = []
    managed_group_ids: list[int] = []
    coordinated_group_ids: list[int] = []
    administered_group_ids: list[int] = []
    avatar_version: str | None = None


@router.get("/auth/me", response_model=CurrentAccount)
def auth_me(response: Response, actor: TokenData = Depends(get_current_user), auth_service: AuthService = Depends(AuthService)):
    from src.app.events.attendance import can_record
    from src.app.access.service import is_superadmin, load_grants, load_roles

    response.headers["Cache-Control"] = "no-store"
    user = auth_service.user_DAO.get_user_by_id(actor.user_id)
    if not user or not user.enabled:
        raise invalid_credentials()
    db = auth_service.user_DAO.db
    from src.app.access.group_scope import administered_groups, study_groups
    from src.app.i18n import church_locale
    return CurrentAccount(
        ui_locale=user.ui_locale, effective_locale=user.ui_locale or church_locale(db),
        user=auth_service.user_factory.create_display_user_from_user_entity(user),
        person=auth_service.linked_person(user),
        grants=[grant.model_dump() for grant in load_grants(db, user.person_id, user_id=user.id)],
        roles=[role.model_dump() for role in load_roles(db, user.person_id, user_id=user.id)],
        superadmin=is_superadmin(db, user.person_id),
        can_record_attendance=can_record(db, user),
        led_study_ids=sorted(study_groups(db, user.person_id)),
        led_ministry_ids=led_ministry_ids(db, user.person_id),
        roster_ministry_ids=sorted(roster_ids(db, user.person_id)),
        managed_group_ids=sorted(managed_groups(db, user.person_id)),
        coordinated_group_ids=sorted(coordinator_groups(db, user.person_id)),
        administered_group_ids=sorted(administered_groups(db, user.person_id)),
        avatar_version=db.scalar(select(ProfileAvatar.version).where(ProfileAvatar.user_id == user.id)),
    )
