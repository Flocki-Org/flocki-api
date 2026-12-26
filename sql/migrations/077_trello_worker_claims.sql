ALTER TABLE trello_sync_runs ADD COLUMN IF NOT EXISTS claim_token VARCHAR(32);
ALTER TABLE trello_sync_runs ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMP;
