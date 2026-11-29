-- Durable upload fingerprints, API idempotency, job outbox, and approval state.
-- Safe to apply more than once. Run before deploying code that uses these tables.

CREATE TABLE IF NOT EXISTS public.document_fingerprints (
    id          SERIAL PRIMARY KEY,
    kind        VARCHAR(24) NOT NULL,
    digest      VARCHAR(64) NOT NULL,
    document_id INTEGER NOT NULL REFERENCES public.documents(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_document_fingerprints_kind_digest UNIQUE (kind, digest)
);

CREATE INDEX IF NOT EXISTS idx_document_fingerprints_document_id
    ON public.document_fingerprints(document_id);

CREATE TABLE IF NOT EXISTS public.idempotency_requests (
    id               SERIAL PRIMARY KEY,
    scope            VARCHAR(200) NOT NULL,
    key              VARCHAR(200) NOT NULL,
    request_hash     VARCHAR(64) NOT NULL,
    state            VARCHAR(20) NOT NULL DEFAULT 'in_progress',
    response         JSONB,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    lease_expires_at TIMESTAMPTZ NOT NULL,
    expires_at       TIMESTAMPTZ NOT NULL,
    lease_token      VARCHAR(36) NOT NULL,
    CONSTRAINT uq_idempotency_requests_scope_key UNIQUE (scope, key)
);

CREATE INDEX IF NOT EXISTS idx_idempotency_requests_expires_at
    ON public.idempotency_requests(expires_at);

CREATE TABLE IF NOT EXISTS public.document_processing_outbox (
    id           SERIAL PRIMARY KEY,
    document_id  INTEGER NOT NULL REFERENCES public.documents(id) ON DELETE CASCADE,
    state        VARCHAR(20) NOT NULL DEFAULT 'pending',
    job_id       INTEGER,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   VARCHAR(300),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    dispatched_at TIMESTAMPTZ,
    CONSTRAINT uq_document_processing_outbox_document_id UNIQUE (document_id)
);

CREATE INDEX IF NOT EXISTS idx_document_processing_outbox_state
    ON public.document_processing_outbox(state);

CREATE TABLE IF NOT EXISTS public.research_approval_states (
    thread_id     VARCHAR(36) PRIMARY KEY,
    current_round INTEGER NOT NULL DEFAULT 0,
    state         VARCHAR(20) NOT NULL DEFAULT 'pending',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
