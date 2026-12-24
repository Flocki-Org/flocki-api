from datetime import UTC, datetime
from uuid import uuid4

import jwt
import pytest

from src.app.config import settings
from src.app.users.services.TokenUtil import ALGORITHM, TokenUtil


def test_issues_only_session_identity_and_short_expiry():
    sid = str(uuid4())
    tokens = TokenUtil()
    token = tokens.generate_token({"sub": 17, "sid": sid, "roles": ["Superadmin"], "email": "someone@example.com"})
    data = tokens.decode_token(token)
    assert data["sub"] == "17"
    assert data["sid"] == sid
    assert data["iss"] == "flocki" and data["aud"] == "flocki-api"
    assert set(data) == {"sub", "sid", "kind", "tid", "iss", "aud", "iat", "exp"}
    assert 0 < data["exp"] - data["iat"] <= min(10, settings.flocki_token_expiry_minutes) * 60


@pytest.mark.parametrize("claim, replacement", [
    ("iss", "another-issuer"), ("aud", "another-app"), ("kind", "refresh"),
    ("sub", "person@example.com"), ("sid", "invalid"), ("exp", 0),
])
def test_rejects_incompatible_claims_even_when_signed(claim, replacement):
    tokens = TokenUtil()
    claims = tokens.decode_token(tokens.generate_token({"sub": 17, "sid": str(uuid4())}))
    claims[claim] = replacement
    signed = jwt.encode(claims, settings.flocki_secret_key, algorithm=ALGORITHM, headers={"typ": "at+jwt"})
    with pytest.raises(jwt.InvalidTokenError):
        tokens.decode_token(signed)


def test_rejects_wrong_header_or_signature():
    tokens = TokenUtil()
    original = tokens.generate_token({"sub": 5, "sid": str(uuid4())})
    payload = tokens.decode_token(original)
    for invalid in [
        jwt.encode(payload, settings.flocki_secret_key, algorithm=ALGORITHM),
        jwt.encode(payload, "another-key".zfill(48), algorithm=ALGORITHM, headers={"typ": "at+jwt"}),
        jwt.encode({"sub": "legacy@email.test", "exp": datetime.now(UTC)}, settings.flocki_secret_key, algorithm=ALGORITHM),
    ]:
        with pytest.raises(jwt.InvalidTokenError):
            tokens.decode_token(invalid)
