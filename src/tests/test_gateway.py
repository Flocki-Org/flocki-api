import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.app.gateway import GatewayMiddleware

# Synthetic fixture; never a deployed credential.
TEST_SECRET = "unit-test-only-" * 6
VALID = {"X-Flocki-Gateway-Secret": TEST_SECRET, "X-Flocki-Tenant": "citychurch"}


def make_app(secret=SecretStr(TEST_SECRET), required=True):
    app = FastAPI()

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/people")
    def people():
        return {"reached": True}

    @app.post("/healthz")
    def fake_health_write():
        return {"reached": True}

    app.add_middleware(GatewayMiddleware, secret=secret, required=required)
    return TestClient(app)


class GatewayTests(unittest.TestCase):
    def test_health_get_is_public(self):
        self.assertEqual(make_app().get("/healthz").json(), {"status": "ok"})
        self.assertEqual(make_app(secret=None).get("/healthz").status_code, 200)
        self.assertEqual(make_app().post("/healthz").status_code, 403)

    def test_secret_and_tenant_required(self):
        client = make_app()
        for headers in ({}, {"X-Flocki-Tenant": "citychurch"},
                        {**VALID, "X-Flocki-Gateway-Secret": "incorrect"},
                        {"X-Flocki-Gateway-Secret": TEST_SECRET}):
            response = client.get("/people", headers=headers)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotIn(TEST_SECRET, response.text)

    def test_valid_gateway_reaches_existing_authorization(self):
        self.assertEqual(make_app().get("/people", headers=VALID).json(), {"reached": True})

    def test_invalid_reserved_and_duplicate_labels_rejected(self):
        client = make_app()
        for tenant in ("admin", "slack", "CityChurch", "-invalid", "a.example"):
            self.assertEqual(client.get("/people", headers={**VALID, "X-Flocki-Tenant": tenant}).status_code, 403)
        for name in ("X-Flocki-Tenant", "X-Flocki-Gateway-Secret"):
            headers = list(VALID.items()) + [(name, VALID[name])]
            self.assertEqual(client.get("/people", headers=headers).status_code, 403)

    def test_missing_secret_fails_closed_in_hosted_mode(self):
        self.assertEqual(make_app(secret=None, required=True).get("/people", headers=VALID).status_code, 403)

    def test_local_without_config_retains_developer_workflow(self):
        self.assertEqual(make_app(secret=None, required=False).get("/people").status_code, 200)
        self.assertEqual(make_app(required=False).get("/people").status_code, 403)


if __name__ == "__main__":
    unittest.main()
