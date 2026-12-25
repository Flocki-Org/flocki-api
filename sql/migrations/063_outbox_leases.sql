-- Durable delivery leases, claim tokens and recorded outcomes.
-- Base.metadata.create_all / column sync also add these columns on startup.

ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS outcome VARCHAR(16);
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS last_error VARCHAR(180);
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(32);
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS provider_message_id VARCHAR(64);
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS claim_token VARCHAR(32);
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMP;
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP;
ALTER TABLE domain_notification_deliveries ADD COLUMN IF NOT EXISTS sent_at TIMESTAMP;

ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS outcome VARCHAR(16);
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS last_error VARCHAR(180);
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(32);
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS provider_message_id VARCHAR(64);
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS claim_token VARCHAR(32);
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMP;
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP;
ALTER TABLE ministry_duty_replies ADD COLUMN IF NOT EXISTS sent_at TIMESTAMP;

ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS outcome VARCHAR(16);
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS last_error VARCHAR(180);
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(32);
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS provider_message_id VARCHAR(64);
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS claim_token VARCHAR(32);
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS lease_expires_at INTEGER;
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS updated_at INTEGER;
ALTER TABLE slack_delivery ADD COLUMN IF NOT EXISTS sent_at INTEGER;

CREATE INDEX IF NOT EXISTS ix_domain_deliveries_lease
    ON domain_notification_deliveries (status, lease_expires_at);
CREATE INDEX IF NOT EXISTS ix_duty_reply_lease
    ON ministry_duty_replies (delivery, lease_expires_at);
CREATE INDEX IF NOT EXISTS ix_slack_delivery_lease
    ON slack_delivery (status, lease_expires_at);

-- Tenant-qualified logical delivery uniqueness. Serial ids remain globally unique.
ALTER TABLE domain_notification_deliveries
    DROP CONSTRAINT IF EXISTS domain_notification_deliveries_event_id_target_kind_target_id_key;
DROP INDEX IF EXISTS domain_notification_deliveries_event_id_target_kind_target_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS ux_domain_deliveries_tenant_event_target
    ON domain_notification_deliveries (tenant_id, event_id, target_kind, target_id);
