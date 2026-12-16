ALTER TABLE event_series ADD COLUMN IF NOT EXISTS venue_mode VARCHAR(8) NOT NULL DEFAULT 'fixed'
    CONSTRAINT ck_event_series_venue_mode CHECK (venue_mode IN ('fixed', 'rotating'));
