CREATE TABLE IF NOT EXISTS access_group_roles (
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    role_id INTEGER NOT NULL REFERENCES access_roles(id),
    PRIMARY KEY (group_id, role_id)
);
CREATE INDEX IF NOT EXISTS ix_access_group_roles_role_id ON access_group_roles(role_id);
ALTER TABLE access_group_roles ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE access_group_roles FROM PUBLIC;
