ALTER TABLE event_occurrences ADD COLUMN IF NOT EXISTS worship_team_group_id INTEGER REFERENCES groups(id) ON DELETE SET NULL;
ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS skip_worship_team_default BOOLEAN DEFAULT FALSE;
