-- Optional volunteer-facing assignment instructions. Existing rows remain unchanged.
ALTER TABLE public.ministry_duty_assignments ADD COLUMN IF NOT EXISTS note VARCHAR(500);
