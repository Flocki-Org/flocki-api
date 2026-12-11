CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE SCHEMA IF NOT EXISTS flocki_lyrics;
REVOKE ALL ON SCHEMA flocki_lyrics FROM PUBLIC;

CREATE TABLE IF NOT EXISTS flocki_lyrics.song_lyric_index (
    sheet_id BIGINT PRIMARY KEY REFERENCES public.sheets(id) ON DELETE CASCADE,
    media_item_id BIGINT NOT NULL,
    indexed_text TEXT NOT NULL DEFAULT '',
    document TSVECTOR GENERATED ALWAYS AS (to_tsvector('english'::regconfig, indexed_text)) STORED,
    outcome TEXT NOT NULL CHECK (outcome IN ('ready', 'unreadable', 'retry')),
    retry_after TIMESTAMPTZ
);

-- No Data API policies: only the database owner/backend can access raw lyrics.
ALTER TABLE flocki_lyrics.song_lyric_index ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE flocki_lyrics.song_lyric_index FROM PUBLIC;

CREATE INDEX IF NOT EXISTS song_lyric_document_gin ON flocki_lyrics.song_lyric_index USING GIN (document) WHERE outcome = 'ready';
CREATE INDEX IF NOT EXISTS song_lyric_trigram_gin ON flocki_lyrics.song_lyric_index USING GIN (indexed_text gin_trgm_ops) WHERE outcome = 'ready';
