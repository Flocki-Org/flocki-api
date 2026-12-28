"""Per-request and per-delivery language. Never install a global gettext translation."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from gettext import GNUTranslations, NullTranslations
from io import BytesIO
from pathlib import Path
from typing import Literal, get_args

from babel.dates import format_date
from babel.messages import mofile, pofile
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select

Locale = Literal["en", "es", "de", "en-ZA", "es-ES", "es-MX", "de-DE", "de-AT", "de-CH"]
SUPPORTED = {tag.lower(): tag for tag in get_args(Locale)}
ALIASES = {"english": "en", "spanish": "es", "español": "es", "german": "de", "deutsch": "de"}
current = ContextVar("flocki_locale", default="en")


def resolve(value):
    if not isinstance(value, str):
        return None
    key = value.strip().lower().replace("_", "-")
    return SUPPORTED.get(key) or ALIASES.get(key) or (
        SUPPORTED.get(key[:2]) if len(key) == 5 and key[2] == "-" and key[3:].isalpha() else None
    )


def church_locale(db):
    from src.app.church.models.database.models import Church
    return resolve(db.scalar(select(Church.default_locale).limit(1))) or "en"


def recipient_locale(db, person, account):
    return (resolve(person.preferred_language if person else None)
            or resolve(account.ui_locale if account else None) or church_locale(db))


def delivery_locale(db, job):
    from src.app.users.models.database.models import User
    from src.app.people.models.database.models import Person
    if job.target_kind in ("telegram_chat", "channel"):
        return church_locale(db)
    if job.target_kind == "telegram_dm":
        person = db.get(Person, int(job.target_id))
        account = db.scalar(select(User).where(User.person_id == person.id)) if person else None
    else:
        account = db.get(User, int(job.target_id))
        person = db.get(Person, account.person_id) if account and account.person_id else None
    return recipient_locale(db, person, account)


@contextmanager
def language(tag):
    token = current.set(resolve(tag) or "en")
    try:
        yield
    finally:
        current.reset(token)


@lru_cache(maxsize=3)
def catalogue(lang):
    if lang == "en":
        return NullTranslations()
    buf = BytesIO()
    with (Path(__file__).parent / "locales" / f"{lang}.po").open("rb") as source:
        mofile.write_mo(buf, pofile.read_po(source, locale=lang))
    buf.seek(0)
    return GNUTranslations(buf)


def tr(message, locale=None):
    tag = resolve(locale) or current.get()
    return catalogue(tag.split("-")[0]).gettext(message)


def date_label(day, english="%A, %d %B %Y", style="full", locale=None):
    tag = resolve(locale) or current.get()
    if tag.startswith("en"):
        return day.strftime(english)
    return format_date(day, format=style, locale=tag.replace("-", "_"))


def assignment_date(day, clock, locale):
    label = date_label(day, locale=locale)
    return label + (" " + tr("at", locale) + clock.strftime(" %H:%M") if clock else "")


class LanguageMiddleware:
    """Accept one validated UI language for presentation only, never tenant selection."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        header = dict(scope.get("headers", ())).get(b"accept-language", b"")
        with language(header.decode("latin1").strip()):
            await self.app(scope, receive, send)


class MessageError(HTTPException):
    """Machine-readable error with the original detail retained for older clients."""
    def __init__(self, status_code, code, detail):
        super().__init__(status_code, detail)
        self.code = code


async def message_error_response(request, exc):
    return JSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status_code)
