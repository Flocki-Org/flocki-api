-- Unclassified legacy fields retain NULL tabs and are administrator-only.
ALTER TABLE custom_field_definitions ADD COLUMN IF NOT EXISTS tab_id INTEGER REFERENCES custom_field_tabs(id);
ALTER TABLE custom_field_definitions ADD COLUMN IF NOT EXISTS self_service VARCHAR(20) NOT NULL DEFAULT 'hidden';
ALTER TABLE custom_field_definitions ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS ix_custom_field_definitions_tab ON custom_field_definitions (tab_id);
