ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS section_id VARCHAR(80);
ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS section_title VARCHAR(80);
ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS timing_key VARCHAR(80);
ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS during_item_key VARCHAR(80);
