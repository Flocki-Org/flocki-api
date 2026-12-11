from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from google.auth.transport import requests
from google.oauth2 import id_token
from pydantic import BaseModel, SecretStr
from sqlalchemy import select

from src.app.users.models.database.models import ProfileAvatar

from src.app.config import settings
from src.app.people.models.people import BasicViewPerson
from src.app.users.models.login import AuthResponse, BrowserAuthResponse, BrowserRefreshRequest, BrowserRefreshResponse, TokenData
from src.app.users.models.user import DisplayUser
from src.app.users.services.browserSessionService import BrowserSessionService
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


class GoogleCredential(BaseModel):
    token: SecretStr


@router.post("/login_with_google_token", response_model=AuthResponse)
def verify_google_token(payload: GoogleCredential, response: Response, auth_service: AuthService = Depends(AuthService)):
    client_id = settings.flocki_google_client_id
    if not client_id:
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
    user: DisplayUser
    person: BasicViewPerson | None
    grants: list[dict]
    roles: list[dict]
    superadmin: bool
    avatar_version: str | None = None


@router.get("/auth/me", response_model=CurrentAccount)
def auth_me(response: Response, actor: TokenData = Depends(get_current_user), auth_service: AuthService = Depends(AuthService)):
    from src.app.access.service import is_superadmin, load_grants, load_roles

    response.headers["Cache-Control"] = "no-store"
    user = auth_service.user_DAO.get_user_by_id(actor.user_id)
    if not user or not user.enabled:
        raise invalid_credentials()
    db = auth_service.user_DAO.db
    return CurrentAccount(
        user=auth_service.user_factory.create_display_user_from_user_entity(user),
        person=auth_service.linked_person(user),
        grants=[grant.model_dump() for grant in load_grants(db, user.person_id, user_id=user.id)],
        roles=[role.model_dump() for role in load_roles(db, user.person_id, user_id=user.id)],
        superadmin=is_superadmin(db, user.person_id),
        avatar_version=db.scalar(select(ProfileAvatar.version).where(ProfileAvatar.user_id == user.id)),
    )
