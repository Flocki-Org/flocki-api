CREATE TABLE IF NOT EXISTS roster_omissions (
    ministry_id INTEGER NOT NULL REFERENCES ministries(id) ON DELETE CASCADE,
    series INTEGER NOT NULL REFERENCES event_series(id) ON DELETE CASCADE,
    day DATE NOT NULL,
    PRIMARY KEY (ministry_id, series, day)
);
