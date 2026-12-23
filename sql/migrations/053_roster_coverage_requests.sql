CREATE TABLE IF NOT EXISTS roster_coverage_requests (
    id SERIAL PRIMARY KEY,
    occurrence_id INTEGER NOT NULL REFERENCES event_occurrences(id) ON DELETE CASCADE,
    department_id INTEGER NOT NULL REFERENCES ministries(id) ON DELETE CASCADE,
    requester_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_roster_coverage_occurrence_ministry
    ON roster_coverage_requests (occurrence_id, department_id);
