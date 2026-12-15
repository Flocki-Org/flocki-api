from datetime import date
from urllib.parse import parse_qs, urlsplit
import re

from pydantic import BaseModel, Field, field_validator


class SeriesInput(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    bible_book: str | None = Field(None, max_length=80)
    description: str | None = Field(None, max_length=4000)


class ServiceLink(BaseModel):
    series_id: int = Field(gt=0)
    original_date: date


class SermonInput(BaseModel):
    service: ServiceLink | None = None
    title: str = Field(min_length=1, max_length=240)
    passage: str | None = Field(None, max_length=240)
    preacher_id: int | None = Field(None, gt=0)
    preacher_name: str | None = Field(None, max_length=200)
    series_id: int | None = Field(None, gt=0)
    service_notes: str | None = Field(None, max_length=12000)
    summary: str | None = Field(None, max_length=5000)
    youtube_url: str | None = Field(None, max_length=500)
    revision: int | None = Field(None, gt=0)

    @field_validator("youtube_url")
    @classmethod
    def youtube_watch_link(cls, value):
        if not value or not value.strip():
            return None
        url = urlsplit(value.strip())
        parts = url.path.strip("/").split("/")
        if url.scheme != "https" or url.username or url.password or url.port is not None:
            raise ValueError("Enter a YouTube video URL starting with https://")
        if url.hostname == "youtu.be" and len(parts) == 1:
            video = parts[0]
        elif url.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
            if parts == ["watch"]:
                video = parse_qs(url.query).get("v", [""])[0]
            elif len(parts) == 2 and parts[0] in {"shorts", "live", "embed"}:
                video = parts[1]
            else:
                video = ""
        else:
            video = ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
            raise ValueError("Enter a link to a YouTube video")
        return "https://www.youtube.com/watch?v=" + video


class PrivateNotes(BaseModel):
    outline: str | None = Field(None, max_length=50000)
    manuscript: str | None = Field(None, max_length=200000)


class ShareStatus(BaseModel):
    ready: bool
