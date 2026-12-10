import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import Depends, HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from src.app.database import get_db
from src.app.users.models.database.models import BrowserSession, User
from src.app.users.models.login import BrowserRefreshResponse
from src.app.users.services.TokenUtil import TokenUtil

SESSION_LIFETIME = timedelta(hours=8)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def invalid_session() -> HTTPException:
    return HTTPException(401, "Browser session expired. Sign in again.", headers={"Cache-Control": "no-store"})


class BrowserSessionService:
    def __init__(self, db: Session = Depends(get_db), tokens: TokenUtil = Depends(TokenUtil)):
        self.db = db
        self.tokens = tokens

    def issue(self, user_id: int | None) -> str:
        user = self.db.get(User, user_id) if user_id is not None else None
        if not user or not user.password:
            raise invalid_session()
        now = now_utc()
        self.db.execute(delete(BrowserSession).where(BrowserSession.user_id == user.id, BrowserSession.expires_at <= now))
        token = secrets.token_urlsafe(32)
        self.db.add(BrowserSession(
            token_hash=digest(token), user_id=user.id, password_hash_digest=digest(user.password),
            expires_at=now + SESSION_LIFETIME,
        ))
        self.db.commit()
        return token

    def refresh(self, previous_token: str) -> BrowserRefreshResponse:
        old_hash = digest(previous_token)
        session = self.db.execute(select(BrowserSession).where(BrowserSession.token_hash == old_hash)).scalar_one_or_none()
        if session is None or session.expires_at <= now_utc():
            raise invalid_session()
        user = self.db.get(User, session.user_id)
        if not user or not user.email or not user.password or not hmac.compare_digest(session.password_hash_digest, digest(user.password)):
            raise invalid_session()
        email = user.email
        replacement = secrets.token_urlsafe(32)
        # Conditional write makes tokens single-use, even across API workers.
        changed = self.db.execute(
            update(BrowserSession).where(BrowserSession.token_hash == old_hash, BrowserSession.expires_at > now_utc())
            .values(token_hash=digest(replacement)).execution_options(synchronize_session=False)
        ).rowcount
        if changed != 1:
            self.db.rollback()
            raise invalid_session()
        self.db.commit()
        return BrowserRefreshResponse(
            access_token=self.tokens.generate_token({"sub": email}),
            token_type="bearer", refresh_token=replacement,
        )

    def revoke(self, token: str) -> None:
        self.db.execute(delete(BrowserSession).where(BrowserSession.token_hash == digest(token)))
        self.db.commit()
