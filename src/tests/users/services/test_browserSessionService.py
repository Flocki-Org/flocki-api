from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.users.models.database.models import BrowserSession, User
from src.app.users.services.browserSessionService import BrowserSessionService, digest, now_utc
from src.app.users.services.TokenUtil import TokenUtil


@pytest.fixture
def browser():
    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(email="user@example.com", password="stored-bcrypt-hash")
        db.add(user)
        db.commit()
        yield BrowserSessionService(db, TokenUtil()), user.id
    engine.dispose()


def test_browser_tokens_rotate_do_not_extend_session_and_can_be_revoked(browser):
    service, user_id = browser
    original = service.issue(user_id)
    stored = service.db.get(BrowserSession, digest(original))
    expiry = stored.expires_at
    sid = stored.session_id
    assert stored.token_hash != original
    updated = service.refresh(original)
    assert updated.refresh_token != original
    assert service.tokens.decode_token(updated.access_token)["sub"] == str(user_id)
    assert service.tokens.decode_token(updated.access_token)["sid"] == sid
    assert service.db.get(BrowserSession, digest(updated.refresh_token)).expires_at == expiry
    for rejected in (original, updated.access_token):
        with pytest.raises(HTTPException) as error:
            service.refresh(rejected)
        assert error.value.status_code == 401
    service.revoke(original)  # Logout can still win a race with a single refresh.
    with pytest.raises(HTTPException):
        service.refresh(updated.refresh_token)


def test_expired_sessions_and_password_changes_cannot_refresh(browser):
    service, user_id = browser
    expired = service.issue(user_id)
    service.db.get(BrowserSession, digest(expired)).expires_at = now_utc() - timedelta(seconds=1)
    service.db.commit()
    with pytest.raises(HTTPException):
        service.refresh(expired)
    signed_in = service.issue(user_id)
    service.db.get(User, user_id).password = "different-bcrypt-hash"
    service.db.commit()
    with pytest.raises(HTTPException):
        service.refresh(signed_in)
