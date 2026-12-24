"""Keep a versioned, private search index of Flocki's own lyric sheets."""
import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from contextlib import closing
from threading import Event

from botocore.config import Config
from sqlalchemy import text

from src.app.config import settings
from src.app.database import engine
from src.app.utils.s3Utils import S3Utils

LOG = logging.getLogger(__name__)
MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT = 32_000
BATCH = 8
POLL_SECONDS = 30
LOCK_ID = 1862210401
S3_SETTINGS = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2})

PENDING = text("""
    SELECT s.id, s.media_item_id, m.store, m.address, m.filename
    FROM sheets s JOIN media_items m ON m.id = s.media_item_id
    LEFT JOIN flocki_lyrics.song_lyric_index i ON i.sheet_id = s.id AND i.media_item_id = s.media_item_id
    WHERE s.type = 'LYRICS' AND s.tenant_id = NULLIF(current_setting('flocki.tenant_id', true), '')::uuid
      AND (i.sheet_id IS NULL OR i.retry_after <= now())
    ORDER BY s.id LIMIT :batch
""")
SAVE = text("""
    INSERT INTO flocki_lyrics.song_lyric_index (tenant_id, sheet_id, media_item_id, indexed_text, outcome, retry_after)
    SELECT tenant_id, id, media_item_id, :lyrics, :outcome,
           CASE WHEN :outcome = 'retry' THEN now() + interval '1 hour' END
    FROM sheets WHERE id = :sheet_id AND media_item_id = :media_id AND type = 'LYRICS'
      AND tenant_id = NULLIF(current_setting('flocki.tenant_id', true), '')::uuid
    ON CONFLICT (sheet_id) DO UPDATE SET media_item_id = excluded.media_item_id,
        indexed_text = excluded.indexed_text, outcome = excluded.outcome, retry_after = excluded.retry_after
""")


def normalize(value):
    folded = unicodedata.normalize("NFKD", value.casefold())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", folded))


def clean_pdf_text(raw):
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if (not line or re.match(
            r"^(?:verse|chorus|bridge|refrain|ending|intro|outro|tag)(?:\s*\d+)?[:.]?$", line, re.I,
        )):
            continue
        if re.match(r"^(?:ccli\b|songselect\b|©|\(c\)|copyright\b|all rights reserved\b|used by permission\b|for use solely\b)", line, re.I):
            continue
        lines.append(line)
    words = normalize(" ".join(lines))
    if len(words) > MAX_TEXT:
        words = words[:MAX_TEXT].rsplit(" ", 1)[0]
    return f" {words} " if words else ""


def extract(source):
    """Stream a bounded PDF to disk; give the parser its own memory/time limits."""
    with tempfile.TemporaryDirectory(prefix="flocki-lyrics-") as directory:
        pdf = os.path.join(directory, "source.pdf")
        output = os.path.join(directory, "text.txt")
        size = 0
        with open(pdf, "wb") as file:
            while chunk := source.read(64 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    return ""
                file.write(chunk)
        try:
            subprocess.run(
                ["prlimit", "--as=100663296", "--fsize=131072", "--",
                 "pdftotext", "-l", "16", "-enc", "UTF-8", pdf, output],
                check=True, timeout=8, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return ""
        with open(output, encoding="utf-8", errors="replace") as file:
            return clean_pdf_text(file.read(131072))


def run_batch(stop, db_engine=engine):
    from src.app.tenancy.classification import RUNTIME_ROLE, TENANT_SETTING
    from src.app.tenancy.context import tenant_context
    from src.app.tenancy.workers import list_active_tenants

    with db_engine.connect() as conn:
        acquired = conn.scalar(text("SELECT pg_try_advisory_lock(:id)"), {"id": LOCK_ID})
        conn.commit()
        if not acquired:
            return
        try:
            for tenant in list_active_tenants():
                if stop.is_set():
                    break
                with tenant_context(tenant), conn.begin():
                    conn.execute(text(f"SET LOCAL ROLE {RUNTIME_ROLE}"))
                    conn.execute(text("SELECT set_config(:setting, :value, true)"),
                                 {"setting": TENANT_SETTING, "value": str(tenant.id)})
                    _run_tenant_batch(conn, stop)
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
            conn.commit()


def _run_tenant_batch(conn, stop):
    rows = conn.execute(PENDING, {"batch": BATCH}).all()
    s3 = None
    outcomes = {"ready": 0, "unreadable": 0, "retry": 0}
    for sheet_id, media_id, store, address, filename in rows:
        if stop.is_set():
            break
        try:
            if store == "local":
                from src.app.tenancy.media import local_path_allowed

                path = local_path_allowed(address)
                if path is None:
                    raise ValueError("Media not in tenant storage")
                with path.open("rb") as source:
                    lyrics = extract(source)
            elif store == "s3":
                if s3 is None:
                    s3 = S3Utils(settings.flocki_s3_bucket_name, settings.flocki_s3_region_name,
                                 settings.flocki_s3_access_key, settings.flocki_s3_secret_access_key,
                                 config=S3_SETTINGS)
                from src.app.tenancy.media import s3_object_allowed

                object_name = s3_object_allowed(filename)
                if object_name is None:
                    raise ValueError("Media not in tenant storage")
                with closing(s3.get_file(object_name)["Body"]) as source:
                    lyrics = extract(source)
            else:
                lyrics = ""
            outcome = "ready" if lyrics else "unreadable"
        except Exception as exc:
            LOG.warning("Lyric index sheet %s deferred (%s)", sheet_id, type(exc).__name__)
            lyrics, outcome = "", "retry"
        conn.execute(SAVE, dict(sheet_id=sheet_id, media_id=media_id, lyrics=lyrics, outcome=outcome))
        outcomes[outcome] += 1
    if any(outcomes.values()):
        LOG.info("Lyric index batch: %s", outcomes)


async def index_loop(stop):
    if engine.dialect.name != "postgresql" or not all(shutil.which(x) for x in ("pdftotext", "prlimit")):
        LOG.warning("Lyric indexing requires PostgreSQL, pdftotext and prlimit")
        return
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_batch, stop)
        except Exception as exc:
            LOG.warning("Lyric index batch deferred (%s)", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)


def start():
    stop = Event()
    task = asyncio.create_task(index_loop(stop))
    return stop, task
