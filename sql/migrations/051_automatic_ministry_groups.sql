ALTER TABLE groups ADD COLUMN IF NOT EXISTS automatic BOOLEAN NOT NULL DEFAULT FALSE;
CREATE UNIQUE INDEX IF NOT EXISTS ux_automatic_ministry_group ON groups (department_id) WHERE automatic IS TRUE;
