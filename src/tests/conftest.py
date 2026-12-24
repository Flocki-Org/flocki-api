import os
import socket
import subprocess

import pytest

os.environ.setdefault("FLOCKI_DEV_TENANT", "citychurch")


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _docker_password() -> str:
    try:
        return subprocess.check_output(
            ["docker", "exec", "flocki-api-flockiapi-dev-postgres-1", "printenv", "POSTGRES_PASSWORD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return ""


_password = _docker_password()
if "FLOCKI_TENANT_TEST_DATABASE_URL" not in os.environ and _password:
    os.environ["FLOCKI_TENANT_TEST_DATABASE_URL"] = (
        f"postgresql+psycopg2://postgres:{_password}@127.0.0.1:5433/postgres"
    )
if (
    _password
    and not os.environ.get("FLOCKI_API_DATABASE_URL")
    and not os.environ.get("DATABASE_URL")
    and not _port_open("127.0.0.1", int(os.environ.get("FLOCKI_API_DB_PORT", "5432")))
    and _port_open("127.0.0.1", 5433)
):
    os.environ.setdefault("FLOCKI_API_DB_HOST", "127.0.0.1")
    os.environ.setdefault("FLOCKI_API_DB_PORT", "5433")
    os.environ.setdefault("FLOCKI_API_DB_NAME", "flocki_api")
    os.environ.setdefault("FLOCKI_API_DB_USER_NAME", "postgres")
    os.environ.setdefault("FLOCKI_API_DB_PASSWORD", _password)


@pytest.fixture(scope="session")
def initialized_app_database():
    from sqlalchemy import text

    from src.app.database import engine, init_db

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:
        pytest.fail(f"PostgreSQL is required for tenant API tests: {exc}")
    init_db()


@pytest.fixture(autouse=True)
def tenant_request_context():
    from src.app.model_registry import import_all_models
    from src.app.tenancy.context import citychurch_context, reset_tenant, set_tenant

    import_all_models()
    token = set_tenant(citychurch_context())
    try:
        yield
    finally:
        reset_tenant(token)
