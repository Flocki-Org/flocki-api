-- Older report projections must be rebuilt before first-visit evidence is used.
ALTER TABLE report_attendance_meetings ADD COLUMN IF NOT EXISTS projection_revision INTEGER NOT NULL DEFAULT 1;
ALTER TABLE report_attendance_marks ADD COLUMN IF NOT EXISTS first_visit BOOLEAN NOT NULL DEFAULT FALSE;
