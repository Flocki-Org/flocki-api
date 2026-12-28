import asyncio
from datetime import date, datetime, time
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from src.app.church.models.database.models import Church
from src.app.i18n import assignment_date, delivery_locale, language, recipient_locale, resolve, tr
from src.app.rosters.delivery import links, message
from src.app.users.routers import profile
from src.tests.users.test_account_lifecycle import portal, sign_in  # noqa: F401


@pytest.mark.parametrize(("source", "wanted"), [
    ("Español", "es"), (" Spanish ", "es"), ("DEUTSCH", "de"), ("es_mx", "es-MX"),
    ("de-LU", "de"), ("unknown", None), ("de/../../es", None), (None, None),
])
def test_person_aliases(source, wanted):
    assert resolve(source) == wanted


def test_language_is_local_to_each_delivery():
    async def render(tag):
        with language(tag):
            await asyncio.sleep(0)
            return tr("Accept"), assignment_date(date(2030, 1, 6), time(9), tag)

    async def run():
        return await asyncio.gather(render("es"), render("de"))

    es, de = asyncio.run(run())
    assert es[0] == "Aceptar" and "enero" in es[1] and "09:00" in es[1]
    assert de[0] == "Zusagen" and "Januar" in de[1] and "09:00" in de[1]
    assert tr("Accept") == "Accept"


def test_person_without_login_and_unchanged_action_codes():
    db = SimpleNamespace(scalar=lambda query: "de")
    person = SimpleNamespace(preferred_language="Español")
    account = SimpleNamespace(ui_locale="en")
    assert recipient_locale(db, person, None) == "es"
    assert recipient_locale(db, person, account) == "es"
    assert recipient_locale(db, None, account) == "en"
    assert delivery_locale(db, SimpleNamespace(target_kind="channel")) == "de"
    actions = links("https://example.org", "fixture", "es")
    mail = message("test@example.org", "Blue & Green", actions, "es")
    assert "¿Puedes servir?" in mail.subject
    assert "Blue &amp; Green" in mail.html and "Aceptar" in mail.text
    assert actions[0][1].endswith("#accepted.fixture")
    assert actions[2][1].endswith("#declined.fixture")


def test_profile_inheritance_and_legacy_writes(portal):
    client, engine, *_ = portal
    client.app.include_router(profile.router)
    with Session(engine) as db:
        db.add(Church(name="Example", created=datetime.now(), default_locale="es"))
        db.commit()
    headers, _ = sign_in(client, "admin@example.com")
    identity = client.get("/auth/me", headers=headers).json()
    assert identity["effective_locale"] == "es" and identity["ui_locale"] is None
    data = dict(first_name="Row", last_name="Test")

    def save(**values):
        return client.patch("/auth/me/profile", headers=headers, json={**data, **values})

    assert save(ui_locale="de").json()["effective_locale"] == "de"
    assert save().json()["ui_locale"] == "de"
    assert save(ui_locale="invalid").status_code == 422
    assert save(ui_locale=None).json()["effective_locale"] == "es"


def test_server_catalogues_cover_the_same_messages_and_placeholders():
    from pathlib import Path
    from string import Formatter
    from babel.messages.pofile import read_po

    source = Path(__file__).parents[1] / "app" / "locales"

    def placeholders(text):
        return sorted(name for _, name, _, _ in Formatter().parse(text) if name is not None)

    ids = []
    for lang in ("de", "es"):
        with (source / f"{lang}.po").open("rb") as handle:
            messages = read_po(handle, locale=lang)
        ids.append({item.id for item in messages if item.id})
        for item in messages:
            if item.id:
                assert item.string and placeholders(item.id) == placeholders(item.string), item.id
    assert ids[0] == ids[1]
    assert {"Accept", "Decline", "Open in Flocki", "Can you serve?"} <= ids[0]


def test_schedule_wording_cannot_move_the_occurrence():
    from src.app.events.recurrence import Schedule, describe, dates_between
    day = date(2030, 1, 6)
    schedule = Schedule(start_date=day, frequency="weekly", weekdays=("SU",))
    with language("es"):
        assert "Domingo" in describe(schedule)
        assert dates_between(schedule, day, day) == [day]
    with language("de"):
        assert "Sonntag" in describe(schedule)
        assert dates_between(schedule, day, day) == [day]


def test_stable_error_keeps_legacy_detail():
    import json
    from src.app.i18n import MessageError, message_error_response
    error = MessageError(409, "roster.invitation_changed", "Review the schedule.")
    response = asyncio.run(message_error_response(None, error))
    assert response.status_code == 409
    assert json.loads(response.body) == {"code": "roster.invitation_changed", "detail": "Review the schedule."}
