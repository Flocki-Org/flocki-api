-- Group Slack DMs use the 14-character rule kind slack_dm_group.
ALTER TABLE domain_notification_rules ALTER COLUMN target_kind TYPE VARCHAR(32);
