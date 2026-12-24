from uuid import uuid4

import jwt
import pytest

from src.app.tenancy.classification import MIDRAND_ID
from src.app.tenancy.context import TenantContext, reset_tenant, set_tenant
from src.app.users.services.TokenUtil import TokenUtil


def test_legacy_token_without_tenant_is_rejected():
    tokens = TokenUtil()
    token = tokens.generate_token({"sub": 1, "sid": str(uuid4())})
    payload = jwt.decode(token, options={"verify_signature": False})
    payload.pop("tid")
    forged = jwt.encode(payload, "unused", algorithm="HS256")
    with pytest.raises(jwt.InvalidTokenError):
        tokens.decode_token(forged)


def test_token_from_another_tenant_is_rejected():
    tokens = TokenUtil()
    token = tokens.generate_token({"sub": 1, "sid": str(uuid4())})
    other = TenantContext(id=__import__("uuid").UUID(MIDRAND_ID), slug="midrandchapel", status="active")
    handle = set_tenant(other)
    try:
        with pytest.raises(jwt.InvalidTokenError):
            tokens.decode_token(token)
    finally:
        reset_tenant(handle)
