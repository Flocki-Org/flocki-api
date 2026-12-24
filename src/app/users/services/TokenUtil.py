from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt

from src.app.config import settings


ALGORITHM = "HS256"
ISSUER = "flocki"
AUDIENCE = "flocki-api"
ACCESS_KIND = "access"


class TokenUtil:
    def generate_token(self, data: dict):
        now = datetime.now(UTC)
        # The existing configured shorter lifetime still applies; don't allow longer-lived access.
        lifetime = min(10, settings.flocki_token_expiry_minutes)
        from src.app.tenancy.context import require_tenant

        claims = {
            "sub": str(data["sub"]), "sid": str(data["sid"]), "kind": ACCESS_KIND,
            "tid": str(require_tenant().id),
            "iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + timedelta(minutes=lifetime),
        }
        return jwt.encode(claims, settings.flocki_secret_key, algorithm=ALGORITHM, headers={"typ": "at+jwt"})

    def decode_token(self, token: str):
        result = jwt.decode_complete(
            token, settings.flocki_secret_key, algorithms=[ALGORITHM], issuer=ISSUER, audience=AUDIENCE,
            options={"require": ["sub", "sid", "kind", "tid", "iss", "aud", "iat", "exp"], "strict_aud": True},
        )
        payload = result["payload"]
        if result["header"].get("typ") != "at+jwt" or payload["kind"] != ACCESS_KIND:
            raise jwt.InvalidTokenError("Wrong token type")
        subject = payload["sub"]
        if (not isinstance(subject, str) or not subject.isascii() or not subject.isdecimal()
                or len(subject) > 10 or not 0 < int(subject) < 2**31):
            raise jwt.InvalidTokenError("Invalid subject")
        try:
            if not isinstance(payload["sid"], str) or str(UUID(payload["sid"])) != payload["sid"]:
                raise ValueError()
        except ValueError as error:
            raise jwt.InvalidTokenError("Invalid session") from error
        from src.app.tenancy.context import current_tenant
        tenant = current_tenant()
        if tenant is None or payload.get("tid") != str(tenant.id):
            raise jwt.InvalidTokenError("Invalid tenant")
        return payload
