"""Rank existing song classifications and private lyric-index matches."""
import re

from pydantic import BaseModel, Field

from src.app.worship.services.lyric_index import normalize
from src.app.worship.services.lyric_search import MAX_TERMS
from src.app.worship.models.songs import SongClassification, normalize_scripture_text, scripture_span, spans_overlap


class ServiceSongFocus(BaseModel):
    theme: str = Field("", max_length=120)
    sermon_title: str = Field("", max_length=240)
    passage: str = Field("", max_length=240)
    exclude_song_ids: list[int] = Field(default_factory=list, max_length=2000)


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


_STOP = frozenset("a an and as at by for from he his how i in is it me my no of on or our so that the their them to us was we what when who will with you your".split())


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def normal(text: str) -> str:
    return " ".join(words(text))


def reference_matches(left: str, right: str) -> bool:
    a = normalize_scripture_text(" ".join(left.split()))
    b = normalize_scripture_text(" ".join(right.split()))
    return bool(a and b and (a.casefold() == b.casefold() or spans_overlap(scripture_span(a), scripture_span(b))))


def lyric_focus_terms(focus: ServiceSongFocus) -> list[str]:
    """Search focused phrases plus a few meaningful words, not entire sermon titles or verse numbers."""
    omit = _STOP | {"god", "lord", "jesus", "christ", "song", "sermon", "service", "about",
                    "life", "living", "today", "sunday", "morning", "evening"}
    phrases, keywords = [], []
    for field in (focus.theme, focus.sermon_title):
        tokens = normalize(field).split()
        meaningful = [word for word in tokens if len(word) >= 4 and word not in omit and not word.isdecimal()]
        if meaningful and len(tokens) <= MAX_TERMS:
            phrases.append(" ".join(tokens))
        keywords.extend(meaningful)
    return list(dict.fromkeys([*phrases, *keywords]))[:4]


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
        title_sources = [song.name, song.secondary_name or "", *themes, *tags]
        song_titles = [normal(song.name), normal(song.secondary_name or "")]
        exact_theme_title = bool(theme and theme in song_titles)
        theme_in_title = bool(theme and any(f" {theme} " in f" {title} " for title in song_titles))
        # A whole-word title hit is especially strong when the song is also tagged with that theme.
        strong_theme_match = theme_in_title and bool(matched_themes or matched_tags)
        title_match = theme_in_title
        if title_words and not title_match:
            for source in title_sources:
                phrase = normal(source)
                tokens = set(words(phrase)) - _STOP
                if tokens and (phrase == sermon or (len(tokens) >= 2 and tokens <= title_words)
                               or (len(title_words) >= 2 and title_words <= tokens)
                               or (source in (*themes, *tags) and tokens == title_words)):
                    title_match = True
                    break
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
                matched_scripture=matched_scripture, title_match=title_match, lyric_match=bool(lyric_score))))
    return [entry[-1] for entry in sorted(ranked, key=lambda entry: entry[:3])[:limit]]
