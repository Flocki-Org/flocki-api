-- Classify existing ministries after schema sync (see backfill_ministry_types).
ALTER TABLE departments ADD COLUMN IF NOT EXISTS ministry_key VARCHAR;
ALTER TABLE departments ADD COLUMN IF NOT EXISTS custom_type_label VARCHAR(100);
ALTER TABLE departments ADD COLUMN IF NOT EXISTS address_map_enabled BOOLEAN;
ALTER TABLE departments ADD COLUMN IF NOT EXISTS roster_enabled BOOLEAN;
