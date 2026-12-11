-- Access for a login without a directory person, existing person roles are unchanged.
CREATE TABLE IF NOT EXISTS access_account_roles (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_id INTEGER NOT NULL REFERENCES access_roles(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, role_id)
);
CREATE INDEX IF NOT EXISTS ix_access_account_roles_role_id ON access_account_roles(role_id);
ALTER TABLE access_account_roles ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE access_account_roles FROM PUBLIC;
