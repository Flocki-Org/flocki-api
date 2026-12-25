-- Existing ambiguous mappings are suspended, not arbitrarily redirected.
ALTER TABLE telegram_updates ADD COLUMN IF NOT EXISTS config_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE telegram_person_links ADD COLUMN IF NOT EXISTS display_name VARCHAR(128);
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS telegram_destination VARCHAR(64);
ALTER TABLE domain_notification_access_requests DROP CONSTRAINT IF EXISTS domain_notification_access_requests_delivery_id_key;
