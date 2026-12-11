ALTER TABLE users ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE browser_sessions ADD COLUMN IF NOT EXISTS session_id VARCHAR(36);
ALTER TABLE browser_sessions ADD COLUMN IF NOT EXISTS previous_token_hash VARCHAR(64);
CREATE UNIQUE INDEX IF NOT EXISTS ux_browser_session_previous_hash ON browser_sessions (previous_token_hash);
CREATE UNIQUE INDEX IF NOT EXISTS ux_browser_session_id ON browser_sessions (session_id);
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE browser_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE account_links ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE users, browser_sessions, account_links FROM PUBLIC;
