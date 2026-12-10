import pytest
from pydantic import ValidationError

from src.app.events.models.events import NamedTemplateInput, NamedTemplateItem, PlanInput, PlanItemView, TemplateInput


def test_blank_song_can_be_saved_and_read_as_a_template_or_draft():
    items = [{"item_type": "song", "duration_minutes": 4}]
    assert NamedTemplateInput(name="Sunday", items=items).items[0].is_unfilled_song()
    assert TemplateInput(items=items).items[0].is_unfilled_song()
    assert PlanInput(status="draft", items=items).items[0].is_unfilled_song()
    assert NamedTemplateItem.model_validate(items[0]).is_unfilled_song()
    assert PlanItemView.model_validate(dict(items[0], id=1, position=0)).is_unfilled_song()


def test_final_plan_rejects_blank_song_slots_with_row_numbers():
    with pytest.raises(ValidationError, match="song rows 2, 4"):
        PlanInput(status="final", items=[
            {"item_type": "prayer"},
            {"item_type": "song"},
            {"item_type": "song", "song_id": 12},
            {"item_type": "song", "title": "  "},
        ])


def test_final_plan_still_allows_library_and_title_only_songs():
    result = PlanInput(status="final", items=[
        {"item_type": "song", "song_id": 12},
        {"item_type": "song", "title": "Opening hymn"},
    ])
    assert not any(item.is_unfilled_song() for item in result.items)
