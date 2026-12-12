"""Rank existing song classifications and private lyric-index matches."""
import re
from typing import Literal

from pydantic import BaseModel, Field

from src.app.worship.services.lyric_index import normalize
from src.app.worship.services.lyric_search import MAX_TERMS
from src.app.worship.models.songs import SongClassification, label_reason_key, normalize_scripture_text, scripture_span, spans_overlap


class ServiceSongFocus(BaseModel):
    theme: str = Field("", max_length=120)
    sermon_title: str = Field("", max_length=240)
    passage: str = Field("", max_length=240)
    exclude_song_ids: list[int] = Field(default_factory=list, max_length=2000)


class ServiceSongMatch(BaseModel):
    source: Literal["theme", "sermon_title", "passage"]
    kind: Literal["themes", "tags", "scripture_references", "song_title", "lyrics"]
    label: str
    reason: str | None = None
    connection: Literal["direct_quote", "clear_allusion"] | None = None
    needs_review: bool = False


class SuggestedSong(SongClassification):
    id: int
    name: str
    code: str | None = None
    secondary_name: str | None = None
    song_key: str | None = None
    matched_themes: list[str] = Field(default_factory=list)
    matched_tags: list[str] = Field(default_factory=list)
    matched_scripture: list[str] = Field(default_factory=list)
    title_match: bool = False
    lyric_match: bool = False
    service_matches: list[ServiceSongMatch] = Field(default_factory=list)


_STOP = frozenset("a an and as at by for from he his how i in is it me my no of on or our so that the their them to us was we what when who will with you your".split())


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def normal(text: str) -> str:
    return " ".join(words(text))


def reference_matches(left: str, right: str) -> bool:
    a = normalize_scripture_text(" ".join(left.split()))
    b = normalize_scripture_text(" ".join(right.split()))
    return bool(a and b and (a.casefold() == b.casefold() or spans_overlap(scripture_span(a), scripture_span(b))))


def lyric_focus_sources(focus: ServiceSongFocus) -> dict[str, list[str]]:
    """Search focused phrases plus a few meaningful words, not entire sermon titles or verse numbers."""
    omit = _STOP | {"god", "lord", "jesus", "christ", "song", "sermon", "service", "about",
                    "life", "living", "today", "sunday", "morning", "evening"}
    phrases, keywords = [], []
    for source, field in (("theme", focus.theme), ("sermon_title", focus.sermon_title)):
        tokens = normalize(field).split()
        meaningful = [word for word in tokens if len(word) >= 4 and word not in omit and not word.isdecimal()]
        if meaningful and len(tokens) <= MAX_TERMS:
            phrases.append((" ".join(tokens), source))
        keywords.extend((word, source) for word in meaningful)
    ordered = {}
    for term, source in [*phrases, *keywords]:
        sources = ordered.setdefault(term, [])
        if source not in sources:
            sources.append(source)
    return dict(list(ordered.items())[:4])


def lyric_focus_terms(focus: ServiceSongFocus) -> list[str]:
    return list(lyric_focus_sources(focus))


def suggest_service_songs(dao, focus: ServiceSongFocus) -> list[SuggestedSong]:
    lyric_sources = lyric_focus_sources(focus)
    lyric_hits = dao.service_lyric_hits(list(lyric_sources), focus.exclude_song_ids)
    suggestions = rank_service_songs(
        dao.get_service_song_candidates(), focus,
        lyric_scores={song_id: score for song_id, (score, _) in lyric_hits.items()},
    )
    reason_rows = dao.get_service_song_label_reasons([song.id for song in suggestions])
    for song in suggestions:
        saved = {label_reason_key(entry["kind"], entry["label"]): entry
                 for entry in reason_rows.get(song.id, [])}
        for match in song.service_matches:
            entry = saved.get(label_reason_key(match.kind, match.label))
            if entry:
                match.reason = entry.get("reason") or None
                match.connection = entry.get("connection")
                match.needs_review = bool(entry.get("needs_review"))
        # Use terms actually matched by the lyric index, not arbitrary song labels.
        if not song.service_matches and song.lyric_match:
            _, terms = lyric_hits[song.id]
            song.service_matches.extend(
                ServiceSongMatch(source=source, kind="lyrics", label=term)
                for term in lyric_sources if term in terms for source in lyric_sources[term]
            )
    return suggestions


def rank_service_songs(songs, focus: ServiceSongFocus, limit: int = 6, *, lyric_scores=None) -> list[SuggestedSong]:
    theme = normal(focus.theme)
    sermon = normal(focus.sermon_title)
    title_words = set(words(sermon)) - _STOP
    passages = re.split(r"[;,\n]", focus.passage)
    ranked = []
    excluded = set(focus.exclude_song_ids)
    lyric_scores = lyric_scores or {}
    for song in songs:
        if not song.name or song.id in excluded:
            continue
        themes, tags, references = song.themes or [], song.tags or [], song.scripture_references or []
        def theme_match(label):
            val = normal(label)
            return bool(theme and val and (val == theme or f" {val} " in f" {theme} "))
        matched_themes = [label for label in themes if theme_match(label)]
        matched_tags = [label for label in tags if theme_match(label)]
        matched_scripture = [ref for ref in references if any(reference_matches(passage, ref) for passage in passages)]
        sources = [("song_title", title) for title in (song.name, song.secondary_name) if title]
        song_titles = [normal(label) for _, label in sources]
        exact_theme_title = bool(theme and theme in song_titles)
        theme_title_hits = [label for _, label in sources if theme and f" {theme} " in f" {normal(label)} "]
        strong_theme_match = bool(theme_title_hits and (matched_themes or matched_tags))
        matches = [
            *(ServiceSongMatch(source="theme", kind="themes", label=label) for label in matched_themes),
            *(ServiceSongMatch(source="theme", kind="tags", label=label) for label in matched_tags),
            *(ServiceSongMatch(source="passage", kind="scripture_references", label=label) for label in matched_scripture),
            *(ServiceSongMatch(source="theme", kind="song_title", label=label) for label in theme_title_hits),
        ]
        sermon_hits = []
        if title_words:
            for kind, source in [*sources, *(("themes", label) for label in themes),
                                 *(("tags", label) for label in tags)]:
                phrase = normal(source)
                tokens = set(words(phrase)) - _STOP
                if tokens and (phrase == sermon or (len(tokens) >= 2 and tokens <= title_words)
                               or (len(title_words) >= 2 and title_words <= tokens)
                               or (kind != "song_title" and tokens == title_words)):
                    sermon_hits.append(ServiceSongMatch(source="sermon_title", kind=kind, label=source))
        matches.extend(sermon_hits)
        title_match = bool(theme_title_hits or sermon_hits)
        lyric_score = lyric_scores.get(song.id, 0)
        score = (
            exact_theme_title, bool(matched_scripture and (matched_themes or strong_theme_match)),
            strong_theme_match, bool(matched_scripture), bool(matched_themes), bool(matched_tags),
            title_match, lyric_score,
        )
        if any(score):
            rank = tuple(-int(x) for x in score)
            ranked.append((rank, song.name.casefold(), song.id, SuggestedSong(
                id=song.id, name=song.name, code=song.code, secondary_name=song.secondary_name,
                song_key=song.song_key, themes=themes, tags=tags, scripture_references=references,
                matched_themes=matched_themes, matched_tags=matched_tags,
                matched_scripture=matched_scripture, title_match=title_match, lyric_match=bool(lyric_score),
                service_matches=matches)))
    return [entry[-1] for entry in sorted(ranked, key=lambda entry: entry[:3])[:limit]]
