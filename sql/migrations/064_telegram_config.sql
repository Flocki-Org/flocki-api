-- Telegram configuration, shared webhook registry and inbound update dedupe.
-- create_all also creates these tables on startup. This revision installs
-- tenant isolation for existing databases that already applied 063.

CREATE TABLE IF NOT EXISTS telegram_integrations (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL UNIQUE,
    provider VARCHAR(16) NOT NULL DEFAULT 'telegram',
    bot_id BIGINT UNIQUE,
    secret_hash VARCHAR(64) NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    config_version INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_config (
    id SERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL,
    integration_id UUID NOT NULL UNIQUE,
    bot_id BIGINT,
    bot_username VARCHAR(64),
    bot_display_name VARCHAR(128),
    token_encrypted TEXT,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    status VARCHAR(24) NOT NULL DEFAULT 'disconnected',
    verified_at TIMESTAMP,
    webhook_registered_at TIMESTAMP,
    webhook_url VARCHAR(300),
    last_error VARCHAR(180),
    config_version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    updated_by INTEGER,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT ux_telegram_config_tenant UNIQUE (tenant_id)
);

CREATE TABLE IF NOT EXISTS telegram_updates (
    id SERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL,
    integration_id UUID NOT NULL,
    update_id BIGINT NOT NULL,
    payload JSON NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    received_at TIMESTAMP NOT NULL,
    processed_at TIMESTAMP,
    CONSTRAINT ux_telegram_updates_dedupe UNIQUE (tenant_id, integration_id, update_id)
);

CREATE INDEX IF NOT EXISTS ix_telegram_updates_integration_id ON telegram_updates (integration_id);
