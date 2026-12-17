CREATE TABLE IF NOT EXISTS people_flows (
	id SERIAL NOT NULL, 
	name VARCHAR(120) NOT NULL, 
	description VARCHAR NOT NULL, 
	state VARCHAR NOT NULL, 
	revision INTEGER NOT NULL, 
	options JSON NOT NULL, 
	creator INTEGER NOT NULL, 
	created TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);
ALTER TABLE people_flows ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE people_flows FROM PUBLIC;
CREATE TABLE IF NOT EXISTS people_flow_revisions (
	id SERIAL NOT NULL, 
	flow INTEGER, 
	actor INTEGER NOT NULL, 
	at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	snapshot JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(flow) REFERENCES people_flows (id)
);
ALTER TABLE people_flow_revisions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE people_flow_revisions FROM PUBLIC;
CREATE TABLE IF NOT EXISTS people_flow_steps (
	id SERIAL NOT NULL, 
	flow INTEGER NOT NULL, 
	position INTEGER NOT NULL, 
	name VARCHAR(120) NOT NULL, 
	instructions VARCHAR NOT NULL, 
	actions JSON NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (flow, position), 
	UNIQUE (flow, id), 
	FOREIGN KEY(flow) REFERENCES people_flows (id)
);
ALTER TABLE people_flow_steps ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE people_flow_steps FROM PUBLIC;
CREATE TABLE IF NOT EXISTS people_flow_enrolments (
	id SERIAL NOT NULL, 
	flow INTEGER NOT NULL, 
	person INTEGER NOT NULL, 
	step INTEGER NOT NULL, 
	credits JSON NOT NULL, 
	status VARCHAR NOT NULL, 
	version INTEGER NOT NULL, 
	entered TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	ended TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(flow, step) REFERENCES people_flow_steps (flow, id), 
	FOREIGN KEY(flow) REFERENCES people_flows (id), 
	FOREIGN KEY(person) REFERENCES people (id)
);
CREATE INDEX IF NOT EXISTS ix_flow_board ON people_flow_enrolments (flow, step, status, entered, id);
CREATE INDEX IF NOT EXISTS ix_flow_profile ON people_flow_enrolments (person, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_flow_active ON people_flow_enrolments (flow, person) WHERE status='active';
ALTER TABLE people_flow_enrolments ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE people_flow_enrolments FROM PUBLIC;
CREATE TABLE IF NOT EXISTS people_flow_events (
	id SERIAL NOT NULL, 
	run INTEGER NOT NULL, 
	actor INTEGER NOT NULL, 
	command VARCHAR(36) NOT NULL, 
	request JSON NOT NULL, 
	previous INTEGER, 
	destination INTEGER NOT NULL, 
	operation VARCHAR NOT NULL, 
	at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	result JSON NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (actor, command), 
	FOREIGN KEY(run) REFERENCES people_flow_enrolments (id), 
	FOREIGN KEY(previous) REFERENCES people_flow_steps (id), 
	FOREIGN KEY(destination) REFERENCES people_flow_steps (id)
);
CREATE INDEX IF NOT EXISTS ix_flow_history ON people_flow_events (run, at);
ALTER TABLE people_flow_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE people_flow_events FROM PUBLIC;
CREATE TABLE IF NOT EXISTS people_flow_deliveries (
	entry INTEGER NOT NULL, 
	recipient INTEGER NOT NULL, 
	notice INTEGER, 
	PRIMARY KEY (entry, recipient), 
	FOREIGN KEY(entry) REFERENCES people_flow_events (id), 
	FOREIGN KEY(notice) REFERENCES notification_inbox (id) ON DELETE SET NULL
);
ALTER TABLE people_flow_deliveries ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE people_flow_deliveries FROM PUBLIC;
