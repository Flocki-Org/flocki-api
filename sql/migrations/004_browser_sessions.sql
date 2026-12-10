CREATE TABLE IF NOT EXISTS browser_sessions (
    token_hash VARCHAR(64) PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    password_hash_digest VARCHAR(64) NOT NULL,
    expires_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_browser_sessions_user_id ON browser_sessions(user_id);
