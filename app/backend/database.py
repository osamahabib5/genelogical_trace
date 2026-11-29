"""
Database models and session management
"""

from sqlalchemy import (
    Column,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, Session, sessionmaker
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import event
from datetime import datetime, timezone
from pgvector.sqlalchemy import Vector
from config import settings
from async_operations_logging import async_operation, log_event

Base = declarative_base()


class Document(Base):
    __tablename__ = "documents"

    id = Column(Integer, primary_key=True)
    title = Column(String(255), nullable=False)
    document_type = Column(String(50), nullable=False)
    file_name = Column(String(255), nullable=False)
    content = Column(Text)
    upload_date = Column(DateTime, default=datetime.utcnow)
    uploaded_by = Column(String(255))
    doc_metadata = Column(JSONB, default={})

    # Relationships
    chunks = relationship("DocumentChunk", back_populates="document", cascade="all, delete-orphan")
    ancestry_data = relationship("AncestryData", back_populates="document", cascade="all, delete-orphan")
    footnotes = relationship("DocumentFootnote", back_populates="document", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Document(id={self.id}, title='{self.title}', type='{self.document_type}')>"


class DocumentFingerprint(Base):
    """Unique content fingerprints mapped to the canonical document row."""

    __tablename__ = "document_fingerprints"
    __table_args__ = (
        UniqueConstraint("kind", "digest", name="uq_document_fingerprints_kind_digest"),
        Index("idx_document_fingerprints_document_id", "document_id"),
    )

    id = Column(Integer, primary_key=True)
    kind = Column(String(24), nullable=False)
    digest = Column(String(64), nullable=False)
    document_id = Column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class IdempotencyRequest(Base):
    """Cached result and lease for a client-supplied idempotency key."""

    __tablename__ = "idempotency_requests"
    __table_args__ = (
        UniqueConstraint("scope", "key", name="uq_idempotency_requests_scope_key"),
        Index("idx_idempotency_requests_expires_at", "expires_at"),
    )

    id = Column(Integer, primary_key=True)
    scope = Column(String(200), nullable=False)
    key = Column(String(200), nullable=False)
    request_hash = Column(String(64), nullable=False)
    state = Column(String(20), nullable=False, default="in_progress")
    response = Column(JSONB)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    lease_expires_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    lease_token = Column(String(36), nullable=False)


class DocumentProcessingOutbox(Base):
    """Durable request to enqueue processing after the document transaction commits."""

    __tablename__ = "document_processing_outbox"
    __table_args__ = (
        UniqueConstraint("document_id", name="uq_document_processing_outbox_document_id"),
        Index("idx_document_processing_outbox_state", "state"),
    )

    id = Column(Integer, primary_key=True)
    document_id = Column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    state = Column(String(20), nullable=False, default="pending")
    job_id = Column(Integer)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(String(300))
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    dispatched_at = Column(DateTime(timezone=True))


class ResearchApprovalState(Base):
    """Current human-review round, serialized per LangGraph thread."""

    __tablename__ = "research_approval_states"

    thread_id = Column(String(36), primary_key=True)
    current_round = Column(Integer, nullable=False, default=0)
    state = Column(String(20), nullable=False, default="pending")
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        Index("idx_chunks_search_vector", "search_vector", postgresql_using="gin"),
    )

    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False)
    chunk_text = Column(Text, nullable=False)
    chunk_number = Column(Integer)
    embedding = Column(Vector(768))
    # Full-text search column kept in sync by Postgres (hybrid retrieval).
    search_vector = Column(
        TSVECTOR,
        Computed("to_tsvector('english', coalesce(chunk_text, ''))", persisted=True),
    )

    # Relationships
    document = relationship("Document", back_populates="chunks")
    footnotes = relationship("DocumentFootnote", back_populates="chunk", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<DocumentChunk(id={self.id}, document_id={self.document_id})>"


class DocumentFootnote(Base):
    __tablename__ = "document_footnotes"

    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False)
    chunk_id = Column(Integer, ForeignKey("document_chunks.id"), nullable=True)
    footnote_number = Column(String(20))   # e.g. "120", "121"
    footnote_text = Column(Text)           # Full citation text
    page_number = Column(Integer, nullable=True)

    # Relationships
    document = relationship("Document", back_populates="footnotes")
    chunk = relationship("DocumentChunk", back_populates="footnotes")

    def to_dict(self):
        return {
            "footnote_number": self.footnote_number,
            "footnote_text": self.footnote_text,
            "page_number": self.page_number
        }

    def __repr__(self):
        return f"<DocumentFootnote(id={self.id}, number='{self.footnote_number}')>"


class AncestryData(Base):
    __tablename__ = "ancestry_data"
    __table_args__ = (
        Index("idx_ancestry_search_vector", "search_vector", postgresql_using="gin"),
    )

    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False)
    person_name = Column(String(255))
    birth_date = Column(String(50))
    birth_location = Column(String(255))
    death_date = Column(String(50))
    death_location = Column(String(255))
    occupation = Column(String(255))
    relation_type = Column(String(100))
    related_to = Column(String(255))
    raw_text = Column(Text)
    embedding = Column(Vector(768))
    extraction_date = Column(DateTime, default=datetime.utcnow)
    # Full-text search over name + raw text (hybrid retrieval).
    search_vector = Column(
        TSVECTOR,
        Computed(
            "to_tsvector('english', coalesce(person_name, '') || ' ' || coalesce(raw_text, ''))",
            persisted=True,
        ),
    )

    # Relationships
    document = relationship("Document", back_populates="ancestry_data")

    def to_dict(self):
        return {
            "id": self.id,
            "person_name": self.person_name,
            "birth_date": self.birth_date,
            "birth_location": self.birth_location,
            "death_date": self.death_date,
            "death_location": self.death_location,
            "occupation": self.occupation,
            "relation_type": self.relation_type,
            "related_to": self.related_to,
            "raw_text": self.raw_text
        }

    def __repr__(self):
        return f"<AncestryData(id={self.id}, person={self.person_name})>"


class QueryHistory(Base):
    __tablename__ = "query_history"

    id = Column(Integer, primary_key=True)
    query_text = Column(Text, nullable=False)
    results = Column(JSONB)
    query_date = Column(DateTime, default=datetime.utcnow)
    relevance_score = Column(Integer)

    def __repr__(self):
        return f"<QueryHistory(id={self.id}, query='{self.query_text[:50]}...')>"


# Create engine
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=settings.database_pool_size,
    max_overflow=settings.database_max_overflow,
    echo=False,
)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class LoggedAsyncSession(AsyncSession):
    """AsyncSession that reports lifecycle without query values or SQL text."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._operation_session_id = hex(id(self))
        log_event(
            "database.session", "created", "completed",
            session_id=self._operation_session_id,
        )

    async def close(self) -> None:
        async with async_operation(
            "database.session", "close", session_id=self._operation_session_id
        ):
            await super().close()


def _instrument_async_engine(async_sqlalchemy_engine, label: str) -> None:
    """Observe asyncpg connection creation and pool lease lifecycle safely."""
    sync_engine = async_sqlalchemy_engine.sync_engine

    def connecting(dialect, connection_record, cargs, cparams):
        log_event(label, "connection_connecting", "started")

    async def configure_pgvector(dbapi_connection):
        from pgvector.asyncpg import register_vector

        schema = await dbapi_connection.fetchval(
            """
            SELECT n.nspname
            FROM pg_extension e
            JOIN pg_namespace n ON n.oid = e.extnamespace
            WHERE e.extname = 'vector'
            """
        )
        if schema:
            await register_vector(dbapi_connection, schema=schema)
            return schema
        raise RuntimeError("PostgreSQL pgvector extension is not installed")

    def connected(dbapi_connection, connection_record):
        async def connection_setup(asyncpg_connection):
            try:
                schema = await configure_pgvector(asyncpg_connection)
                log_event(
                    label, "connection_connected", "completed",
                    connection_id=hex(id(dbapi_connection)),
                    pgvector_schema=schema,
                )
            except Exception as exc:
                log_event(
                    label, "pgvector_codec_registration", "failed",
                    connection_id=hex(id(dbapi_connection)),
                    error=exc,
                )
                raise

        dbapi_connection.run_async(connection_setup)

    def checked_out(dbapi_connection, connection_record, connection_proxy):
        log_event(
            label, "connection_checked_out", "completed",
            connection_id=hex(id(dbapi_connection)),
        )

    def checked_in(dbapi_connection, connection_record):
        log_event(
            label, "connection_released", "completed",
            connection_id=hex(id(dbapi_connection)) if dbapi_connection else None,
        )

    def closed(dbapi_connection, connection_record):
        log_event(
            label, "connection_closed", "completed",
            connection_id=hex(id(dbapi_connection)),
        )

    def failed(exception_context):
        exc = exception_context.original_exception
        log_event(
            label, "connection_or_statement_failed", "failed",
            error=exc if isinstance(exc, BaseException) else RuntimeError("database operation failed"),
        )

    event.listen(sync_engine, "do_connect", connecting)
    event.listen(sync_engine, "connect", connected)
    event.listen(sync_engine, "checkout", checked_out)
    event.listen(sync_engine, "checkin", checked_in)
    event.listen(sync_engine, "close", closed)
    event.listen(sync_engine, "handle_error", failed)


def _async_database_url(database_url: str):
    """Build an asyncpg URL while translating libpq's sslmode option."""
    url = make_url(database_url)
    drivername = url.drivername
    if drivername.startswith("postgresql+"):
        drivername = "postgresql+asyncpg"
    elif drivername in {"postgresql", "postgres"}:
        drivername = "postgresql+asyncpg"
    query = dict(url.query)
    sslmode = query.pop("sslmode", None)
    connect_args = {}
    if sslmode:
        connect_args["ssl"] = str(sslmode)
    return url.set(drivername=drivername, query=query), connect_args


async_database_url, async_connect_args = _async_database_url(settings.database_url)
async_engine = create_async_engine(
    async_database_url,
    pool_pre_ping=True,
    pool_size=settings.database_pool_size,
    max_overflow=settings.database_max_overflow,
    connect_args=async_connect_args,
    echo=False,
)


_instrument_async_engine(async_engine, "database.primary")
AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=LoggedAsyncSession,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)

# Azure engine for dual writing
azure_engine = None
AzureSessionLocal = None
azure_async_engine = None
AzureAsyncSessionLocal = None
if settings.azure_postgres_connection_string:
    azure_engine = create_engine(
        settings.azure_postgres_connection_string,
        pool_pre_ping=True,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        echo=False,
    )
    AzureSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=azure_engine)
    azure_async_url, azure_async_connect_args = _async_database_url(
        settings.azure_postgres_connection_string
    )
    azure_async_engine = create_async_engine(
        azure_async_url,
        pool_pre_ping=True,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        connect_args=azure_async_connect_args,
        echo=False,
    )
    _instrument_async_engine(azure_async_engine, "database.azure")
    AzureAsyncSessionLocal = async_sessionmaker(
        bind=azure_async_engine,
        class_=LoggedAsyncSession,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def create_tables():
    """Create all tables in the database"""
    Base.metadata.create_all(bind=engine)
    if azure_engine:
        Base.metadata.create_all(bind=azure_engine)


async def create_tables_async():
    """Create/verify application tables using async connections."""
    async with async_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    if azure_async_engine:
        async with azure_async_engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)


async def dispose_async_engines() -> None:
    """Close async SQLAlchemy pools during API/worker shutdown."""
    await async_engine.dispose()
    if azure_async_engine:
        await azure_async_engine.dispose()
