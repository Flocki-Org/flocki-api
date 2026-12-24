from sqlalchemy import create_engine, text

from src.app.config import settings
from src.app.tenancy.classification import CITYCHURCH_ID
from src.app.tenancy.migrate import _migrate_local_media


def test_legacy_media_migration_copies_and_verifies_before_pointer_update(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "flocki_media_base_path", str(tmp_path))
    source = tmp_path / "legacy-image"
    source.write_bytes(b"fixture-media")
    tenant_dir = tmp_path / CITYCHURCH_ID
    tenant_dir.mkdir()
    collision = tenant_dir / "legacy-1"
    collision.write_bytes(b"unrelated-existing-media")
    db = create_engine("sqlite://")
    with db.begin() as connection:
        connection.execute(text(
            "CREATE TABLE media_items (id INTEGER PRIMARY KEY, store TEXT, address TEXT, "
            "filename TEXT, tenant_id TEXT)"
        ))
        connection.execute(text(
            "INSERT INTO media_items VALUES (1, 'local', :address, 'filename', :tenant)"
        ), {"address": str(source), "tenant": CITYCHURCH_ID})
    # Rollback must never leave a database pointer to a vanished old file.
    with db.connect() as connection:
        _migrate_local_media(connection)
        destination = connection.scalar(text("SELECT address FROM media_items WHERE id = 1"))
        assert destination != str(collision)
        assert destination != str(source)
        from pathlib import Path
        assert Path(destination).read_bytes() == b"fixture-media"
        assert source.read_bytes() == b"fixture-media"
        assert collision.read_bytes() == b"unrelated-existing-media"
        connection.rollback()
    with db.begin() as connection:
        assert connection.scalar(text("SELECT address FROM media_items WHERE id = 1")) == str(source)
        _migrate_local_media(connection)
    with db.connect() as connection:
        destination = connection.scalar(text("SELECT address FROM media_items WHERE id = 1"))
        assert Path(destination).read_bytes() == source.read_bytes()
        assert collision.read_bytes() == b"unrelated-existing-media"
