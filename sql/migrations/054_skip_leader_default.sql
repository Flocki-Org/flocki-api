ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS skip_leader_default BOOLEAN DEFAULT FALSE;
