import pytest
from fastapi_pagination import Params
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.app.database import Base
from src.app.media.models.database import models as media_models  # noqa: F401
from src.app.people.models.database import models as people_models  # noqa: F401
from src.app.users.models.database import models as user_models  # noqa: F401
from src.app.church.models.database import models as church_models  # noqa: F401
from src.app.worship.daos.songDAO import SongDAO
from src.app.worship.models.database import models

SQLALCHEMY_DATABASE_URL = "sqlite:///./test_song_dao.db"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def test_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


db = next(override_get_db())
song_dao = SongDAO(db)


def test_create_song_with_explicit_code(test_db):
    # SQLite does not autoincrement BigInteger PKs used by Song/Author/Sheet.
    song = song_dao.create_song(models.Song(id=1, code="A1", name="Amazing Grace"))
    assert song.id == 1
    assert song.code == "A1"
    assert song_dao.get_song_by_id(song.id).name == "Amazing Grace"


def test_create_song_auto_generates_code(test_db):
    first = song_dao.create_song(models.Song(id=1, name="Alpha"))
    second = song_dao.create_song(models.Song(id=2, name="Amazing"))

    assert first.code == "A1"
    assert second.code == "A2"


def test_auto_code_increments_numerically_and_ignores_custom_codes(test_db):
    song_dao.create_song(models.Song(id=1, code="A9", name="Nine"))
    song_dao.create_song(models.Song(id=2, code="a10", name="Ten"))
    song_dao.create_song(models.Song(id=3, code="A-LEGACY", name="Legacy"))
    song = song_dao.create_song(models.Song(id=4, name="  Élan"))
    assert song.code == "E1"
    assert song_dao.create_song(models.Song(id=5, name='"Amazing"')).code == "A11"
    assert song_dao.create_song(models.Song(id=6, name="100", code=" ")).code == "X1"


def test_auto_code_retries_a_code_taken_by_another_creation(test_db, monkeypatch):
    song_dao.create_song(models.Song(id=1, code="A1", name="First"))
    candidates = iter(["A1", "A2"])
    monkeypatch.setattr(song_dao, "get_next_code", lambda _: next(candidates))
    song = song_dao.create_song(models.Song(id=2, name="Another"))
    assert song.code == "A2"
    assert song_dao.get_song_by_code("A1").name == "First"


def test_create_song_requires_name_for_auto_code(test_db):
    with pytest.raises(ValueError, match="Song name is required"):
        song_dao.create_song(models.Song(id=1, name=None, code=None))


def test_create_song_duplicate_code_raises(test_db):
    song_dao.create_song(models.Song(id=1, code="A1", name="One"))
    with pytest.raises(ValueError, match="Song with that code already exists"):
        song_dao.create_song(models.Song(id=2, code="A1", name="Two"))


def test_get_all_songs_ordered_by_code(test_db):
    song_dao.create_song(models.Song(id=1, code="B1", name="B"))
    song_dao.create_song(models.Song(id=2, code="A1", name="A"))

    page = song_dao.get_all_songs(Params(page=1, size=10))
    assert [song.code for song in page.items] == ["A1", "B1"]


def test_song_codes_sort_naturally_before_pagination(test_db):
    codes = ["A10", "A3", "B1", "A1", "A11", "A2", "A9", "A-LEGACY", None]
    song_dao.db.add_all(
        models.Song(id=index, code=code, name=f"Song {index}")
        for index, code in enumerate(codes, 1)
    )
    song_dao.db.commit()
    first_page = song_dao.get_all_songs(Params(page=1, size=3))
    second_page = song_dao.get_all_songs(Params(page=2, size=3), search="Song")
    assert [song.code for song in first_page.items] == ["A1", "A2", "A3"]
    assert [song.code for song in second_page.items] == ["A9", "A10", "A11"]
    assert [song.code for song in song_dao.get_all_songs_without_pagination()] == [
        "A1", "A2", "A3", "A9", "A10", "A11", "A-LEGACY", "B1", None,
    ]


def test_get_song_by_code_and_name(test_db):
    song_dao.create_song(models.Song(id=1, code="A1", name="Amazing Grace"))

    assert song_dao.get_song_by_code("A1").name == "Amazing Grace"
    assert song_dao.get_song_by_name("amazing grace").code == "A1"
    assert song_dao.get_song_by_name("missing") is None


def test_update_song(test_db):
    song = song_dao.create_song(models.Song(id=1, code="A1", name="Old"))
    updated = song_dao.update_song(song, {"name": "New", "id": 999})

    assert updated.name == "New"
    assert updated.id == song.id


def test_author_crud_and_song_links(test_db):
    author = song_dao.create_author(models.Author(id=1, name="Newton"))
    assert song_dao.get_author_by_id(author.id).name == "Newton"
    assert song_dao.get_author_by_name("newton").id == author.id

    updated = song_dao.update_author(author, {"name": "John Newton", "id": 1})
    assert updated.name == "John Newton"
    assert [a.name for a in song_dao.get_all_authors()] == ["John Newton"]

    song = song_dao.create_song(models.Song(id=1, code="A1", name="Amazing Grace"))
    song_dao.create_author_song(song, updated)
    db.commit()

    existing = song_dao.get_existing_authors_for_song(song.id)
    assert len(existing) == 1
    song_dao.delete_author_song(existing[0].id)
    db.commit()
    assert song_dao.get_existing_authors_for_song(song.id) == []


def test_create_author_duplicate_name_raises(test_db):
    song_dao.create_author(models.Author(id=1, name="Newton"))
    with pytest.raises(ValueError, match="Author with that name already exists"):
        song_dao.create_author(models.Author(id=2, name="Newton"))


def test_create_sheet_via_song_dao(test_db):
    song = song_dao.create_song(models.Song(id=1, code="A1", name="Song"))
    media = media_models.MediaItem(
        store="local", address="./a.pdf", created=__import__("datetime").datetime.now(), filename="a.pdf"
    )
    db.add(media)
    db.commit()
    db.refresh(media)

    sheet = song_dao.create_sheet(
        models.Sheet(id=1, type="LYRICS", sheet_key="G", song_id=song.id, media_item_id=media.id)
    )
    assert sheet.id == 1


@pytest.mark.parametrize(("field", "direction", "expected"), [
    ("name", "asc", ["A10", "A2", "A1", "A3"]),
    ("name", "desc", ["A3", "A1", "A2", "A10"]),
    ("code", "desc", ["A10", "A3", "A2", "A1"]),
    ("song_key", "asc", ["A3", "A1", "A10", "A2"]),
    ("song_key", "desc", ["A1", "A10", "A3", "A2"]),
    ("ccli_number", "asc", ["A10", "A3", "A1", "A2"]),
    ("ccli_number", "desc", ["A1", "A3", "A10", "A2"]),
])
def test_sort_song_columns_before_pagination(test_db, field, direction, expected):
    song_dao.db.add_all([
        models.Song(id=1, code="A1", name="Delta", song_key="G", ccli_number="100"),
        models.Song(id=2, code="A2", name="charlie"),
        models.Song(id=3, code="A3", name="Echo", song_key="A", ccli_number="12"),
        models.Song(id=4, code="A10", name="Alpha", song_key="g", ccli_number="2"),
    ])
    song_dao.db.commit()
    results = [
        item.code
        for number in (1, 2)
        for item in song_dao.get_all_songs(
            Params(page=number, size=2), sort_by=field, sort_direction=direction,
        ).items
    ]
    assert results == expected


def test_search_classifications_before_pagination(test_db):
    song_dao.create_song(models.Song(id=1, code="A2", name="First", tags=["100% Grace"],
                                   themes=["Christ Alone"], scripture_references=["John 10:27-29"]))
    song_dao.create_song(models.Song(id=2, code="A10", name="Second", themes=["Christ Alone"]))
    song_dao.create_song(models.Song(id=3, code="A1", name="Other", secondary_name="Other title"))
    for term in ("100%", "John 10", "John 10:28", "JOHN 10:27–29"):
        result = song_dao.get_all_songs(Params(page=1, size=1), search=term)
        assert [song.code for song in result.items] == ["A2"]
        assert result.total == 1
    page = song_dao.get_all_songs(Params(page=2, size=1), search="christ alone")
    assert [song.code for song in page.items] == ["A10"]
    assert page.total == 2
    assert song_dao.get_song_by_id(3).tags == []


def test_suggest_labels_reuses_case_insensitive_distinct_values(test_db):
    song_dao.create_song(models.Song(id=1, code="A1", name="First", tags=["Easter"],
                                   themes=["Christ Alone", "Christ's Righteousness"]))
    song_dao.create_song(models.Song(id=2, code="A2", name="Second", themes=["christ alone"]))
    assert song_dao.suggest_classification_labels("themes", "christ") == ["Christ Alone", "Christ's Righteousness"]
    assert song_dao.suggest_classification_labels("tags", "christ") == []
    assert song_dao.suggest_classification_labels("tags", "ast") == ["Easter"]
    assert song_dao.get_all_songs(Params(page=1, size=10), search="John 10:2").total == 0


def test_classification_cloud_counts_distinct_songs_and_filters_exact_labels(test_db):
    song_dao.db.add_all([
        models.Song(id=1, code="A1", name="First", themes=["Grace", "GRACE"],
                    tags=["Easter"], scripture_references=["Romans 8:1-2"]),
        models.Song(id=2, code="A2", name="Second", themes=["grace", "Grace Alone"],
                    tags=[], scripture_references=["Romans 8:1"]),
        models.Song(id=3, code="A3", name="Grace", themes=["Grace Alone"], tags=["Grace"]),
        models.Song(id=4, code="A4", name="Fourth", themes=["Grace"]),
    ])
    song_dao.db.commit()

    assert dict(song_dao.classification_label_counts("themes")) == {"GRACE": 3, "Grace Alone": 2}
    assert dict(song_dao.classification_label_counts("tags")) == {"Easter": 1, "Grace": 1}
    result = song_dao.get_all_songs(Params(page=2, size=1),
                                    classification_kind="themes", classification_label="grace")
    assert result.total == 3
    assert [song.id for song in result.items] == [2]
    result = song_dao.get_all_songs(Params(page=1, size=10), search="first",
                                    classification_kind="themes", classification_label="Grace")
    assert [song.id for song in result.items] == [1]
    result = song_dao.get_all_songs(Params(page=1, size=10),
                                    classification_kind="scripture_references", classification_label="Romans 8:1")
    assert [song.id for song in result.items] == [2]
