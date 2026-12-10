import re
import unicodedata
from typing import List, Optional

from fastapi import Depends

from fastapi_pagination import Page, Params
from fastapi_pagination.ext.sqlalchemy import paginate

from src.app.database import SessionLocal, get_db
from src.app.worship.models.database import models
from sqlalchemy import case, func, exc, or_


def _song_code_order():
    """Put a letter's numbered codes in numeric order without casting arbitrary text."""
    code = func.upper(func.trim(models.Song.code))
    numbered = code.regexp_match(r"^[A-Z][0-9]+$")
    digits = func.ltrim(func.substr(code, 2), "0")
    return (
        case((models.Song.code.is_(None), 1), (code == "", 1), else_=0),
        case((numbered, func.substr(code, 1, 1)), else_=code),
        case((numbered, func.length(digits)), else_=0),
        case((numbered, digits), else_=""),
        code,
        models.Song.id,
    )


class SongDAO:
    def __init__(self, db: SessionLocal = Depends(get_db)):
        self.db = db

    def get_all_songs(self, params: Params = Params(page=1, size=100), search: Optional[str] = None) -> Page[models.Song]:
        query = self.db.query(models.Song)
        term = (search or "").strip()
        if term:
            pattern = f"%{term}%"
            query = query.filter(or_(
                models.Song.name.ilike(pattern),
                models.Song.secondary_name.ilike(pattern),
                models.Song.code.ilike(pattern),
                models.Song.ccli_number.ilike(pattern),
            ))
        return paginate(query.order_by(*_song_code_order()), params)

    def get_all_songs_without_pagination(self) -> List[models.Song]:
        return self.db.query(models.Song).order_by(*_song_code_order())

    def get_song_by_id(self, id) -> models.Song:
        return self.db.query(models.Song).filter(models.Song.id == id).first()

    def create_song(self, song: models.Song):
        automatic = not song.code or not song.code.strip()
        attempts = 5 if automatic else 1
        for attempt in range(attempts):
            if automatic:
                song.code = self.get_next_code(song)
            code = song.code
            try:
                self.db.add(song)
                self.db.commit()
            except exc.IntegrityError as error:
                self.db.rollback()
                if self.get_song_by_code(code) is None:
                    raise
                if attempt + 1 == attempts:
                    raise ValueError("Song with that code already exists") from error
                # A concurrent creation took this code. The unique constraint
                # is authoritative; recalculate from committed rows and retry.
                continue
            self.db.refresh(song)
            return song

    def get_next_code(self, song: models.Song):
        if not song.name or not song.name.strip():
            raise ValueError("Song name is required")
        letters = unicodedata.normalize("NFKD", song.name)
        match = re.search(r"[A-Za-z]", letters)
        prefix = match.group().upper() if match else "X"
        codes = self.db.query(models.Song.code).filter(
            func.upper(models.Song.code).like(f"{prefix}%")
        ).all()
        max_number = 0
        for (code,) in codes:
            match = re.fullmatch(rf"{prefix}([0-9]+)", code.upper())
            if match:
                max_number = max(max_number, int(match.group(1)))
        return f"{prefix}{max_number + 1}"

    def create_sheet(self, sheet: models.Sheet):
        try:
            self.db.add(sheet)
            self.db.commit()
        except exc.IntegrityError:
            self.db.rollback()
            raise ValueError("Sheet with that type and key already exists")
        self.db.refresh(sheet)
        return sheet

    def get_song_by_code(self, code):
        return self.db.query(models.Song).filter(models.Song.code == code).first()

    def update_song(self, song_entity, update_values):
        if 'id' in update_values:
            del update_values['id']
        entity_to_update = self.db.query(models.Song).filter(models.Song.id == song_entity.id)
        entity_to_update.update(update_values)
        self.db.commit()
        return self.get_song_by_id(song_entity.id)

    def create_author(self, author_entity):
        try:
            self.db.add(author_entity)
            self.db.commit()
        except exc.IntegrityError:
            self.db.rollback()
            raise ValueError("Author with that name already exists")
        self.db.refresh(author_entity)
        return author_entity

    def update_author(self, author_entity, update_values):
        if 'id' in update_values:
            del update_values['id']
        entity_to_update = self.db.query(models.Author).filter(models.Author.id == author_entity.id)
        entity_to_update.update(update_values)
        self.db.commit()
        return self.get_author_by_id(author_entity.id)

    def get_all_authors(self):
        return self.db.query(models.Author).all()

    def get_author_by_id(self, id):
        return self.db.query(models.Author).filter(models.Author.id == id).first()

    def get_authors_by_ids(self, author_ids):
        return self.db.query(models.Author).filter(models.Author.id.in_(author_ids)).all()

    def get_existing_authors_for_song(self, song_id):
        return self.db.query(models.AuthorSong).filter(models.AuthorSong.song_id == song_id).all()

    def delete_author_song(self, id):
        self.db.query(models.AuthorSong).filter(models.AuthorSong.id == id).delete(synchronize_session=False)

    def create_author_song(self, song_entity, author):
        self.db.add(models.AuthorSong(
            song=song_entity,
            author=author
        ))

    def get_author_by_name(self, author_name):
        # ignore case
        return self.db.query(models.Author).filter(func.lower(models.Author.name) == func.lower(author_name)).first()

    def get_song_by_name(self, param):
        # ignore case
        return self.db.query(models.Song).filter(func.lower(models.Song.name) == func.lower(param)).first()
