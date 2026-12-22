CREATE TABLE IF NOT EXISTS roster_positions (
	ministry_id INTEGER NOT NULL,
	name VARCHAR(64) NOT NULL,
	ordering INTEGER NOT NULL,
	PRIMARY KEY (ministry_id, name),
	FOREIGN KEY(ministry_id) REFERENCES ministries (id)
);
CREATE TABLE IF NOT EXISTS roster_capabilities (
	ministry_id INTEGER NOT NULL,
	position VARCHAR(64) NOT NULL,
	person_id INTEGER NOT NULL,
	PRIMARY KEY (ministry_id, position, person_id),
	FOREIGN KEY(ministry_id, position) REFERENCES roster_positions (ministry_id, name) ON DELETE CASCADE,
	FOREIGN KEY(person_id) REFERENCES people (id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS roster_defaults (
	ministry_id INTEGER NOT NULL,
	team INTEGER NOT NULL,
	ordinal INTEGER NOT NULL,
	position VARCHAR(64) NOT NULL,
	person_id INTEGER,
	PRIMARY KEY (ministry_id, team, ordinal),
	FOREIGN KEY(ministry_id, position) REFERENCES roster_positions (ministry_id, name) ON DELETE CASCADE,
	FOREIGN KEY(team) REFERENCES groups (id) ON DELETE CASCADE,
	FOREIGN KEY(person_id) REFERENCES people (id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS roster_requirements (
	id SERIAL NOT NULL,
	ministry_id INTEGER NOT NULL,
	event_type INTEGER NOT NULL,
	series INTEGER,
	day DATE,
	duty VARCHAR(120) NOT NULL,
	count INTEGER NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(ministry_id) REFERENCES ministries (id),
	FOREIGN KEY(event_type) REFERENCES event_types (id) ON DELETE CASCADE,
	FOREIGN KEY(series) REFERENCES event_series (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_roster_requirements_ministry_id ON roster_requirements (ministry_id);
CREATE TABLE IF NOT EXISTS roster_seats (
	parent INTEGER NOT NULL,
	phase VARCHAR(10) NOT NULL,
	ordinal INTEGER NOT NULL,
	slot INTEGER NOT NULL,
	team INTEGER NOT NULL,
	position VARCHAR(64) NOT NULL,
	person_id INTEGER,
	assignment INTEGER,
	PRIMARY KEY (parent, phase, ordinal),
	FOREIGN KEY(parent) REFERENCES team_lineups (assignment_id) ON DELETE CASCADE,
	FOREIGN KEY(team) REFERENCES groups (id),
	FOREIGN KEY(person_id) REFERENCES people (id) ON DELETE SET NULL,
	UNIQUE (assignment),
	FOREIGN KEY(assignment) REFERENCES ministry_duty_assignments (id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS ix_roster_seats_person_id ON roster_seats (person_id);
CREATE TABLE IF NOT EXISTS roster_history (
	id SERIAL NOT NULL,
	ministry_id INTEGER NOT NULL,
	duty_id INTEGER,
	series INTEGER,
	day DATE,
	actor_id INTEGER,
	person_id INTEGER,
	label VARCHAR(120),
	action VARCHAR(80) NOT NULL,
	created TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(ministry_id) REFERENCES ministries (id),
	FOREIGN KEY(duty_id) REFERENCES ministry_duty_assignments (id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS ix_roster_history_ministry_id ON roster_history (ministry_id);
