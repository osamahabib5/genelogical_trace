"""Worker-side document processing and status helpers."""

import json
import logging
import time
import asyncio
from typing import Any, Dict, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from async_operations_logging import log_async_call, log_event
from database import (
    AncestryData,
    Document,
    DocumentChunk,
    DocumentFootnote,
    AsyncSessionLocal,
)
from document_processor import DocumentProcessor
from embedding_service import embedding_service
from rag_logging import rag_event_context, step_timer

logger = logging.getLogger(__name__)

SAFE_FAILURE_MESSAGE = "Document processing failed. Check the file and try again, or contact support."


@log_async_call("document.status")
async def update_document_status(
    document_id: int,
    status: str,
    *,
    stage: Optional[str] = None,
    progress: Optional[int] = None,
    error_message: Optional[str] = None,
    job_id: Optional[int] = None,
) -> bool:
    """Persist small status updates in a short independent SQLAlchemy session."""
    async with AsyncSessionLocal() as db:
        try:
            document = (
                await db.execute(select(Document).where(Document.id == document_id))
            ).scalar_one_or_none()
            if document is None:
                return False
            metadata = dict(document.doc_metadata or {})
            metadata.update({"status": status, "status_updated_at": time.time()})
            if stage is not None:
                metadata["processing_stage"] = stage[:80]
            if progress is not None:
                metadata["processing_progress"] = max(0, min(100, int(progress)))
            if error_message is not None:
                metadata["error_message"] = error_message[:240]
            else:
                metadata.pop("error_message", None)
            if job_id is not None:
                metadata["job_id"] = job_id
            document.doc_metadata = metadata
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


@log_async_call("document.status")
async def set_document_job_id(document_id: int, job_id: int) -> None:
    """Set queue correlation ID without overwriting a fast worker transition."""
    async with AsyncSessionLocal() as db:
        try:
            document = (
                await db.execute(select(Document).where(Document.id == document_id))
            ).scalar_one_or_none()
            if document is None:
                return
            metadata = dict(document.doc_metadata or {})
            metadata["job_id"] = job_id
            document.doc_metadata = metadata
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def _remove_previous_results(db: AsyncSession, document_id: int) -> None:
    """Clear partial output before retries, so a rerun cannot duplicate rows."""
    await db.execute(delete(DocumentFootnote).where(DocumentFootnote.document_id == document_id))
    await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
    await db.execute(delete(AncestryData).where(AncestryData.document_id == document_id))


@log_async_call("document.persistence")
async def cleanup_partial_results(document_id: int) -> None:
    """Remove rows written incrementally by the optional agent path on failure."""
    async with AsyncSessionLocal() as db:
        try:
            await _remove_previous_results(db, document_id)
            await db.commit()
        except Exception:
            await db.rollback()
            raise


async def _store_chunks_and_footnotes(db: AsyncSession, document_id, chunks, embeddings, chunk_footnote_map):
    if len(chunks) != len(embeddings):
        raise ValueError("Embedding count did not match the number of document chunks")
    chunk_objs = []
    for i, (chunk, emb) in enumerate(zip(chunks, embeddings)):
        chunk_obj = DocumentChunk(
            document_id=document_id, chunk_text=chunk, chunk_number=i, embedding=emb
        )
        db.add(chunk_obj)
        chunk_objs.append(chunk_obj)
    await db.flush()

    footnote_count = 0
    for chunk_idx, fn_list in (chunk_footnote_map or {}).items():
        if chunk_idx < len(chunk_objs):
            for fn in fn_list:
                db.add(DocumentFootnote(
                    document_id=document_id,
                    chunk_id=chunk_objs[chunk_idx].id,
                    footnote_number=str(fn.get("number", "")),
                    footnote_text=(fn.get("text") or "")[:2000],
                ))
                footnote_count += 1
    return footnote_count


async def _set_stage(document_id: int, stage: str, progress: int) -> None:
    await update_document_status(document_id, "processing", stage=stage, progress=progress)
    logger.info(
        "[document:%s] stage=%s progress=%s%%",
        document_id,
        stage,
        progress,
    )
    log_event(
        "document.processing", "stage_updated", "completed",
        document_id=document_id, stage=stage, progress_percent=progress,
    )


@log_async_call("document.processing")
async def process_document_direct(document_id: int, file_path: str, event: Dict[str, Any]) -> Dict[str, Any]:
    """Extract, embed, then atomically replace this document's indexed rows."""
    logger.info("[upload:%s] direct worker started", document_id)
    await _set_stage(document_id, "extracting text", 10)
    with step_timer(event, "extract text"):
        full_text, chunks = await asyncio.to_thread(DocumentProcessor.process_document, file_path)
    logger.info(
        "[document:%s] text extraction complete: characters=%s chunks=%s",
        document_id,
        len(full_text),
        len(chunks),
    )

    chunk_footnote_map = {}
    if file_path.lower().endswith(".docx"):
        await _set_stage(document_id, "extracting footnotes", 20)
        try:
            with step_timer(event, "extract footnotes (docx)"):
                footnotes = await asyncio.to_thread(
                    DocumentProcessor.extract_footnotes_from_docx, file_path
                )
                clean_text, chunks, chunk_footnote_map = await asyncio.to_thread(
                    DocumentProcessor.build_text_and_chunk_footnote_map, file_path, footnotes
                )
            if clean_text:
                full_text = clean_text
            logger.info(
                "[document:%s] footnote extraction complete: footnotes=%s chunks=%s",
                document_id,
                len(footnotes),
                len(chunks),
            )
        except Exception as exc:
            # Footnotes are optional in the existing pipeline.
            logger.warning("[upload:%s] footnote extraction skipped: %s", document_id, type(exc).__name__)

    await _set_stage(document_id, "embedding chunks", 40)
    with step_timer(event, "embed chunks"):
        embeddings = await embedding_service.aembed_texts(chunks, batch_size=settings.embed_batch_size)
    logger.info(
        "[document:%s] chunk embedding complete: vectors=%s",
        document_id,
        len(embeddings),
    )
    await _set_stage(document_id, "extracting person records", 65)
    with step_timer(event, "extract person records"):
        records = (await asyncio.to_thread(DocumentProcessor.extract_person_records, full_text))[:50]
    logger.info("[document:%s] person extraction complete: records=%s", document_id, len(records))
    raw_texts = [json.dumps(record) for record in records]
    await _set_stage(document_id, "embedding person records", 75)
    with step_timer(event, "embed ancestry records"):
        record_embeddings = await embedding_service.aembed_texts(
            raw_texts, batch_size=settings.embed_batch_size
        )
    logger.info(
        "[document:%s] ancestry embedding complete: vectors=%s",
        document_id,
        len(record_embeddings),
    )
    if len(records) != len(record_embeddings):
        raise ValueError("Embedding count did not match the number of person records")

    await _set_stage(document_id, "saving indexed data", 90)
    async with AsyncSessionLocal() as db:
        try:
            document = (
                await db.execute(
                    select(Document)
                    .where(Document.id == document_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if document is None:
                raise LookupError("Document no longer exists")
            await _remove_previous_results(db, document_id)
            with step_timer(event, "store chunks, footnotes, and ancestry"):
                footnote_count = await _store_chunks_and_footnotes(
                    db, document_id, chunks, embeddings, chunk_footnote_map
                )
                for record, raw, vector in zip(records, raw_texts, record_embeddings):
                    db.add(AncestryData(
                        document_id=document_id,
                        person_name=record.get("person_name"),
                        birth_date=record.get("birth_date"),
                        birth_location=record.get("birth_location"),
                        death_date=record.get("death_date"),
                        death_location=record.get("death_location"),
                        occupation=record.get("occupation"),
                        relation_type=record.get("relation_type"),
                        related_to=record.get("related_to"),
                        raw_text=raw,
                        embedding=vector,
                    ))
                metadata = dict(document.doc_metadata or {})
                metadata.update({
                    "status": "completed",
                    "processing_stage": "completed",
                    "processing_progress": 100,
                    "processing_method": "direct_pipeline",
                    "chunk_count": len(chunks),
                    "footnote_count": footnote_count,
                    "person_records": len(records),
                })
                metadata.pop("error_message", None)
                document.doc_metadata = metadata
                document.content = full_text[:1_000_000]
                await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info("[upload:%s] direct processing completed (%s chunks)", document_id, len(chunks))
    return {"chunks": len(chunks), "footnotes": footnote_count, "person_records": len(records)}


@log_async_call("document.processing")
async def process_document_agent(document_id: int, file_path: str, event: Dict[str, Any]) -> Dict[str, Any]:
    """Preserve optional agent processing; clear prior partial data before reruns."""
    async with AsyncSessionLocal() as db:
        try:
            document = (
                await db.execute(
                    select(Document)
                    .where(Document.id == document_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if document is None:
                raise LookupError("Document no longer exists")
            await _remove_previous_results(db, document_id)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    from agent_service import genealogy_agent

    await _set_stage(document_id, "agent processing", 25)
    with step_timer(event, "agent processing"):
        result = await genealogy_agent.process_document(file_path, document_id)
    if not result.get("success"):
        raise RuntimeError(result.get("error") or "Agent document processing failed")
    logger.info("[document:%s] agent processing returned successfully", document_id)

    async with AsyncSessionLocal() as db:
        try:
            document = (
                await db.execute(select(Document).where(Document.id == document_id))
            ).scalar_one_or_none()
            if document is None:
                raise LookupError("Document no longer exists")
            metadata = dict(document.doc_metadata or {})
            metadata.update({
                "status": "completed",
                "processing_stage": "completed",
                "processing_progress": 100,
                "processing_method": "agentic_ai",
                "agent_output": (result.get("agent_output") or "")[:2000],
                "processed_content_preview": (result.get("processed_content") or "")[:500],
            })
            metadata.pop("error_message", None)
            document.doc_metadata = metadata
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return {"chunks": 0, "footnotes": 0, "person_records": 0}


def safe_failure_message(exc: BaseException) -> str:
    """Map internal failures to a user-safe message without leaking internals."""
    if isinstance(exc, (ValueError, LookupError)):
        return "The document could not be processed. Check that it is a valid supported file."
    return SAFE_FAILURE_MESSAGE


async def mark_failed(document_id: int, exc: BaseException, job_id: Optional[int] = None) -> None:
    await update_document_status(
        document_id,
        "failed",
        stage="failed",
        error_message=safe_failure_message(exc),
        job_id=job_id,
    )


async def mark_queued_for_retry(document_id: int, job_id: Optional[int] = None) -> None:
    await update_document_status(
        document_id,
        "queued",
        stage="retry scheduled",
        progress=0,
        error_message="A temporary processing issue occurred. Another attempt is scheduled.",
        job_id=job_id,
    )


def is_transient_processing_error(exc: BaseException) -> bool:
    """Recognize common network/database transient failures and wrapped causes."""
    import httpx
    import requests
    from sqlalchemy.exc import OperationalError, InterfaceError

    visited = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(
            current,
            (
                httpx.TimeoutException,
                httpx.NetworkError,
                requests.Timeout,
                requests.ConnectionError,
                OperationalError,
                InterfaceError,
            ),
        ):
            return True
        name = type(current).__name__.lower()
        if any(token in name for token in ("timeout", "connectionerror", "serviceunavailable", "ratelimit")):
            return True
        message = str(current).lower()
        if any(token in message for token in (
            "timed out", "connection refused", "rate limit", "429", "500", "502", "503", "504", "server error"
        )):
            return True
        current = current.__cause__ or current.__context__
    return False
