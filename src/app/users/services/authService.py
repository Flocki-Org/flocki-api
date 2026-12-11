import secrets

from fastapi import Depends, HTTPException
from jwt import InvalidTokenError

from src.app.people.daos.peopleDAO import PeopleDAO
from src.app.people.factories.peopleFactory import PeopleFactory
from src.app.users.daos.userDAO import UserDAO
from src.app.users.factories.userFactory import UserFactory
from src.app.users.models.login import AuthResponse, BrowserAuthResponse, TokenData
from src.app.users.services.TokenUtil import TokenUtil
from src.app.users.services.browserSessionService import BrowserSessionService
from src.app.users.services.passwordUtil import PasswordUtil


class NoUserException(Exception):
    pass


class InvalidPasswordException(Exception):
    pass


class InvalidAuthCredentials(Exception):
    pass


_DUMMY_HASH = PasswordUtil().hash_pwd(secrets.token_urlsafe(32))


class AuthService:
    def __init__(self, user_DAO: UserDAO = Depends(UserDAO), token_util: TokenUtil = Depends(TokenUtil),
                 password_utils: PasswordUtil = Depends(PasswordUtil), person_DAO: PeopleDAO = Depends(PeopleDAO),
                 user_factory: UserFactory = Depends(UserFactory), people_factory: PeopleFactory = Depends(PeopleFactory)):
        self.password_utils = password_utils
        self.user_DAO = user_DAO
        self.token_util = token_util
        self.user_factory = user_factory
        self.person_DAO = person_DAO
        self.people_factory = people_factory

    @property
    def sessions(self):
        return BrowserSessionService(self.user_DAO.db, self.token_util)

    def _authenticate(self, username: str, password: str):
        user = self.user_DAO.get_user_by_name(username.strip().casefold())
        password_hash = user.password if user and user.enabled and user.password else _DUMMY_HASH
        try:
            valid = self.password_utils.verify_pwd(password, password_hash)
        except (TypeError, ValueError):
            valid = False
        if not user or not user.enabled or not user.password or not valid:
            raise InvalidPasswordException("Invalid username or password")
        return user

    def linked_person(self, user):
        linked = self.person_DAO.get_person_by_id(user.person_id) if user.person_id is not None else None
        return self.people_factory.create_basic_person_view_from_person_entity(linked) if linked else None

    def _build_response(self, user, *, refreshable: bool, cookie: bool = False, trusted_device: bool = False):
        try:
            sid, refresh_token = self.sessions.start(user.id, refreshable=refreshable, cookie=cookie, trusted_device=trusted_device)
        except HTTPException as error:
            raise InvalidPasswordException("Invalid username or password") from error
        response = AuthResponse(
            access_token=self.token_util.generate_token({"sub": user.id, "sid": sid}),
            token_type="bearer",
            user=self.user_factory.create_display_user_from_user_entity(user),
            person=self.linked_person(user),
        )
        if refreshable:
            return BrowserAuthResponse(**response.model_dump(), refresh_token=refresh_token)
        return response

    def login_basic_auth(self, username, password) -> AuthResponse:
        return self._build_response(self._authenticate(username, password), refreshable=False)

    def login_web(self, username, password) -> BrowserAuthResponse:
        return self._build_response(self._authenticate(username, password), refreshable=True)

    def login_cookie(self, username, password, trusted_device: bool) -> BrowserAuthResponse:
        return self._build_response(self._authenticate(username, password), refreshable=True,
                                    cookie=True, trusted_device=trusted_device)

    def login(self, verified_email) -> AuthResponse:
        # Called only after the configured identity provider has validated the account.
        user = self.user_DAO.get_user_by_name(verified_email.strip().casefold())
        if not user or not user.enabled or not user.password:
            raise NoUserException("Invalid username or password")
        return self._build_response(user, refreshable=False)

    def get_current_user(self, token):
        try:
            claims = self.token_util.decode_token(token)
            uid, sid = int(claims["sub"]), claims["sid"]
        except (InvalidTokenError, TypeError, ValueError, KeyError) as error:
            raise InvalidAuthCredentials("Invalid Auth") from error
        user = self.sessions.current_account(uid, sid)
        if not user or not user.email:
            raise InvalidAuthCredentials("Invalid Auth")
        return TokenData(username=user.email, user_id=user.id, person_id=user.person_id, session_id=sid)
