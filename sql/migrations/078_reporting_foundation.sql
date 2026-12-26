-- Do not backfill column tenure from created_at or updated_at.
ALTER TABLE ministry_tasks ADD COLUMN IF NOT EXISTS column_entered_at TIMESTAMP;
