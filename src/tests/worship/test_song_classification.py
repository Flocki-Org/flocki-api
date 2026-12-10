import pytest
from pydantic import ValidationError

from src.app.worship.models.songs import SongClassification


def test_entries_are_normalized_without_losing_display_casing():
    classification = SongClassification(
        themes=[" Christ   Alone ", "christ alone", "Resurrection"],
        tags=[" Easter ", "EASTER"],
        scripture_references=["John 10:27–29", "John 10:27-29", "Romans 8:1"],
    )
    assert classification.themes == ["Christ Alone", "Resurrection"]
    assert classification.tags == ["Easter"]
    assert classification.scripture_references == ["John 10:27-29", "Romans 8:1"]


@pytest.mark.parametrize("tags", [[" "], ["x" * 101], [str(n) for n in range(25)]])
def test_invalid_entries_are_rejected(tags):
    with pytest.raises(ValidationError):
        SongClassification(tags=tags, themes=[], scripture_references=[])
