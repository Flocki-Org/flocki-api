ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS roster_assignment_id INTEGER REFERENCES ministry_duty_assignments(id) ON DELETE SET NULL;
