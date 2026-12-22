CREATE TABLE IF NOT EXISTS roster_preferences (
    ministry_id INTEGER PRIMARY KEY REFERENCES ministries(id),
    revision INTEGER NOT NULL,
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_lineups (
    assignment_id INTEGER PRIMARY KEY REFERENCES ministry_duty_assignments(id) ON DELETE CASCADE,
    draft TEXT,
    published TEXT
);
CREATE TABLE IF NOT EXISTS roster_absences (
    id SERIAL PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    start TIMESTAMP NOT NULL,
    finish TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_roster_absences_person_id ON roster_absences(person_id);
