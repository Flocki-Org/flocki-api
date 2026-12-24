from __future__ import annotations

import re

from src.app.tenancy.classification import RESERVED_SLUGS, SLUG_PATTERN

_SLUG = re.compile(SLUG_PATTERN)


def normalize_slug(value: str | None) -> str | None:
    if value is None:
        return None
    slug = value.strip().lower()
    if not slug or not _SLUG.fullmatch(slug) or slug in RESERVED_SLUGS:
        return None
    return slug


def valid_slug(value: str | None) -> bool:
    return normalize_slug(value) is not None
