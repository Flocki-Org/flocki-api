ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS leader_cue VARCHAR(300) NULL;
ALTER TABLE service_item_assignment_responses ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE service_item_assignment_responses FROM PUBLIC;
