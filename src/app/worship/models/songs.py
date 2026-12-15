# create pydantic models for songs
import re
from enum import Enum
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator
from src.app.media.models.media import ViewMediaItem

class SheetType(str, Enum):
    LYRICS = "LYRICS"
    GUITAR = "GUITAR"
    LEAD = "LEAD"
    PIANO = "PIANO"

_SCRIPTURE_REF_MAX = 100
_SCRIPTURE_SEPARATORS = re.compile(r"([:-])")
_BOOK_WORD = re.compile(r"[a-z]+", re.I)


def normalize_scripture_text(value: str) -> str:
    parts = _SCRIPTURE_SEPARATORS.split(value.replace("–", "-").replace("—", "-"))
    for i in range(1, len(parts), 2):
        parts[i - 1] = parts[i - 1].rstrip()
        parts[i + 1] = parts[i + 1].lstrip()
    return "".join(parts)


def _positive_scripture_number(value: str) -> bool:
    return bool(value) and value[0] in "123456789" and value.isdecimal()


def scripture_span(value: str):
    normalized = normalize_scripture_text(" ".join(value.split()))
    if len(normalized) > _SCRIPTURE_REF_MAX:
        return None
    book_and_chapter, colon, verses = normalized.partition(":")
    book, _, chapter = book_and_chapter.rpartition(" ")
    words = book.split()
    if words and words[0] in {"1", "2", "3"}:
        words = words[1:]
    if not words or not all(_BOOK_WORD.fullmatch(word) for word in words) or not _positive_scripture_number(chapter):
        return None
    if not colon:
        return book.casefold(), chapter, 1, float("inf")
    first, dash, last = verses.partition("-")
    if not _positive_scripture_number(first) or (dash and not _positive_scripture_number(last)):
        return None
    lo, hi = int(first), int(last or first)
    return (book.casefold(), chapter, lo, hi) if hi >= lo else None


def spans_overlap(left, right) -> bool:
    return bool(left and right and left[:2] == right[:2] and left[2] <= right[3] and right[2] <= left[3])


ClassificationKind = Literal["themes", "tags", "scripture_references"]


class SongLabelCount(BaseModel):
    label: str
    count: int


def label_reason_key(kind: str, label: str) -> tuple[str, str]:
    cleaned = " ".join(label.split())
    if kind == "scripture_references":
        cleaned = normalize_scripture_text(cleaned)
    return kind, cleaned.casefold()


class SongLabelReason(BaseModel):
    kind: ClassificationKind
    label: str = Field(min_length=1, max_length=100)
    reason: str = Field(default="", max_length=600)
    connection: Literal["direct_quote", "clear_allusion"] | None = None
    needs_review: bool = False

    @field_validator("reason")
    @classmethod
    def strip_reason(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def check_connection(self):
        if self.connection and (self.kind != "scripture_references" or not self.reason):
            raise ValueError("Scripture connection types require a Scripture reason.")
        return self


class SongClassification(BaseModel):
    tags: List[str] = Field(max_length=24)
    themes: List[str] = Field(max_length=24)
    scripture_references: List[str] = Field(max_length=24)

    @field_validator("tags", "themes", "scripture_references")
    @classmethod
    def clean_entries(cls, values: List[str], info):
        entries = []
        seen = set()
        for value in values:
            entry = " ".join(value.split())
            if info.field_name == "scripture_references":
                entry = normalize_scripture_text(entry)
            if not entry or len(entry) > 100:
                raise ValueError("Each entry must contain 1 to 100 characters.")
            if entry.casefold() not in seen:
                entries.append(entry)
                seen.add(entry.casefold())
        return entries


class SongClassificationUpdate(SongClassification):
    # Older clients save just the label arrays. Keep the reasons for unchanged labels.
    label_reasons: list[SongLabelReason] | None = Field(default=None, max_length=72)

    def labels_by_key(self):
        return {label_reason_key(kind, label): label
                for kind in ("themes", "tags", "scripture_references")
                for label in getattr(self, kind)}

    @model_validator(mode="after")
    def check_reasons(self):
        keys = [label_reason_key(entry.kind, entry.label) for entry in self.label_reasons or []]
        if len(set(keys)) != len(keys) or any(key not in self.labels_by_key() for key in keys):
            raise ValueError("Each reason must belong to a distinct label on this song.")
        return self


class CreateSong(BaseModel):
    code: Optional[str] = Field(None, title="The code of the song")
    name: Optional[str] = Field(None, title="The name of the song")
    secondary_name: Optional[str] = Field(None, title="The secondary name of the song")
    song_key: Optional[str] = Field(None, title="The key of the song")
    style: Optional[str] = Field(None, title="The style of the song")
    tempo: Optional[str] = Field(None, title="The tempo of the song")
    ccli_number: Optional[str] = Field(None, title="The ccli number of the song")
    video_link: Optional[str] = Field(None, title="The video link of the song")
    author_ids: Optional[List[int]] = Field(None, title="The list of ids of the Authors who wrote this song")

class CreateSheet(BaseModel):
    type: Optional[SheetType] = Field(None, title="The type of the sheet")
    song_id: Optional[int] = Field(None, title="The song id of the sheet")
    sheet_key: Optional[str] = Field(None, title="The key of the sheet")
    media_item_id: Optional[int] = Field(None, title="The media item id of the sheet")

class ViewSheet(BaseModel):
    id: Optional[int] = Field(None, title="The id of the sheet")
    type: Optional[SheetType] = Field(None, title="The type of the sheet")
    sheet_key: Optional[str] = Field(None, title="The key of the sheet")
    song_id: Optional[int] = Field(None, title="The song id of the sheet")
    media_item: Optional[ViewMediaItem] = Field(None, title="The media item of the sheet")

class CreateAuthor(BaseModel):
    name: Optional[str] = Field(None, title="The name of the author")

class ViewAuthor(BaseModel):
    id: Optional[int] = Field(None, title="The id of the author")
    name: Optional[str] = Field(None, title="The name of the author")

class ViewSong(BaseModel):
    id: Optional[int] = Field(None, title="The id of the song")
    code: Optional[str] = Field(None, title="The code of the song")
    name: Optional[str] = Field(None, title="The name of the song")
    secondary_name: Optional[str] = Field(None, title="The secondary name of the song")
    song_key: Optional[str] = Field(None, title="The key of the song")
    style: Optional[str] = Field(None, title="The style of the song")
    tempo: Optional[str] = Field(None, title="The tempo of the song")
    ccli_number: Optional[str] = Field(None, title="The ccli number of the song")
    video_link: Optional[str] = Field(None, title="The video link of the song")
    sheets: Optional[List[ViewSheet]] = Field(None, title="The sheets of the song")
    authors: List[ViewAuthor] = Field([], title="A list of authors")
    tags: List[str] = Field(default_factory=list)
    themes: List[str] = Field(default_factory=list)
    scripture_references: List[str] = Field(default_factory=list)
    label_reasons: list[SongLabelReason] = Field(default_factory=list)
