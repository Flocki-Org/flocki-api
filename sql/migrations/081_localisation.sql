ALTER TABLE church ADD COLUMN IF NOT EXISTS default_locale VARCHAR(16) NOT NULL DEFAULT 'en';
ALTER TABLE users ADD COLUMN IF NOT EXISTS ui_locale VARCHAR(16);
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS delivery_locale VARCHAR(16);
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS delivery_locale VARCHAR(16);
