-- Telegram delivery kinds such as telegram_chat exceed the original 12-character limit.
ALTER TABLE domain_notification_deliveries ALTER COLUMN target_kind TYPE VARCHAR(32);
