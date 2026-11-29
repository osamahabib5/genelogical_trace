# Architecture Overview

This document provides a high‑level description of the main components and data flow for the Genealogy Ancestry Chatbot application. It complements the README by focusing on how the pieces fit together rather than how to use them.

---

## 1. System Components

### 1.1 Backend API (FastAPI)
- **Location:** `app/backend/`
- **Entry point:** `main.py` - configures FastAPI, mounts routers and database dependency.
- **Routes:**
  - `routes/documents.py` validates uploads, preflights content fingerprints, returns HTTP 202 for accepted uploads, exposes status polling, and handles listing/retrieval/deletion.
  - `routes/queries.py` handles idempotent search/chat (`/ask`), the LangGraph research agent (`/research`), person/family lookups, history, and approval commands.
- **Services:**
  - `document_processor.py` handles ingestion, text extraction, chunking and entity extraction.
  - `document_fingerprints.py` computes byte and normalized extracted-text fingerprints; `idempotency.py` stores request claims and cached responses.
  - `embedding_service.py` wraps the embeddings API — local Ollama `nomic-embed-text` by default, with OpenAI (`text-embedding-3-small`) and Azure Foundry as alternatives.
  - `retrieval_service.py` provides vector similarity searches against pgvector tables plus specialized ancestry queries. It also fuses vector cosine with Postgres full-text search (BM25-style `ts_rank`) via Reciprocal Rank Fusion, gated by `HYBRID_SEARCH` (see §1.10).
  - `llm_service.py` is responsible for generating chatbot responses using the selected language model — **DeepSeek** by default (primary), with **Groq** as secondary.
  - `agent_orchestration.py` builds the multi-step LangGraph research agent (`/research`) on top of the services above — classify → retrieve → generate → verify → approve.
  - `answer_verifier.py` runs the post-generation honesty audit on `/ask` — a second LLM pass that replaces unsupported (hallucinated / instruction-injected) drafts with an honest refusal.
  - `document_queue.py` registers the Procrastinate app and document job and dispatches the durable outbox; `document_processing.py` runs extraction, chunking, embeddings, footnote linking, ancestry extraction, and retry-safe storage in the worker.
- **Database models:**
  - Defined in `database.py` (including `DocumentFingerprint`, `IdempotencyRequest`, `DocumentProcessingOutbox`, and `ResearchApprovalState`).
  - Live database access uses the centralized SQLAlchemy `AsyncEngine` / `AsyncSessionLocal` factory. A centralized sync engine/session remains for offline scripts that need synchronous APIs.

### 1.2 Database (Supabase)
- **Supabase** (managed PostgreSQL) with the **pgvector** extension for storing numerical embeddings.
- **Connection:** configured through `DATABASE_URL` in `.env` (Supabase Dashboard → Project Settings → Database → Connection string).
- **Schema:** the base schema can be created with `database/supabase_setup.sql` or `Base.metadata.create_all`. Apply versioned application migrations explicitly; `create_all` does not replace required data backfills or Procrastinate's separate queue-schema migration.
- **Tables:** Documents, DocumentChunks, AncestryRecords, QueryHistory, DocumentFootnotes, DocumentFingerprints, IdempotencyRequests, DocumentProcessingOutbox, and ResearchApprovalStates.
- Embeddings are stored as vector columns so that similarity queries (cosine distance) can be run inside SQL.

#### Database Schema Diagram

```mermaid
erDiagram
    documents ||--o{ document_chunks : "1:N"
    documents ||--o{ ancestry_data : "1:N"
    documents ||--o{ document_footnotes : "1:N"
    documents ||--o{ document_fingerprints : "1:N"
    documents ||--o| document_processing_outbox : "1:0..1"
    document_chunks ||--o{ document_footnotes : "1:1 optional"

    documents {
        int id PK
        varchar title
        varchar document_type
        varchar file_name
        text content
        timestamp upload_date
        varchar uploaded_by
        jsonb doc_metadata
    }

    document_chunks {
        int id PK
        int document_id FK
        text chunk_text
        int chunk_number
        vector embedding
        tsvector search_vector
    }

    ancestry_data {
        int id PK
        int document_id FK
        varchar person_name
        varchar birth_date
        varchar birth_location
        varchar death_date
        varchar death_location
        varchar occupation
        varchar relation_type
        varchar related_to
        text raw_text
        vector embedding
        timestamp extraction_date
        tsvector search_vector
    }

    query_history {
        int id PK
        text query_text
        jsonb results
        timestamp query_date
        float relevance_score
    }

    document_footnotes {
        int id PK
        int document_id FK
        int chunk_id FK
        varchar footnote_number
        text footnote_text
        int page_number
    }

    document_fingerprints {
        int id PK
        varchar kind
        varchar digest
        int document_id FK
        timestamp created_at
    }

    idempotency_requests {
        int id PK
        varchar scope
        varchar key
        varchar request_hash
        varchar state
        jsonb response
        timestamp expires_at
    }

    document_processing_outbox {
        int id PK
        int document_id FK UK
        varchar state
        int job_id
        int attempts
    }

    research_approval_states {
        varchar thread_id PK
        int current_round
        varchar state
        timestamp updated_at
    }
```

`document_fingerprints` is unique on `(kind, digest)`, `idempotency_requests` on `(scope, key)`, and `document_processing_outbox` on `document_id`.

### 1.3 AI/ML Services
- **Embeddings provider:** OpenAI (or locally hosted model) used by `embedding_service`.
- **LLM provider:** The system defaults to the **DeepSeek** API (`deepseek-v4-pro`, OpenAI-compatible endpoint at `https://api.deepseek.com`), with **Groq** as a secondary option. `llm_service` wraps calls to either provider; embeddings come from a separate provider (local Ollama by default) because DeepSeek and Groq do not expose embedding endpoints.
- **Genealogical entity extraction:** A lightweight NLP routine in `DocumentProcessor` that pulls names, dates, relationships, locations, etc. from text using regex or simple heuristics.

### 1.4 Frontend (React)
- **Location:** `app/frontend/src/`
- **Main components:**
  - `Chatbot.js` – conversational UI, calls `/api/queries/ask` and displays sources.
  - `DocumentUpload.js` – file selection and upload form hitting `/api/documents/upload`.
  - `DocumentList.js` – lists uploaded documents with filters.
  - `FamilyTree.js` – fetches family connections via `/api/queries/family/{name}`.
- Served by the React dev server (`npm start`) on port 3000 in development; `npm run build` produces a production bundle that can be served by any static host.

### 1.5 Runtime Environment (venv)
The application runs as plain local processes — no Docker:

1. **Backend** – FastAPI + Uvicorn inside a Python virtual environment (`python -m venv venv`, then `uvicorn main:app --reload`). Port `8000`.
2. **Frontend** – React dev server via `npm start`. Port `3000`.
3. **Database** – hosted **Supabase** PostgreSQL (with pgvector). No local database container.

- **Environment variables** live in `.env` (copied from `.env.example`) and are read by `config.py` via pydantic-settings.
- **Runtime folders:** `uploads/` stores uploaded files; vector data lives in Supabase.

### 1.6 Agent Orchestration (LangGraph)
- **Location:** `app/backend/agent_orchestration.py`
- A stateful LangGraph workflow (`classify → retrieve → generate → verify → approve`) that reuses `embedding_service`, `RetrievalService`, `llm_service`, and the rule-based classifier.
- **Nodes:**
  - `classify` — `classify_generation_policy()` selects per-call completion cap and concise answer instruction; every on-topic LangGraph answer starts at low reasoning effort. Retrieval approach is selected independently. Simple entity/fact queries are routed to keyword lookup; comparison, relationship, and multi-step questions use similarity retrieval.
  - `retrieve` — embeds the query and applies the selected strategy. Keyword lookup extracts a named entity (such as `F. Adam`) and searches document text/person names, with vector fallback. Similarity uses vector retrieval, or vector + Postgres full-text RRF when `HYBRID_SEARCH=true`.
  - `generate` — drafts the answer under the policy's per-call cap, with concise-answer instructions that still allow complete lists/multi-part answers. On empty/provider-error generation, or after unsupported/malformed low-effort verification, it can regenerate once at high effort using the same retrieved context. The separate cumulative usage counter (`AGENT_TOKEN_BUDGET`) remains run-level accounting, not a per-call limit.
  - `verify` — a separate no-reasoning call capped at 96 completion tokens accepts exact `OK` or `UNSUPPORTED` with bracketed/plain numeric citation IDs or `none`. It normalizes IDs and records a `supported`, `unsupported`, `malformed`, or verifier-error status; only exact `OK` is verified. The direct `/ask` verifier uses its own 128-token cap and structured verdict prompt.
  - `approve` — with `REQUIRE_HUMAN_APPROVAL=true` (the current default), LangGraph interrupts and the React chatbot or lineage summary shows the draft, evidence, verifier note, and Approve / Request revision controls. `approve` completes the graph. `revise` requires feedback, regenerates using the same retrieved context, re-verifies, then pauses for a fresh decision. With the setting false, the node auto-approves.
- **State & resume:** the graph is keyed by `thread_id` and currently uses in-memory `MemorySaver`. The API resumes a paused run through `POST /api/queries/research/{thread_id}/approve?decision=approve|revise`; revision requests also include JSON feedback. The per-thread approval round and command idempotency result are persisted, but MemorySaver graph state and the React pending-review card do not survive process restart or browser refresh. A persistent LangGraph checkpointer is still required for restart-durable pending approvals.
- **Frontend routing:** the React chatbot and Family Lineage Explorer's generated AI summary call `/api/queries/research`, not the direct `/api/queries/ask` route. `/ask` remains available to API callers and does not use the LangGraph approval pause. Retrieval-only family and document-search endpoints are unchanged.
- **Intent gate:** before `run_research`, `/research` checks for standalone greetings and clearly unrelated requests. Those get one short LLM reply with reasoning disabled and bypass embedding, retrieval, verification, and approval. It returns `research_bypassed: true` with no sources. Ambiguous requests continue to LangGraph to avoid discarding questions about unfamiliar uploaded material.
- **Failure behavior:** the `/research` endpoint falls back to direct RAG if the agent raises an exception; that fallback does not enter human review, and the UI shows a notice. Every agent node records timings and tool calls into `rag_summary.json`.
- **Routing implementation:** `classify_retrieval_approach()` and `extract_keyword_target()` in `llm_service.py` populate `retrieval_approach` / `retrieval_keyword` in graph state; `node_retrieve()` in `agent_orchestration.py` selects the matching RetrievalService calls and records the route in call logs.
- **Generation policy and telemetry:** `classify_generation_policy()` lives in `llm_service.py`. `/ask` and LangGraph pass its per-call policy to provider adapters; call traces and `agent_evaluation.py` output record the selected profile and token cap. DeepSeek reasoning tokens count against the same 4,096-token completion allowance, and an empty response triggers at most one no-reasoning retry. The evaluator separately records generation, verification, judge, and total retry counts. The judge uses a separate no-reasoning 512-token cap.
- **Verifier and latency diagnostics:** verifier call traces distinguish provider-call success from the semantic verdict, and preserve a capped malformed response for debugging. Evaluation rows record summed per-node seconds for classify, retrieve, generate, verify, and approve; the summary averages each node across runs that reached it. Repeated nodes, such as human-requested revisions, are summed per run. These measurements help identify whether model generation, retrieval/embedding, verification, or another stage dominates latency.
- **Low-first escalation:** enabled by `AGENT_HIGH_REASONING_ESCALATION` (default true). A dedicated `escalate` node commits mode, reason, and the one-time-used flag; conditional route functions only inspect committed state. Escalation retains the selected completion cap and context, and does not repeat retrieval. Verifier errors do not trigger escalation; the existing fail-open behavior remains. DeepSeek reasoning tokens share the completion allowance, so a high-effort fallback may trade more latency/cost for potential answer recovery; evaluation records per-attempt mode, elapsed time, tokens, and estimated cost to measure that trade-off. Evaluation path metrics include the optional escalation node.
- **Escalation diagnostics and privacy:** every attempt stores a 1,200-character-capped draft and verifier-response preview, explicit truncation metadata, mode, cap, latency, usage, verifier status/reason, and escalation reason. The verifier protocol distinguishes unsupported citation IDs from unsupported factual claims; malformed output remains unverified, and legacy/ambiguous output is not assigned an invented category. `rag_summary.json` and agent evaluation rows include only up to 30 retrieved chunk/document/record identifiers and page/chunk numbers, never passage or footnote text. Evaluation summaries count verifier outcomes, explicit unsupported categories, and escalation reasons. Because the draft preview may still contain document-derived content, protect these logs with normal access and retention controls.

### 1.7 Document Chunking (fixed vs. semantic)
- **Location:** `document_processor.py` (behind `SEMANTIC_CHUNKING` in `.env` / `config.py`).
- **Fixed window (default):** `CHUNK_SIZE=1000` chars, `OVERLAP=100` — a sliding window over raw extracted text that may split mid-paragraph or across section boundaries.
- **Semantic chunking (opt-in):** blocks are grouped into sections by heading (Word `Heading 1/2/3` styles for DOCX; a title-case / ALL-CAPS heuristic for PDF/TXT/JSON). Consecutive headings nest into breadcrumbs (`Fused Legacies > Life After the War`), long sections are split with overlap applied **only inside the section**, and every chunk is stored with a `Section: ...` breadcrumb prefix so retrieved chunks are self-contained.
- Both paths feed the same embedding + storage pipeline; switching strategies requires re-uploading documents. `rag_evaluation.py` is the A/B instrument for comparing the two (see README).
- **Measured result:** on the 2023 SOFAFEA journal (7 multi-hop/list eval questions), semantic chunking raised context precision 0.68 → 0.79 but dropped context recall 0.48 → 0.32 and average rubric score 1.29 → 1.14. The fixed window + overlap remains the default; `SEMANTIC_CHUNKING` ships as an opt-in experiment.

### 1.8 RAG Evaluation (custom judges + ragas)
- **Location:** `rag_evaluation.py` (repo root); results appended as JSON Lines to `app/backend/rag_evaluation_results.json`.
- Runs every question in `sofafea_rag_eval.md` through the real pipeline and measures retrieval quality (context precision/recall, entity recall), generation quality (faithfulness, answer relevancy, semantic similarity, 0/1/2 rubric), plus per-step timings and cost.
- `--evaluator custom|ragas|both` selects the judge layer: hand-rolled prompts (default) and/or the `ragas==0.2.15` library, which uses DeepSeek via its OpenAI-compatible API and local Ollama embeddings — judge calls and embeddings keep the same privacy/cost posture as production. `--tag` labels A/B variants, and full retrieved contexts are stored per question so both judge layers score the identical inputs.

### 1.9 Security Guardrails
- **Prompt-injection defense (`llm_service.py`):** retrieved chunk and ancestry text is injected only into the user message, wrapped in `<retrieved_document>` delimiters, with angle brackets HTML-escaped so documents cannot inject their own closing tag or fake instructions. The system prompt's SECURITY RULES treat tag contents strictly as data, and a runtime assertion rejects caller-supplied prompts that carry the data-plane delimiters.
- **Verifier-enforced honesty rule (`answer_verifier.py`):** after every `/ask` generation (gated by `VERIFY_ANSWERS=true`), a second LLM pass audits each claim against the retrieved context (`supported` / `partial` / `unsupported`); `unsupported` drafts are replaced with an honest refusal, the verifier fails open on its own errors, and verdict / reason / tokens / cost land in `rag_summary.json` (~2s, ~$0.0027 per query measured).
- **Upload validation (`routes/documents.py`):** extension whitelist plus magic-byte checks (PDF `%PDF-`, DOCX `PK`, UTF-8 for TXT/JSON), empty-file rejection, size cap, and UUID-prefixed filenames.

### 1.10 Hybrid Retrieval (vector + full-text, RRF)
- **Why:** pure vector cosine misses exact names, abbreviations (`J. Perkins` vs `Joshua Perkins`), and keyword-critical queries; a lexical leg fixes those without adding infrastructure.
- **What changed:** `document_chunks` and `ancestry_data` gained a generated `tsvector` column (`search_vector`, `to_tsvector('english', ...)`) with a GIN index — declared in `database/supabase_setup.sql` (including an idempotent `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` block for existing databases) and in the SQLAlchemy models so fresh `create_all` installs get it too.
- **How:** `RetrievalService.search_hybrid_chunks()` / `search_hybrid_ancestry()` run the vector cosine query and a `websearch_to_tsquery` full-text query, then fuse the two ranked lists with Reciprocal Rank Fusion — score = Σ 1 / (k + rank) with `RRF_K=60` — so a chunk ranked high in both lists wins. `/search`, `/ask`, and the LangGraph `retrieve` node call the hybrid methods when `HYBRID_SEARCH=true`.
- **Graceful rollout:** if the full-text leg errors (e.g. the migration hasn't run yet), the service logs a warning and falls back to vector-only, so the flag never breaks retrieval.
- **Trade-offs:** plus — zero new infrastructure (Postgres FTS lives in the same Supabase instance), ~1–5 ms added latency, no token cost, ingestion unchanged (generated column). Minus — `ts_rank` is term-frequency based, not literal BM25 (true BM25 would need OpenSearch/ParadeDB), and both legs share one database, so hybrid cannot mask a broken vector index.
- **Decision (measured):** A/B on the 23-question set fixed the exact-name questions (Q13 rubric 0→2) and lifted faithfulness 0.856→0.923, but regressed multi-hop/numeric questions (Q11, Q19, Q22) and average rubric 1.609→1.478 — so the default is vector-only (`HYBRID_SEARCH=false`); the hybrid path stays available behind the flag. Next: weighted RRF, query-type gating, then a cross-encoder reranker.

### 1.11 Durable asynchronous document ingestion (Procrastinate)
- **Queue:** `document_queue.py` uses Procrastinate 3.12.0 with its async Psycopg 3 connector and the existing `DATABASE_URL`/Supabase PostgreSQL database. Procrastinate's own versioned schema is required; it is not a hand-written job table and is not applied automatically by FastAPI startup.
- **Upload validation and deduplication:** `POST /api/documents/upload` checks extension, size, and magic bytes, then extracts searchable text before accepting the upload. Extraction and hashing run off the FastAPI event loop. The system computes SHA-256 fingerprints of the original bytes and of extracted text after Unicode NFC normalization, whitespace-run collapse, and trimming. The text fingerprint ignores filename and file metadata but preserves case, punctuation, and numbers; this is exact normalized-text matching, not fuzzy or semantic matching. The extracted text used later for processing is not rewritten by fingerprint normalization.
- **Upload idempotency:** the frontend sends an `Idempotency-Key` for each logical upload and reuses it on retries. The request fingerprint covers the file-byte hash, filename, and document type. Reusing the same key and payload replays the cached response for 24 hours; reusing it with a different payload returns `409 Conflict`. A different key for already-uploaded content is handled as a duplicate and returns `409` with the existing document ID, title, and status. `/search`, `/ask`, and `/research` also support request idempotency; approval/revision commands require a key and include the approval round in their command identity.
- **Transactional outbox:** when accepting a new document, the API commits the queued document, its two uniquely constrained fingerprints, its idempotency response, and its `document_processing_outbox` row together. It then attempts immediate dispatch; the worker's outbox poller retries pending dispatches. This closes the database-commit/queue-enqueue gap. `document_fingerprints` has a unique constraint on `(kind, digest)`, and `document_processing_outbox.document_id` is unique.
- **Worker role and delivery guarantees:** `run_document_worker.py` is a separate process. Each task opens short-lived SQLAlchemy sessions; it never receives a request session or `UploadFile`. Processing is at-least-once, not exactly-once: the worker claims a document before processing, duplicate delivery is guarded, and direct-pipeline rows are replaced atomically after embeddings are ready. The optional `USE_AGENT_PROCESSING` path clears prior rows before invoking its existing agent storage tool. Transient provider/database failures use bounded retries.
- **Deletion coordination:** a stale job skips processing if its document was deleted before it was claimed. Deletion of a currently processing document returns `409`; a repeated deletion of an already-missing document returns `404`.
- **Status and errors:** metadata records `queued`, `processing`, `completed`, or `failed`, plus stage/progress, job ID, and a short safe error. `GET /api/documents/{id}/status` exposes only those fields and result counts. The React uploader polls every two seconds and stops on terminal status. Stack traces, secrets, and document contents are not in this response.
- **Retries and observability:** only recognized transient network/provider/PostgreSQL failures are wrapped in the task's `RetryStrategy`; default is three total attempts with exponential wait. Invalid files and other permanent failures are marked failed and are not retried. Deduplication logs include IDs and fingerprint type/status, not extracted text or raw idempotency keys.
- **Application migration and backfill:** before deploying code that uses these tables, apply `database/migrations/20261128_document_idempotency.sql` to the target database. Then, from `app/backend`, run `python backfill_document_fingerprints.py --dry-run`, review collisions and un-fingerprinted documents, and run `python backfill_document_fingerprints.py --apply` only when safe. The backfill does not merge or delete records; preserve colliding documents and resolve their canonical fingerprint mapping before considering the backfill complete. The reported dry-run examined 3 documents with no collisions or extraction failures; `--apply` has not been confirmed. Procrastinate's schema migration remains a separate operator step.
- **Connection budget:** SQLAlchemy pools are configurable and default to size 3 + overflow 1 per process; queue pools default to min 1 / max 2. Worker concurrency defaults to 1. One API process plus one worker therefore permits about 12 application connections at the configured ceilings (excluding optional Azure dual-write and other clients), within the observed database cap of 60. Recalculate if process counts or services change; a `pg_stat_activity` snapshot is not a sizing guarantee.
- **Storage limitation:** local upload paths work only when API and worker share a host/filesystem. Multi-host deployments must move uploads to shared durable object storage and pass a storage key to the worker.
- **Operator commands** (run from `app/backend`, after installing requirements):
  ```bash
  procrastinate --app=document_queue.app schema --apply
  python run_document_worker.py
  python requeue_stale_document_jobs.py
  ```

### 1.12 Async PostgreSQL and embedding I/O
- **Application SQL:** `database.py` owns the `asyncpg`-backed SQLAlchemy `AsyncEngine` and `async_sessionmaker`; upload/status/document routes, `/ask`, `/research`, retrieval methods, document persistence, and stale-job recovery await database operations. Each request/job creates and closes its own `AsyncSession`; sessions are not shared between concurrent tasks.
- **Queue isolation:** Procrastinate remains on its existing Psycopg connector, schema, locks, and retry policy. It has a separate pool. The async SQL access change itself requires no schema migration, but the fingerprint/idempotency/outbox/approval feature requires the explicit application migration described in §1.11; Procrastinate's queue schema is migrated separately.
- **Pool budget:** SQLAlchemy defaults are pool size 3 plus overflow 1 per engine/process. Procrastinate defaults to max size 2. One API process and one worker therefore have an approximate primary-database ceiling of 12 connections (4 SQLAlchemy + 2 queue per process), excluding optional Azure dual-write and external clients. Recalculate for additional processes and the shared 60-connection database cap.
- **Embeddings:** a process-lifetime `httpx.AsyncClient` handles Ollama `/api/embed`; configured OpenAI/Azure embedding backends use async SDK clients. Request timeout defaults to 120 seconds and `EMBEDDING_MAX_CONCURRENCY=1` bounds simultaneous embedding requests. Only transient network/timeouts and retryable provider statuses receive a bounded retry. Clients and async SQLAlchemy pools close at API/worker shutdown.
- **CPU work:** PDF/DOCX extraction, footnote processing, and ancestry parsing run in `asyncio.to_thread` so file/CPU parsing does not monopolize the event loop. LLM completion transport remains synchronous in this migration; the direct `/ask` verifier runs in a thread, and LangGraph runs its synchronous nodes through its async graph executor.
- **Sync compatibility:** `retrieval_service_sync.py` serves the synchronous `rag_evaluation.py` CLI. `extract_entities.py` intentionally uses the centralized sync SQLAlchemy and embedding APIs. `DatabaseStorageTool._run` remains as a sync compatibility entry point; live async agent execution uses `_arun`, which awaits embeddings and uses its own `AsyncSession`.
- **Setup:** install updated `app/backend/requirements.txt` in the existing venv to add `asyncpg`. For document idempotency and the transactional outbox, apply the application SQL migration and backfill as described in §1.11.

## 2. Data Flow

1. **Document ingestion:**
   - The frontend uploads a file with an `Idempotency-Key`. The API validates it and computes byte and normalized-text fingerprints before acceptance; a request with a different key for matching content gets `409`, while a same-key/same-payload retry replays the original response.
   - For an accepted document, the API atomically commits the queued document, fingerprints, cached idempotency response, and outbox row, then returns HTTP 202. An outbox dispatcher enqueues the document ID in Procrastinate; a separate worker performs full extraction, chunking (fixed or semantic), embedding, footnote linking, and ancestry extraction.
   - The worker publishes processing status for frontend polling. Delivery is at-least-once, with document claims and retry-safe storage (atomic row replacement in the direct pipeline) protecting retries.

2. **Semantic search and chatbot queries:**
   - When a query is received (`/search` or `/ask`), the backend obtains an embedding for the query text.
   - `RetrievalService` executes vector similarity queries on the `document_chunks` and/or ancestry tables to find top‑k matches. With `HYBRID_SEARCH=true` it also runs a Postgres full-text query and fuses the two ranked lists via Reciprocal Rank Fusion (see §1.10).
   - For `/ask` endpoints, the top results are packaged as delimited, escaped context (`<retrieved_document>` blocks) and passed to `llm_service.generate_response()`, which composes a prompt and posts it to the LLM. With `VERIFY_ANSWERS=true`, `answer_verifier.py` then audits the draft against the retrieved context and may replace unsupported answers with an honest refusal before the response is returned to the frontend.
   - `/search`, `/ask`, and `/research` can use idempotency keys to replay identical client retries without repeating model work or query-history writes. All queries are optionally logged in `QueryHistory`.

3. **Approval and revision commands:**
   - Approval/revision commands require an `Idempotency-Key` and approval round. The database serializes each thread's round transition and replays completed command responses; the in-memory LangGraph checkpointer still prevents resuming pending graph work after an API restart.

4. **Agentic research (`/research`):**
   - A lightweight intent gate first short-circuits standalone greetings and clearly unrelated requests to one brief LLM response. Other queries enter the LangGraph workflow, which classifies, retrieves context, generates a draft, verifies citations, and waits for human approval when enabled. Per-node timings and tool calls are logged to `rag_summary.json`. On graph errors, the endpoint falls back to the direct `/ask`-style pipeline, which does not use the approval pause.

5. **Family/person lookups:**
   - Requests to `/person/{name}` and `/family/{name}` trigger specialized database queries that use indexed ancestry data to locate matching records or connected family members.

6. **Frontend rendering:**
   - Results from API calls are presented in a user‑friendly manner: chat messages with sources, lists of documents, or tree visualizations built from returned records.

## 3. Extensibility Points

- **Adding new document types:** Extend `document_processor` to recognize additional file formats and update the database model.
- **Switching AI providers:** The `embedding_service` and `llm_service` are thin wrappers around provider SDKs; implementing new provider clients is straightforward.
- **Scaling:** The database is already a managed cloud service (Supabase); scale the backend by running multiple Uvicorn workers behind a load balancer and serve the built frontend from a CDN or static host.

## 4. Development Workflow

1. Edit code in `app/backend` or `app/frontend`.
2. Backend: restart Uvicorn (or let `--reload` pick up changes automatically).
3. Frontend: the React dev server hot-reloads on save.
4. Run tests (if added) with `pytest` in the venv or via the frontend's npm scripts.

---

This overview should help contributors and operators understand the high‑level architecture and how the core components interact. For usage examples and detailed setup instructions, refer back to `README.md`.
