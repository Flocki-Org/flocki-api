import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import Depends, HTTPException
from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from src.app.database import get_db
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import BrowserSession, User
from src.app.users.models.login import BrowserRefreshResponse
from src.app.users.services.TokenUtil import TokenUtil

SESSION_LIFETIME = timedelta(hours=8)
TRUSTED_DEVICE_LIFETIME = timedelta(days=14)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def cookie_digest(token: str) -> str:
    # Legacy /auth/refresh and /auth/logout cannot use or modify these tokens.
    return digest("flocki:browser-cookie:" + token)


def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def invalid_session() -> HTTPException:
    return HTTPException(401, "Browser session expired. Sign in again.", headers={"Cache-Control": "no-store"})


class BrowserSessionService:
    def __init__(self, db: Session = Depends(get_db), tokens: TokenUtil = Depends(TokenUtil)):
        self.db = db
        self.tokens = tokens

    def account_is_eligible(self, user: User) -> bool:
        if not user.enabled or not user.password:
            return False
        if user.person_id is None:
            return True
        return self.db.scalar(select(Person.id).where(Person.id == user.person_id, Person.archived_at.is_(None))) is not None

    def start(self, user_id: int | None, *, refreshable: bool = True,
              cookie: bool = False, trusted_device: bool = False) -> tuple[str, str]:
        user = self.db.get(User, user_id) if user_id is not None else None
        if not user or not self.account_is_eligible(user):
            raise invalid_session()
        now = now_utc()
        self.db.execute(delete(BrowserSession).where(BrowserSession.user_id == user.id, BrowserSession.expires_at <= now))
        token = secrets.token_urlsafe(32)
        sid = str(uuid4())
        lifetime = TRUSTED_DEVICE_LIFETIME if cookie and trusted_device else SESSION_LIFETIME
        self.db.add(BrowserSession(
            token_hash=cookie_digest(token) if cookie else digest(token), session_id=sid, user_id=user.id, password_hash_digest=digest(user.password),
            expires_at=now + (lifetime if refreshable else timedelta(minutes=10)),
        ))
        self.db.commit()
        return sid, token

    def issue(self, user_id: int | None) -> str:
        return self.start(user_id)[1]

    def refresh(self, previous_token: str) -> BrowserRefreshResponse:
        old_hash = digest(previous_token)
        session = self.db.execute(select(BrowserSession).where(BrowserSession.token_hash == old_hash)).scalar_one_or_none()
        if session is None or not session.session_id or session.expires_at <= now_utc():
            raise invalid_session()
        user = self.db.get(User, session.user_id)
        if not user or not user.email or not self.account_is_eligible(user) or not hmac.compare_digest(session.password_hash_digest, digest(user.password)):
            raise invalid_session()
        uid, sid = user.id, session.session_id
        replacement = secrets.token_urlsafe(32)
        # Conditional write makes tokens single-use, even across API workers.
        changed = self.db.execute(
            update(BrowserSession).where(BrowserSession.token_hash == old_hash, BrowserSession.expires_at > now_utc())
            .values(token_hash=digest(replacement), previous_token_hash=old_hash).execution_options(synchronize_session=False)
        ).rowcount
        if changed != 1:
            self.db.rollback()
            raise invalid_session()
        self.db.commit()
        return BrowserRefreshResponse(
            access_token=self.tokens.generate_token({"sub": uid, "sid": sid}),
            token_type="bearer", refresh_token=replacement,
        )

    def refresh_cookie(self, token: str) -> str:
        """Exchange an HttpOnly first-party session without browser-tab rotation races."""
        session = self.db.get(BrowserSession, cookie_digest(token))
        if session is None or not session.session_id:
            raise invalid_session()
        user = self.current_account(session.user_id, session.session_id)
        if user is None or not user.email:
            raise invalid_session()
        return self.tokens.generate_token({"sub": user.id, "sid": session.session_id})

    def revoke_cookie(self, token: str) -> None:
        self.db.execute(delete(BrowserSession).where(BrowserSession.token_hash == cookie_digest(token)))
        self.db.commit()

    def current_account(self, user_id: int, sid: str) -> User | None:
        account, session = self.db.execute(
            select(User, BrowserSession).join(BrowserSession, BrowserSession.user_id == User.id)
            .outerjoin(Person, Person.id == User.person_id).where(
                User.id == user_id, User.enabled.is_(True), BrowserSession.session_id == sid,
                BrowserSession.expires_at > now_utc(),
                or_(User.person_id.is_(None), Person.id.is_not(None) & Person.archived_at.is_(None)),
            )
        ).one_or_none() or (None, None)
        if account and account.password and hmac.compare_digest(session.password_hash_digest, digest(account.password)):
            return account
        return None

    def revoke_all(self, user_id: int) -> None:
        self.db.execute(delete(BrowserSession).where(BrowserSession.user_id == user_id))

    def revoke(self, token: str) -> None:
        token_hash = digest(token)
        # A refresh in flight may already have rotated this token. A spent predecessor
        # can still revoke its session, but it never authorizes refresh or access.
        self.db.execute(delete(BrowserSession).where(or_(
            BrowserSession.token_hash == token_hash, BrowserSession.previous_token_hash == token_hash,
        )))
        self.db.commit()
