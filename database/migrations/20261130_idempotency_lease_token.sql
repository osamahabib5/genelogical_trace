-- Add the lease token to an existing idempotency table and initialize old rows.
-- Safe to apply more than once.

ALTER TABLE public.idempotency_requests
    ADD COLUMN IF NOT EXISTS lease_token VARCHAR(36);

UPDATE public.idempotency_requests
SET lease_token = gen_random_uuid()::VARCHAR
WHERE lease_token IS NULL;

ALTER TABLE public.idempotency_requests
    ALTER COLUMN lease_token SET NOT NULL;
