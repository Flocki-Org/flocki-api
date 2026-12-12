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


def test_single_word_service_theme_prioritizes_tagged_title_match_in_preview():
    mercy_song = song(35, 'His Mercy Is More', themes=['Mercy'])
    other_matches = [song(n, f'A song {n}', themes=['Mercy']) for n in range(1, 10)]
    songs = [*other_matches, mercy_song]
    scores = {entry.id: 105 for entry in songs}
    focus = ServiceSongFocus(theme='Mercy')
    ranked = rank_service_songs(songs, focus, lyric_scores=scores)
    assert ranked[0].id == 35
    assert ranked[0].title_match
    assert ranked[0].matched_themes == ['Mercy']
    assert all(entry.id != 35 for entry in rank_service_songs(
        songs, ServiceSongFocus(theme='Mercy', exclude_song_ids=[35]), lyric_scores=scores,
    ))


def test_service_theme_title_match_respects_word_boundaries_and_secondary_name():
    alias = song(1, 'A hymn')
    alias.secondary_name = 'A Song of Mercy'
    result = rank_service_songs([song(2, 'Mercyful'), alias], ServiceSongFocus(theme='Mercy'))
    assert [entry.id for entry in result] == [1]


def test_context_explanations_include_only_matched_labels_and_actual_lyric_terms():
    from unittest.mock import Mock

    from src.app.worship.services.service_song_suggestions import suggest_service_songs

    matches = song(1, "A hymn", themes=["Kingdom of God", "Adoration"], tags=["Sending"],
                   scripture=["Psalm 2:8", "Psalm 23:1"])
    lyric_only = song(2, "Another hymn", themes=["Grace"])
    dao = Mock()
    dao.get_service_song_candidates.return_value = [matches, lyric_only]
    dao.service_lyric_hits.return_value = {2: (105, ["kingdom"])}
    dao.get_service_song_label_reasons.return_value = {
        1: [
            {"kind": "themes", "label": "Kingdom of God", "reason": "The chorus praises Christ as King."},
            {"kind": "themes", "label": "Adoration", "reason": "Not relevant to this service."},
            {"kind": "scripture_references", "label": "Psalm 2:8", "connection": "clear_allusion",
             "reason": "The song pictures the nations as Christ's inheritance."},
        ],
    }
    ranked = suggest_service_songs(dao, ServiceSongFocus(theme="Kingdom of God", passage="Psalm 2:7-9"))
    assert [(m.source, m.kind, m.label) for m in ranked[0].service_matches] == [
        ("theme", "themes", "Kingdom of God"), ("passage", "scripture_references", "Psalm 2:8")
    ]
    assert ranked[0].service_matches[0].reason == "The chorus praises Christ as King."
    assert ranked[0].service_matches[1].connection == "clear_allusion"
    assert [(m.source, m.kind, m.label) for m in ranked[1].service_matches] == [("theme", "lyrics", "kingdom")]
    dao.get_service_song_label_reasons.assert_called_once_with([1, 2])


def test_sermon_title_reports_matching_classification_not_song_title():
    match = song(1, "A hymn", tags=["Good Friday", "Sending"])
    ranked = rank_service_songs([match], ServiceSongFocus(sermon_title="A Good Friday meditation"))
    assert [(m.source, m.kind, m.label) for m in ranked[0].service_matches] == [
        ("sermon_title", "tags", "Good Friday")
    ]
