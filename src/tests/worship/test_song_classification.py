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


def test_reason_matches_normalized_scripture_range():
    from src.app.worship.models.songs import SongClassificationUpdate
    result = SongClassificationUpdate(themes=[], tags=[], scripture_references=["John 10:27–29"],
        label_reasons=[dict(kind="scripture_references", label="john 10:27 - 29",
                            reason="The closing verse echoes the promise of lasting security.", connection="clear_allusion")])
    assert result.label_reasons[0].connection == "clear_allusion"


@pytest.mark.parametrize("entries", [
    [dict(kind="tags", label="Easter", reason="It tells of the resurrection.")],
    [dict(kind="themes", label="Grace"), dict(kind="themes", label="GRACE")],
    [dict(kind="themes", label="Grace", reason="A gift.", connection="direct_quote")],
])
def test_reasons_reject_unlinked_duplicate_and_non_scripture_connections(entries):
    from src.app.worship.models.songs import SongClassificationUpdate
    with pytest.raises(ValidationError):
        SongClassificationUpdate(themes=["Grace"], tags=[], scripture_references=[], label_reasons=entries)


def test_legacy_edits_keep_matching_reasons_and_prune_removed_labels():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from src.app.worship.models.songs import SongClassificationUpdate
    from src.app.worship.services.songService import SongService
    dao, factory = Mock(), Mock()
    song = SimpleNamespace(label_reasons=[
        {"kind": "themes", "label": "Grace", "reason": "Salvation is presented as a gift."},
        {"kind": "tags", "label": "Christmas", "reason": "It tells of Christ's birth."},
    ])
    dao.get_song_by_id.return_value = song
    service = SongService(factory, dao)
    service.update_classification(42, SongClassificationUpdate(themes=["GRACE"], tags=[], scripture_references=[]))
    assert dao.update_song.call_args.args[1]["label_reasons"] == [
        {"kind": "themes", "label": "GRACE", "reason": "Salvation is presented as a gift."},
    ]
