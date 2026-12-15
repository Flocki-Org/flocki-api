-- Legacy tables are renamed in the schema runner before metadata creation.
ALTER TABLE ministries ADD COLUMN IF NOT EXISTS icon VARCHAR(24);
