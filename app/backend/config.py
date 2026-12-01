from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database
    # Set DATABASE_URL in .env to your Supabase connection string
    # (Supabase Dashboard → Project Settings → Database → Connection string)
    database_url: str = "postgresql://postgres:postgres@localhost:5432/postgres"
    # Keep per-process pools small; API and worker have independent pools.
    database_pool_size: int = 3
    database_max_overflow: int = 1
    document_queue_pool_min_size: int = 1
    document_queue_pool_max_size: int = 2
    document_worker_concurrency: int = 1
    # Total attempts including the initial run (3 means two retries).
    document_job_max_attempts: int = 3
    document_job_retry_wait_seconds: int = 5
    # A queued or processing document must be this old before recovery considers it.
    document_stale_queue_minutes: int = 10

    # Azure Database (for dual writing)
    azure_postgres_connection_string: str = ""

    # File upload
    upload_directory: str = "uploads"
    max_upload_size: int = 1000 * 1024 * 1024  # 1000MB

    # CORS
    allowed_origins: str = ""

    ## LLM Provider — "deepseek" (primary), "groq" (secondary),
    # "openai", "ollama", or "azure-foundry"
    llm_provider: str = "deepseek"

    # DeepSeek (primary)
    deepseek_api_key: str = ""
    deepseek_model: str = "deepseek-v4-pro"
    deepseek_base_url: str = "https://api.deepseek.com"

    # OpenAI
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"

    # Groq (secondary)
    groq_api_key: str = ""
    groq_model: str = "llama-3.1-8b-instant"

    # Ollama
    ollama_base_url: str = "http://localhost:11434"
    ollama_chat_model: str = "llama3.2:1b"
    ollama_embed_model: str = "nomic-embed-text"

    # Azure Foundry / Azure AI Endpoint
    # These will be mapped from AZURE_FOUNDRY_ENDPOINT, etc.
    azure_foundry_embed_version: str = ""
    azure_foundry_endpoint: str = ""
    azure_foundry_chat_endpoint: str = ""
    azure_foundry_api_key: str = ""
    azure_foundry_chat_model: str = ""
    azure_foundry_embed_model: str = "text-embedding-3-small"

    # Embeddings provider — "ollama" (default), "openai", or "azure-foundry".
    # DeepSeek and Groq do not provide embedding endpoints.
    embedding_provider: str = "ollama"
    openai_embedding_model: str = "text-embedding-3-small"

    # Texts per embedding HTTP request. Larger batches mean fewer requests
    # and less per-request overhead, but a failed request loses the whole
    # batch. Tune via EMBED_BATCH_SIZE in .env.
    embed_batch_size: int = 128
    embedding_request_timeout_seconds: float = 120.0
    embedding_max_concurrency: int = 1
    async_operations_log_path: str = str(
        Path(__file__).resolve().parent / "async_operations_log.jsonl"
    )
    async_operations_log_timezone: str = "America/New_York"
    async_operations_log_max_bytes: int = 10 * 1024 * 1024
    async_operations_log_backup_count: int = 5

    # Embeddings dimension
    embedding_dimension: int = 768

    # Generation settings.
    # Keep max_tokens generous: DeepSeek "thinking" mode counts reasoning
    # tokens toward this budget, so a small limit yields empty answers.
    temperature: float = 0.1
    max_tokens: int = 1500
    # Number of document chunks passed to answer generation (final context size).
    max_results: int = 8
    # Fixed candidate depth for each retrieval leg. Keep this constant when
    # evaluating different final context sizes.
    retrieval_candidate_k: int = 20

    # Hybrid retrieval: fuse vector cosine + Postgres full-text search
    # (BM25-style keyword ranking) using Reciprocal Rank Fusion. Requires the
    # generated tsvector columns + GIN indexes in database/supabase_setup.sql;
    # the retrieval service falls back to vector-only if that leg is missing.
    # Measured on the 23-question eval set: hybrid fixed exact-name questions
    # (Q13 rubric 0->2) but regressed multi-hop/numeric ones (Q22 2->0) and
    # average rubric 1.609 -> 1.478, so the default is vector-only until
    # weighted RRF / query-type gating land.
    hybrid_search: bool = True
    # RRF smoothing constant: a chunk's fused score is the sum of
    # 1 / (rrf_k + rank) across the vector and keyword ranked lists.
    rrf_k: int = 60

    # Document processing pipeline.
    # False = direct regex + Ollama embeddings (fast, no LLM calls on upload).
    # True  = DeepSeek-powered agentic cleaning (slower, more thorough).
    use_agent_processing: bool = False

    # Semantic chunking: split documents on headings/paragraph boundaries and
    # prefix each chunk with a 'Section: ...' breadcrumb, with overlap only
    # inside a section (never across a heading boundary).
    # True  = semantic chunks; False = fixed 1000-char / 100-overlap sliding
    # window (baseline). Requires re-uploading documents to take effect.
    semantic_chunking: bool = False

    # Agent orchestration (LangGraph research agent, /api/queries/research)
    # Cumulative completion-token budget per research run.
    agent_token_budget: int = 4000
    # If the low-reasoning draft is empty/failed or verifier rejects its
    # citations, allow exactly one high-reasoning generation using same context.
    agent_high_reasoning_escalation: bool = True
    # True pauses each research run for human approval before returning.
    require_human_approval: bool = False

    # Security guardrail: run a second LLM pass after every /ask answer that
    # audits the draft against the retrieved context and replaces
    # unsupported (hallucinated / instruction-injected) answers with an
    # honest refusal. Costs one extra LLM call per query; disable with
    # VERIFY_ANSWERS=false in .env.
    verify_answers: bool = True

    def __init__(self, **data):
        super().__init__(**data)
        
        # Set embedding dimension based on the embeddings provider
        # Note: If using Azure Foundry for embeddings, ensure it matches your deployment
        if self.embedding_provider in ["openai", "azure-foundry"]:
            self.embedding_dimension = 1536
        else:  # ollama
            self.embedding_dimension = 768

    model_config = {
        "env_file": ".env",
        "extra": "ignore",
        "case_sensitive": False
    }


settings = Settings()
