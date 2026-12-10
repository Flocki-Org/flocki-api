from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.app.sermons.access import can_read_private, can_write_private
from src.app.sermons.schemas import SermonInput


def actor(person_id=None, email="member@example.test"):
    return SimpleNamespace(email=email, person_id=person_id)


def test_private_notes_fail_closed_then_use_preacher_and_assigned_leader(monkeypatch):
    monkeypatch.delenv("FLOCKI_SERMON_MANUSCRIPTS_ENABLED", raising=False)
    monkeypatch.setenv("FLOCKI_SERMON_ADMIN_EMAILS", "Admin@example.test")
    admin = actor(email="admin@example.test")
    sermon = SimpleNamespace(preacher_id=10)
    assert not can_read_private(admin, sermon, 20)
    assert not can_write_private(admin, sermon)
    monkeypatch.setenv("FLOCKI_SERMON_MANUSCRIPTS_ENABLED", "true")
    assert can_read_private(admin, sermon, 20)
    assert can_write_private(actor(10), sermon)
    assert can_read_private(actor(20), sermon, 20)
    assert not can_write_private(actor(20), sermon)
    assert not can_read_private(actor(19), sermon, 20)
    assert not can_read_private(actor(), SimpleNamespace(preacher_id=None), None)


def test_recording_urls_normalise_and_reject_non_youtube_urls():
    assert SermonInput(title="Advent", youtube_url="https://youtu.be/dQw4w9WgXcQ?t=12").youtube_url == (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    for url in ["https://youtube.example.test/watch?v=dQw4w9WgXcQ",
                "http://youtube.com/watch?v=dQw4w9WgXcQ", "https://youtube.com/playlist?list=not-a-video",
                "https://youtube.com:1234/watch?v=dQw4w9WgXcQ"]:
        with pytest.raises(ValidationError):
            SermonInput(title="Advent", youtube_url=url)
