-- Phase 4 task mappings and conflicts. create_all also installs these tables.
ALTER TABLE trello_board_mappings ADD COLUMN IF NOT EXISTS conflict_policy VARCHAR(16) NOT NULL DEFAULT 'manual';
