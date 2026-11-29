ALTER TABLE public.sessions ADD COLUMN IF NOT EXISTS verification_requested_at timestamptz;
