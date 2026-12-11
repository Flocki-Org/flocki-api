from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.app.access.service import bootstrap_superadmin
from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.sermons.access import is_admin
from src.app.users.models.database.models import User
from src.app.sermons.schemas import SermonInput


def actor(person_id=None, email="member@example.test"):
    return SimpleNamespace(email=email, person_id=person_id)


def test_admin_is_granted_to_the_person_not_inferred_from_the_email():
    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = User(email="verified-admin@example.test", password="not-used", enabled=True)
        old_name = User(email="admin@flocki.org", password="not-used", enabled=True)
        db.add_all([admin, old_name])
        db.flush()
        bootstrap_superadmin(db, admin.id)
        assert is_admin(admin)
        assert not is_admin(old_name)
    assert not is_admin(actor(10, email="preacher@example.com"))
    assert not is_admin(actor(20, email="leader@example.com"))
    assert not is_admin(actor())
    assert not is_admin(None)


def test_recording_urls_normalise_and_reject_non_youtube_urls():
    assert SermonInput(title="Advent", youtube_url="https://youtu.be/dQw4w9WgXcQ?t=12").youtube_url == (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    for url in ["https://youtube.example.test/watch?v=dQw4w9WgXcQ",
                "http://youtube.com/watch?v=dQw4w9WgXcQ", "https://youtube.com/playlist?list=not-a-video",
                "https://youtube.com:1234/watch?v=dQw4w9WgXcQ"]:
        with pytest.raises(ValidationError):
            SermonInput(title="Advent", youtube_url=url)
