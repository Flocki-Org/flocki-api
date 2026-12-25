-- Person links, mapping challenges, group destinations and outstanding actions.
-- create_all also creates these tables on startup. Isolation is installed by
-- apply_telegram_isolation after this revision.

CREATE TABLE IF NOT EXISTS telegram_person_links (
    id SERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL,
    person_id INTEGER NOT NULL,
    telegram_user_id BIGINT NOT NULL,
    private_chat_id BIGINT NOT NULL,
    username VARCHAR(64),
    state VARCHAR(24) NOT NULL DEFAULT 'pending',
    notify BOOLEAN NOT NULL DEFAULT TRUE,
    bot_id BIGINT,
    config_version INTEGER NOT NULL DEFAULT 1,
    approved_by INTEGER,
    approved_at TIMESTAMP,
    approval_method VARCHAR(24),
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT ux_telegram_person_links_person UNIQUE (tenant_id, person_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_telegram_person_links_identity
    ON telegram_person_links (tenant_id, telegram_user_id)
    WHERE state <> 'revoked';

CREATE TABLE IF NOT EXISTS telegram_challenges (
    id SERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    purpose VARCHAR(16) NOT NULL,
    person_id INTEGER,
    group_id INTEGER,
    bot_id BIGINT,
    config_version INTEGER NOT NULL DEFAULT 1,
    initiated_by INTEGER,
    expires_at TIMESTAMP NOT NULL,
    consumed_at TIMESTAMP,
    revoked_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT ux_telegram_challenges_hash UNIQUE (tenant_id, token_hash)
);

CREATE TABLE IF NOT EXISTS telegram_group_maps (
    id SERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL,
    group_id INTEGER NOT NULL,
    chat_id BIGINT NOT NULL,
    thread_id BIGINT,
    chat_type VARCHAR(16) NOT NULL,
    title VARCHAR(128),
    state VARCHAR(16) NOT NULL DEFAULT 'active',
    bot_id BIGINT,
    config_version INTEGER NOT NULL DEFAULT 1,
    mapped_by INTEGER,
    verified_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_telegram_group_maps_destination
    ON telegram_group_maps (tenant_id, group_id, chat_id, COALESCE(thread_id, 0))
    WHERE state = 'active';

CREATE TABLE IF NOT EXISTS telegram_interactions (
    id SERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    person_id INTEGER NOT NULL,
    assignment_id INTEGER,
    assignment_revision INTEGER,
    chat_id BIGINT,
    state VARCHAR(16) NOT NULL DEFAULT 'open',
    expires_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT ux_telegram_interactions_hash UNIQUE (tenant_id, token_hash)
);

CREATE INDEX IF NOT EXISTS ix_telegram_challenges_expires ON telegram_challenges (expires_at);
CREATE INDEX IF NOT EXISTS ix_telegram_group_maps_chat ON telegram_group_maps (chat_id);
CREATE INDEX IF NOT EXISTS ix_telegram_updates_status ON telegram_updates (status, id);
