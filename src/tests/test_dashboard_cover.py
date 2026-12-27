from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from src.app.rosters import router


def test_team_declines_count_once(monkeypatch):
    db = Mock()
    db.scalars.return_value = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    monkeypatch.setattr(router.replies, "assignees", lambda duty: None)
    monkeypatch.setattr(router, "personal_response", lambda duty, pid: "declined")
    assert router.needs_cover(db, SimpleNamespace(group_id=4)) is True


def test_count_scoped_to_editor_and_published_duties(monkeypatch):
    db = Mock()
    db.scalars.return_value = [True, False]
    monkeypatch.setattr(router, "is_superadmin", lambda *args: False)
    monkeypatch.setattr(router, "_global", lambda *args: False)
    ids = Mock(return_value=[8])
    monkeypatch.setattr(router, "roster_ids", ids)
    monkeypatch.setattr(router, "needs_cover", lambda db, duty: duty)
    service = SimpleNamespace(dao=SimpleNamespace(db=db), list_occurrences=Mock(return_value=[
        SimpleNamespace(series_id=12, original_date=date(2026, 11, 29))]))
    day = date(2026, 12, 1)
    assert router.dashboard_declines(day, day, SimpleNamespace(person_id=2), service) == {"count": 1}
    ids.assert_called_once_with(db, 2, write=True)
    sql = str(db.scalars.call_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "department_id IN (8)" in sql and "'published'" in sql
    assert "2026-11-29" in sql
    with pytest.raises(HTTPException):
        router.dashboard_declines(day, date(2026, 12, 31), SimpleNamespace(person_id=2), service)
