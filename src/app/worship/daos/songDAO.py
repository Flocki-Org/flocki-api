import re
import unicodedata
from datetime import date
from typing import List, Optional

from src.app.events.daos.eventDAO import EventDAO, three_month_window_start

from fastapi import Depends

from fastapi_pagination import Page, Params
from fastapi_pagination.ext.sqlalchemy import paginate

from src.app.database import SessionLocal, get_db
from src.app.worship.models.database import models
from sqlalchemy import String, case, cast, false, func, exc, literal, or_, select, union_all
from src.app.worship.services.lyric_search import MAX_QUERY, ranked_lyrics
from src.app.worship.models.songs import normalize_scripture_text, scripture_span, spans_overlap


def _contains(value, needle):
    escaped = needle.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return value.ilike(f"%{escaped}%", escape="!")


def _song_code_order(descending=False):
    """Put a letter's numbered codes in numeric order without casting arbitrary text."""
    code = func.upper(func.trim(models.Song.code))
    numbered = code.regexp_match(r"^[A-Z][0-9]+$")
    digits = func.ltrim(func.substr(code, 2), "0")
    direction = _direction(descending)
    keys = (
        case((numbered, func.substr(code, 1, 1)), else_=code),
        case((numbered, func.length(digits)), else_=0),
        case((numbered, digits), else_=""),
        code,
    )
    return (case((code.is_(None), 1), (code == "", 1), else_=0),
            *(direction(key) for key in keys), models.Song.id.asc())


def _direction(descending):
    return lambda column: column.desc() if descending else column.asc()


def _text_order(column, descending):
    value = func.nullif(func.lower(func.trim(column)), "")
    return _direction(descending)(value).nullslast()


def _ccli_order(descending):
    value = func.nullif(func.trim(models.Song.ccli_number), "")
    numeric = value.regexp_match(r"^[0-9]+$")
    digits = func.ltrim(value, "0")
    direction = _direction(descending)
    return (
        case((value.is_(None), 2), (numeric, 0), else_=1),
        direction(case((numeric, func.length(digits)), else_=0)),
        direction(case((numeric, digits), else_=func.lower(value))),
    )


class SongDAO:
    def __init__(self, db: SessionLocal = Depends(get_db)):
        self.db = db

    def _classification_label(self, kind: str):
        column = {"themes": models.Song.themes, "tags": models.Song.tags,
                  "scripture_references": models.Song.scripture_references}[kind]
        if self.db.get_bind().dialect.name == "postgresql":
            return func.jsonb_array_elements_text(column).column_valued("label", joins_implicitly=True)
        return func.json_each(column).table_valued("value", joins_implicitly=True).c.value

    def classification_label_counts(self, kind: str):
        label = self._classification_label(kind)
        folded = func.lower(label)
        count = func.count(func.distinct(models.Song.id))
        return (self.db.query(func.min(label), count).select_from(models.Song)
                .filter(label.isnot(None), label != "")
                .group_by(folded).order_by(count.desc(), folded).all())

    def suggest_classification_labels(self, kind: str, term: str) -> list[str]:
        label = self._classification_label(kind)
        folded = func.lower(label)
        query = (self.db.query(func.min(label)).select_from(models.Song)
                 .filter(_contains(label, term)).group_by(folded).order_by(folded).limit(10))
        return [value for (value,) in query]

    def get_all_songs(
        self, params: Params = Params(page=1, size=100), search: Optional[str] = None,
        sort_by: str = "code", sort_direction: str = "asc", *, today: Optional[date] = None,
        classification_kind: Optional[str] = None, classification_label: Optional[str] = None, search_scope: str = "library",
    ) -> Page[models.Song]:
        query = self.db.query(models.Song)
        if classification_kind and classification_label:
            label = self._classification_label(classification_kind)
            matching = self.db.query(models.Song.id).filter(func.lower(label) == func.lower(classification_label))
            query = query.filter(models.Song.id.in_(matching))
        term = (search or "").strip()
        lyrics = None
        metadata_rank = None
        if (term and len(term) <= MAX_QUERY and search_scope in {"lyrics", "combined"}
                and self.db.get_bind().dialect.name == "postgresql"):
            lyrics = ranked_lyrics(term)
        if term and search_scope == "lyrics":
            query = (query.join(lyrics, lyrics.c.song_id == models.Song.id)
                     if lyrics is not None else query.filter(false()))
        elif term:
            if search_scope == "combined" and term.startswith('"') and term.endswith('"'):
                term = term[1:-1].strip() or term
            exact_code = func.lower(models.Song.code) == term.lower()
            exact_ccli = func.lower(models.Song.ccli_number) == term.lower()
            exact_title = or_(func.lower(models.Song.name) == term.lower(),
                              func.lower(models.Song.secondary_name) == term.lower())
            title_fragment = or_(_contains(models.Song.name, term), _contains(models.Song.secondary_name, term))
            code_fragment = or_(_contains(models.Song.code, term), _contains(models.Song.ccli_number, term))
            scripture = cast(models.Song.scripture_references, String)
            scripture_term = normalize_scripture_text(term)
            filters = [
                _contains(models.Song.name, term),
                _contains(models.Song.secondary_name, term),
                _contains(models.Song.code, term),
                _contains(models.Song.ccli_number, term),
                _contains(cast(models.Song.tags, String), term),
                _contains(cast(models.Song.themes, String), term),
            ]
            span = scripture_span(scripture_term)
            if span:
                # Narrow to the requested chapter first, then compare numeric intervals
                # before sorting and paging (John 10:28 matches John 10:27-29).
                candidates = self.db.query(models.Song.id, models.Song.scripture_references).filter(
                    _contains(scripture, f"{span[0]} {span[1]}")
                )
                matched_ids = [song_id for song_id, refs in candidates
                               if any(spans_overlap(span, scripture_span(ref)) for ref in (refs or []))]
                if matched_ids:
                    filters.append(models.Song.id.in_(matched_ids))
            else:
                filters.append(_contains(scripture, scripture_term))
            metadata_match = or_(*filters)
            if search_scope == "combined":
                # Compare with lyric scores: a full phrase earns 100 plus word scores;
                # fuzzy-only matches contribute only 1 per query word.
                metadata_rank = case(
                    (or_(exact_code, exact_ccli), 300), (exact_title, 250),
                    (title_fragment, 180), (code_fragment, 80), (metadata_match, 65), else_=0,
                )
            if lyrics is not None:
                query = query.outerjoin(lyrics, lyrics.c.song_id == models.Song.id)
                query = query.filter(or_(metadata_match, lyrics.c.song_id.isnot(None)))
            else:
                query = query.filter(metadata_match)
        descending = sort_direction == "desc"
        if sort_by == "relevance":
            if metadata_rank is not None:
                lyric_rank = func.coalesce(lyrics.c.lyric_rank, 0) if lyrics is not None else 0
                order = ((func.greatest(metadata_rank, lyric_rank) if lyrics is not None else metadata_rank).desc(),
                         *_song_code_order())
            elif lyrics is not None:
                order = (lyrics.c.lyric_rank.desc(), *_song_code_order())
            else:
                order = _song_code_order()
        elif sort_by == "code":
            order = _song_code_order(descending)
        elif sort_by == "ccli_number":
            order = (*_ccli_order(descending), *_song_code_order())
        elif sort_by in {"name", "song_key"}:
            order = (_text_order(getattr(models.Song, sort_by), descending), *_song_code_order())
        elif sort_by in {"last_used", "next_scheduled", "services_last_3_months"}:
            today = today or date.today()
            matched_songs = query.with_entities(models.Song.id)
            usage = EventDAO(self.db).recent_song_usage_query(
                three_month_window_start(today), today, today, matched_songs.statement,
            ).subquery()
            query = query.outerjoin(usage, usage.c.song_id == models.Song.id)
            column = {
                "last_used": usage.c.last_used,
                "next_scheduled": usage.c.next_scheduled,
                "services_last_3_months": func.coalesce(usage.c.service_count, 0),
            }[sort_by]
            order = (_direction(descending)(column).nullslast(), *_song_code_order())
        else:
            raise ValueError(f"Unsupported song sort field: {sort_by}")
        return paginate(query.order_by(*order), params)

    def service_lyric_hits(self, terms: list[str], excluded: list[int]) -> dict[int, tuple[int, list[str]]]:
        if self.db.get_bind().dialect.name != "postgresql":
            return {}
        queries = []
        for term in terms:
            match = ranked_lyrics(term)
            if match is None:
                continue
            # A typo-only hit shouldn't recommend a song based on a broad theme.
            query = select(match.c.song_id, match.c.lyric_rank, literal(term).label("term")).where(match.c.lyric_rank >= 2)
            if excluded:
                query = query.where(match.c.song_id.notin_(excluded))
            queries.append(query)
        if not queries:
            return {}
        matches = union_all(*queries).subquery()
        best = func.max(matches.c.lyric_rank)
        ranked = (select(matches.c.song_id, best, func.array_agg(matches.c.term)).group_by(matches.c.song_id)
                  .order_by(best.desc(), matches.c.song_id).limit(24))
        return {song_id: (score, terms) for song_id, score, terms in self.db.execute(ranked)}

    def get_service_song_candidates(self):
        song = models.Song
        return self.db.query(song.id, song.name, song.code, song.secondary_name, song.song_key,
                             song.themes, song.tags, song.scripture_references).yield_per(200)


    def get_service_song_label_reasons(self, song_ids: list[int]):
        if not song_ids:
            return {}
        song = models.Song
        rows = self.db.execute(select(song.id, song.label_reasons).where(song.id.in_(song_ids)))
        return {song_id: reasons or [] for song_id, reasons in rows}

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
