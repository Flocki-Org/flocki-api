ALTER TABLE people_flow_steps ADD COLUMN IF NOT EXISTS owner VARCHAR(32);
ALTER TABLE people_flow_steps ADD COLUMN IF NOT EXISTS due_days INTEGER;
ALTER TABLE people_flow_enrolments ADD COLUMN IF NOT EXISTS assignee VARCHAR(32);
ALTER TABLE people_flow_enrolments ADD COLUMN IF NOT EXISTS deadline DATE;
