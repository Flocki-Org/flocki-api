CREATE TABLE IF NOT EXISTS ministry_roster_settings (
    purpose VARCHAR PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE
);

ALTER TABLE event_occurrences
    ADD COLUMN IF NOT EXISTS service_leader_id INTEGER REFERENCES people(id) ON DELETE SET NULL;
