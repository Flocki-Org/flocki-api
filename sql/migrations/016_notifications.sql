ALTER TABLE event_occurrences ADD COLUMN IF NOT EXISTS notification_final_digest VARCHAR(64);
ALTER TABLE notification_subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE notification_watches ENABLE ROW LEVEL SECURITY;
ALTER TABLE notification_inbox ENABLE ROW LEVEL SECURITY;
