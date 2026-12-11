CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS song_lyric_index (
    sheet_id BIGINT PRIMARY KEY REFERENCES sheets(id) ON DELETE CASCADE,
    media_item_id BIGINT NOT NULL,
    indexed_text TEXT NOT NULL DEFAULT '',
    document TSVECTOR GENERATED ALWAYS AS (to_tsvector('english'::regconfig, indexed_text)) STORED,
    outcome TEXT NOT NULL CHECK (outcome IN ('ready', 'unreadable', 'retry')),
    retry_after TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS song_lyric_document_gin ON song_lyric_index USING GIN (document) WHERE outcome = 'ready';
CREATE INDEX IF NOT EXISTS song_lyric_trigram_gin ON song_lyric_index USING GIN (indexed_text gin_trgm_ops) WHERE outcome = 'ready';
