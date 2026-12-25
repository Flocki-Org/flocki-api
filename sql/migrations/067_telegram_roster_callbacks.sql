-- Bind roster callback buttons to bot, action and the sent Telegram message.
ALTER TABLE telegram_interactions ADD COLUMN IF NOT EXISTS bot_id BIGINT;
ALTER TABLE telegram_interactions ADD COLUMN IF NOT EXISTS action VARCHAR(16);
ALTER TABLE telegram_interactions ADD COLUMN IF NOT EXISTS message_id BIGINT;
