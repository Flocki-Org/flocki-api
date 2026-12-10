"""Deterministic matches for the service planner. No lyrics or external calls."""
import re

from pydantic import BaseModel, Field

from src.app.worship.models.songs import SongClassification, normalize_scripture_text, scripture_span, spans_overlap


class ServiceSongFocus(BaseModel):
    theme: str = Field("", max_length=120)
    sermon_title: str = Field("", max_length=240)
    passage: str = Field("", max_length=240)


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


_STOP = frozenset("a an and as at by for from he his how i in is it me my no of on or our so that the their them to us was we what when who will with you your".split())


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def normal(text: str) -> str:
    return " ".join(words(text))


def reference_matches(left: str, right: str) -> bool:
    a = normalize_scripture_text(" ".join(left.split()))
    b = normalize_scripture_text(" ".join(right.split()))
    return bool(a and b and (a.casefold() == b.casefold() or spans_overlap(scripture_span(a), scripture_span(b))))


def rank_service_songs(songs, focus: ServiceSongFocus, limit: int = 6) -> list[SuggestedSong]:
    theme = normal(focus.theme)
    sermon = normal(focus.sermon_title)
    title_words = set(words(sermon)) - _STOP
    passages = re.split(r"[;,\n]", focus.passage)
    ranked = []
    for song in songs:
        if not song.name:
            continue
        themes, tags, references = song.themes or [], song.tags or [], song.scripture_references or []
        def theme_match(label):
            val = normal(label)
            return bool(theme and val and (val == theme or f" {val} " in f" {theme} "))
        matched_themes = [label for label in themes if theme_match(label)]
        matched_tags = [label for label in tags if theme_match(label)]
        matched_scripture = [ref for ref in references if any(reference_matches(passage, ref) for passage in passages)]
        title_sources = [song.name, song.secondary_name or "", *themes, *tags]
        title_match = False
        if title_words:
            for source in title_sources:
                phrase = normal(source)
                tokens = set(words(phrase)) - _STOP
                if tokens and (phrase == sermon or (len(tokens) >= 2 and tokens <= title_words)
                               or (len(title_words) >= 2 and title_words <= tokens)
                               or (source in (*themes, *tags) and tokens == title_words)):
                    title_match = True
                    break
        score = (bool(matched_scripture), bool(matched_themes), bool(matched_tags), title_match)
        if any(score):
            rank = tuple(-int(x) for x in score)
            ranked.append((rank, song.name.casefold(), song.id, SuggestedSong(
                id=song.id, name=song.name, code=song.code, secondary_name=song.secondary_name,
                song_key=song.song_key, themes=themes, tags=tags, scripture_references=references,
                matched_themes=matched_themes, matched_tags=matched_tags,
                matched_scripture=matched_scripture, title_match=title_match)))
    return [entry[-1] for entry in sorted(ranked, key=lambda entry: entry[:3])[:limit]]
