from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import json
from threading import BoundedSemaphore, Lock
from time import monotonic

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, HTTPException
from pypdf.errors import PdfReadError
from sqlalchemy.orm import selectinload

from src.app.media.services.mediaService import MediaService
from src.app.worship.daos.songDAO import SongDAO
from src.app.worship.models.database.models import Song, Sheet
from src.app.worship.models.songs import SheetType
from src.app.worship.services.bookletPdf import InvalidBookletPdf, build_pdf

MAX_SONGS = 40
MAX_INPUT_BYTES = 24 * 1024 * 1024
CACHE_BYTES = 32 * 1024 * 1024
CACHE_ENTRIES = 24
CACHE_SECONDS = 3600
LAYOUT_VERSION = 1


@dataclass(frozen=True)
class BookletSong:
    song_id: int | None
    title: str
    key: str | None = None


def normalize_key(value):
    return (value or "").strip().replace("♯", "#").replace("♭", "b").casefold()


def select_sheet(sheets, kind, key):
    choices = [sheet for sheet in sheets if sheet.type == kind and sheet.media_item is not None]
    expected = normalize_key(key)
    direct = [sheet for sheet in choices if expected and normalize_key(sheet.sheet_key) == expected]
    if len(direct) == 1:
        return direct[0]
    if not direct and len(choices) == 1 and (not expected or kind == SheetType.LYRICS):
        return choices[0]
    return None


def cache_key(kind, title, parts):
    return sha256(json.dumps([LAYOUT_VERSION, kind, title, parts], ensure_ascii=False,
                             separators=(",", ":")).encode()).hexdigest()


class BookletCache:
    def __init__(self, max_bytes=CACHE_BYTES, max_entries=CACHE_ENTRIES, ttl=CACHE_SECONDS, now=monotonic):
        self._entries = OrderedDict()
        self._total = 0
        self._lock = Lock()
        self.max_bytes, self.max_entries, self.ttl, self.now = max_bytes, max_entries, ttl, now

    def _remove(self, key):
        self._total -= len(self._entries.pop(key)[1])

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if self.now() >= entry[0]:
                self._remove(key)
                return None
            self._entries.move_to_end(key)
            return entry[1]

    def put(self, key, contents):
        if len(contents) > self.max_bytes:
            return
        with self._lock:
            if key in self._entries:
                self._remove(key)
            self._entries[key] = (self.now() + self.ttl, contents)
            self._total += len(contents)
            while self._total > self.max_bytes or len(self._entries) > self.max_entries:
                self._remove(next(iter(self._entries)))


booklet_cache = BookletCache()
# Bound expensive work per Render process; hits never wait for a generator.
generation_slots = BoundedSemaphore(1)


class BookletService:
    def __init__(self, songs: SongDAO = Depends(SongDAO), media: MediaService = Depends(MediaService)):
        self.songs, self.media = songs, media

    def _get_songs(self, ids):
        return {song.id: song for song in self.songs.db.query(Song)
                .options(selectinload(Song.sheets).selectinload(Sheet.media_item))
                .filter(Song.id.in_(ids)).all()}

    def _read(self, media, limit):
        if media.store == "local":
            with open(media.address, "rb") as file:
                return file.read(limit + 1)
        if media.store == "s3":
            obj = self.media.s3Utils.get_file(media.filename)
            body = obj["Body"]
            try:
                if obj.get("ContentLength", 0) > limit:
                    raise HTTPException(413, "The selected song sheets exceed the booklet size limit.")
                return body.read(limit + 1)
            finally:
                body.close()
        raise OSError("Unknown song sheet store")

    def render(self, entries, kind, title, allow_partial, *, hide_unknown=False):
        if not 1 <= len(entries) <= MAX_SONGS:
            raise HTTPException(422, f"Choose between 1 and {MAX_SONGS} songs.")
        songs = self._get_songs({item.song_id for item in entries if item.song_id})
        manifest, sources, missing = [], [], []
        for position, item in enumerate(entries, 1):
            song = songs.get(item.song_id)
            if song is None and hide_unknown:
                raise HTTPException(404, "A selected song could not be found.")
            key = item.key or (song.song_key if song else None)
            sheet = select_sheet(song.sheets, kind, key) if song else None
            document = sheet.media_item if sheet else None
            manifest.append([item.song_id, normalize_key(key), sheet.id if sheet else None,
                             sheet.sheet_key if sheet else None, document.id if document else None])
            if document is None:
                label = (song.name if song else item.title) or "Song to be chosen"
                detail = f" ({key})" if key and kind != SheetType.LYRICS else ""
                missing.append(f"{position}. {label}{detail}")
            else:
                sources.append(document)
        if missing and (not allow_partial or not sources):
            raise HTTPException(409, {"missing": missing, "available": len(sources)},
                                headers={"Cache-Control": "private, no-store"})

        token = cache_key(kind, title, manifest)
        result = booklet_cache.get(token)
        if result is not None:
            return result
        if not generation_slots.acquire(blocking=False):
            raise HTTPException(503, "Another booklet is being prepared. Try again shortly.",
                                headers={"Retry-After": "2", "Cache-Control": "private, no-store"})
        try:
            result = booklet_cache.get(token)
            if result is not None:
                return result
            files, read, size = [], {}, 0
            try:
                for doc in sources:
                    if doc.id not in read:
                        read[doc.id] = self._read(doc, MAX_INPUT_BYTES - size)
                    data = read[doc.id]
                    size += len(data)
                    if size > MAX_INPUT_BYTES:
                        raise HTTPException(413, "The selected song sheets exceed the booklet size limit.")
                    files.append(data)
                result = build_pdf(files, title)
            except (InvalidBookletPdf, PdfReadError, ValueError, RecursionError) as error:
                raise HTTPException(422, "A selected PDF could not be included, or the booklet is too large.") from error
            except (BotoCoreError, ClientError, OSError) as error:
                raise HTTPException(503, "Could not read an original song sheet. Try again shortly.") from error
            if len(result) > MAX_INPUT_BYTES:
                raise HTTPException(413, "The generated booklet exceeds the size limit.")
            booklet_cache.put(token, result)
            return result
        finally:
            generation_slots.release()
