from types import SimpleNamespace

from src.app.worship.services.service_song_suggestions import ServiceSongFocus, rank_service_songs


def song(id, name, themes=(), tags=(), scripture=()):
    return SimpleNamespace(id=id, name=name, code=None, secondary_name=None, song_key=None,
                           themes=list(themes), tags=list(tags), scripture_references=list(scripture))


def test_scripture_overlap_beats_labels_and_does_not_match_neighboring_verses():
    songs = [
        song(3, "Title only: Steadfast Love"),
        song(2, "Theme match", themes=["Assurance"]),
        song(4, "Neighboring verse", scripture=["John 10:29"]),
        song(1, "Verse match", scripture=["John 10:23–28"]),
    ]
    result = rank_service_songs(songs, ServiceSongFocus(theme=" assurance ", passage="John 10:28", sermon_title="Steadfast Love"))
    assert [entry.id for entry in result] == [1, 2, 3]
    assert result[0].matched_scripture == ["John 10:23–28"]
    assert result[1].matched_themes == ["Assurance"]
    assert result[2].title_match


def test_tag_only_title_only_empty_and_limit():
    includes = song(1, "Come Behold", tags=["Good Friday"])
    generic = song(2, "We Come")
    assert rank_service_songs([includes, generic], ServiceSongFocus()) == []
    assert [entry.id for entry in rank_service_songs([includes, generic], ServiceSongFocus(theme="Good Friday"))] == [1]
    assert [entry.id for entry in rank_service_songs([includes, generic], ServiceSongFocus(sermon_title="Come Behold the King"))] == [1]
    assert len(rank_service_songs([song(n, str(n), themes=["Grace"]) for n in range(20)], ServiceSongFocus(theme="Grace"))) == 6


def test_title_will_not_recommend_on_a_generic_one_word_title_fragment():
    assert rank_service_songs([song(1, "Amazing Grace")], ServiceSongFocus(sermon_title="Grace")) == []


def test_lyrics_fill_remaining_matches_without_recommending_planned_songs():
    songs = [
        song(1, "Already planned", themes=["Assurance"], scripture=["Romans 8:1-3"]),
        song(2, "Same passage", scripture=["Romans 8:2"]),
        song(3, "Lyrics only"),
        song(4, "Unmatched"),
    ]
    focus = ServiceSongFocus(theme="Assurance", passage="Romans 8:2", exclude_song_ids=[1])
    results = rank_service_songs(songs, focus, limit=2, lyric_scores={1: 105, 3: 105})
    assert [entry.id for entry in results] == [2, 3]
    assert not results[0].lyric_match and results[1].lyric_match


def test_lyric_terms_prioritize_phrases_ignore_passage_numbers_and_are_bounded():
    from src.app.worship.services.service_song_suggestions import lyric_focus_terms

    focus = ServiceSongFocus(theme="Steadfast Love", sermon_title="Walking in righteousness with Christ",
                             passage="Romans 8:2")
    assert lyric_focus_terms(focus) == [
        "steadfast love", "walking in righteousness with christ", "steadfast", "love",
    ]
    assert lyric_focus_terms(ServiceSongFocus(passage="Romans 8:2")) == []


def test_theme_matches_a_song_title_without_a_pdf_or_tags():
    result = rank_service_songs([song(1, "Rock of Ages")], ServiceSongFocus(theme="Rock of Ages"))
    assert len(result) == 1 and result[0].title_match
