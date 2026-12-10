ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS assigned_group_id INTEGER REFERENCES groups(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS ix_service_plan_items_assigned_group ON service_plan_items (assigned_group_id);
