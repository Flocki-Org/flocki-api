from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from src.app.config import settings
from src.app.tenancy.classification import CITYCHURCH_ID
from src.app.tenancy.context import require_tenant


def tenant_media_dir() -> Path:
    tenant = require_tenant()
    base = Path(settings.flocki_media_base_path).resolve()
    path = (base / str(tenant.id)).resolve()
    if not path.is_relative_to(base):
        raise ValueError("Invalid media path")
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_local_path() -> Path:
    return tenant_media_dir() / uuid4().hex


def local_path_allowed(address: str) -> Path | None:
    tenant = require_tenant()
    base = Path(settings.flocki_media_base_path).resolve()
    tenant_root = (base / str(tenant.id)).resolve()
    try:
        path = Path(address).resolve()
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    if path.is_relative_to(tenant_root) and path.is_file():
        return path
    # CityChurch legacy files that have not yet moved remain readable only to CityChurch.
    if str(tenant.id) == CITYCHURCH_ID and path.is_relative_to(base) and path.is_file():
        if path.parent == base:
            return path
    return None


def s3_object_name(filename: str) -> str:
    tenant = require_tenant()
    name = filename.lstrip("/")
    prefix = f"{tenant.id}/"
    if name.startswith(prefix):
        return name
    return prefix + name


def s3_object_allowed(filename: str) -> str | None:
    tenant = require_tenant()
    name = (filename or "").lstrip("/")
    prefix = f"{tenant.id}/"
    if name.startswith(prefix) and ".." not in name.split("/"):
        return name
    if str(tenant.id) == CITYCHURCH_ID and "/" not in name:
        return name
    return None
