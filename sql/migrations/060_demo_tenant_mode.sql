-- Existing churches are real by default. Never infer demo mode from a slug.
ALTER TABLE public.tenants ADD COLUMN IF NOT EXISTS is_demo BOOLEAN NOT NULL DEFAULT FALSE;
