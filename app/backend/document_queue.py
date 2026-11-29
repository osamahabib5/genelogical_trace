"""Procrastinate app and durable document-processing task.

Run schema setup and workers from ``app/backend``; see the README.
"""

import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import procrastinate
from sqlalchemy.engine import make_url
from sqlalchemy import select

from config import settings
from async_operations_logging import async_operation, bind_log_context, reset_log_context
from document_processing import (
    is_transient_processing_error,
    cleanup_partial_results,
    mark_failed,
    mark_queued_for_retry,
    process_document_agent,
    process_document_direct,
    update_document_status,
)
from database import Document, DocumentProcessingOutbox, AsyncSessionLocal
from rag_logging import rag_event_context

logger = logging.getLogger(__name__)


def _log_timed_steps(document_id: int, event: dict) -> None:
    for step in event.get("steps_taken", []):
        logger.info(
            "[document:%s] step complete: %s elapsed=%ss",
            document_id,
            step.get("step", "unknown"),
            step.get("seconds"),
        )


def _procrastinate_conninfo(database_url: str) -> str:
    """Convert SQLAlchemy URLs to a libpq DSN without logging credentials."""
    url = make_url(database_url)
    if url.drivername.startswith("postgresql+"):
        url = url.set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


class TransientDocumentProcessingError(RuntimeError):
    """Marks a processing error as eligible for Procrastinate retries."""


app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(
        conninfo=_procrastinate_conninfo(settings.database_url),
        min_size=settings.document_queue_pool_min_size,
        max_size=settings.document_queue_pool_max_size,
    )
)

_configured_total_attempts = max(1, settings.document_job_max_attempts)
_retry_strategy = (
    procrastinate.RetryStrategy(
        # Procrastinate's max_attempts is the retry count; this setting is
        # expressed as total runs, including the first attempt.
        max_attempts=_configured_total_attempts - 1,
        exponential_wait=max(1, settings.document_job_retry_wait_seconds),
        retry_exceptions={TransientDocumentProcessingError},
    )
    if _configured_total_attempts > 1
    else None
)


async def _claim_document_for_processing(
    document_id: int,
    job_id: int,
) -> Optional[tuple[str, str]]:
    """Atomically claim a document so deletion cannot race active processing."""
    async with AsyncSessionLocal() as db:
        document = (
            await db.execute(
                select(Document)
                .where(Document.id == document_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if document is None:
            return None
        metadata = dict(document.doc_metadata or {})
        status = metadata.get("status", "queued")
        path = str(Path(settings.upload_directory) / document.file_name)
        if status == "completed":
            return path, status
        if status == "processing" and metadata.get("job_id") != job_id:
            return path, "already_processing"
        metadata.update({
            "status": "processing",
            "processing_stage": "starting",
            "processing_progress": 1,
            "status_updated_at": time.time(),
            "job_id": job_id,
        })
        metadata.pop("error_message", None)
        document.doc_metadata = metadata
        await db.commit()
        return path, "processing"


def _is_last_attempt(context, exc: BaseException) -> bool:
    try:
        if context.task.retry_strategy is None:
            return True
        return context.task.retry_strategy.get_retry_decision(
            exception=exc, job=context.job
        ) is None
    except Exception:
        # Conservative: if retry state cannot be inspected, do not leave the
        # document marked as queued forever.
        return True


async def _best_effort_status_update(document_id: int, callback, *args, **kwargs) -> None:
    try:
        await callback(document_id, *args, **kwargs)
    except Exception as status_exc:
        # A status-write failure must not mask the original processing error
        # or disable Procrastinate's retry decision.
        logger.error(
            "[document:%s] status update failed (%s)",
            document_id,
            type(status_exc).__name__,
        )


async def _best_effort_agent_cleanup(document_id: int) -> None:
    if not settings.use_agent_processing:
        return
    try:
        await cleanup_partial_results(document_id)
    except Exception as cleanup_exc:
        logger.error(
            "[document:%s] partial agent output cleanup failed (%s)",
            document_id,
            type(cleanup_exc).__name__,
        )


async def _process_document_task(context: procrastinate.JobContext, document_id: int) -> None:
    """Process one stored upload. The only queued payload is its database ID."""
    job_id = context.job.id
    started = time.monotonic()
    event = {"steps_taken": []}
    try:
        logger.info("[job:%s document:%s] looking up stored document", job_id, document_id)
        document_info = await _claim_document_for_processing(document_id, job_id)
        if document_info is None:
            logger.warning("[job:%s document:%s] missing document row; acknowledging stale job", job_id, document_id)
            return
        path, current_status = document_info
        if current_status == "completed":
            logger.info(
                "[job:%s document:%s] already completed; acknowledging duplicate delivery",
                job_id,
                document_id,
            )
            return
        if current_status == "already_processing":
            logger.info(
                "[job:%s document:%s] another job already owns processing; acknowledging duplicate delivery",
                job_id,
                document_id,
            )
            return
        if not os.path.isfile(path):
            exc = FileNotFoundError("Stored upload is unavailable to the worker")
            await _best_effort_agent_cleanup(document_id)
            await _best_effort_status_update(document_id, mark_failed, exc, job_id)
            logger.error("[job:%s document:%s] stored file unavailable", job_id, document_id)
            return
        logger.info("[job:%s document:%s] stored file found", job_id, document_id)
        logger.info("[job:%s document:%s] status claimed for processing", job_id, document_id)
        logger.info(
            "[job:%s document:%s] job claimed; attempt=%s worker_id=%s file_size_bytes=%s",
            job_id,
            document_id,
            context.job.attempts + 1,
            context.job.worker_id,
            os.path.getsize(path),
        )
        logger.info(
            "[job:%s document:%s] selected processing method=%s",
            job_id,
            document_id,
            "agentic_ai" if settings.use_agent_processing else "direct_pipeline",
        )
        with rag_event_context("file_upload", file_name=f"document_id:{document_id}") as event:
            if settings.use_agent_processing:
                logger.info("[job:%s document:%s] dispatching agentic document processing", job_id, document_id)
                await process_document_agent(document_id, path, event)
                event["tools_called"].append("GenealogyAgent.process_document")
                method = "agentic_ai"
            else:
                logger.info("[job:%s document:%s] dispatching direct document pipeline", job_id, document_id)
                await process_document_direct(document_id, path, event)
                event["tools_called"].extend([
                    "DocumentProcessor.process_document",
                    "embedding_service.embed_texts",
                    "DocumentProcessor.extract_person_records",
                ])
                event["api_calls_made"].append(f"embedding ({settings.embedding_provider})")
                method = "direct_pipeline"
            event["final_response"] = f"Document {document_id} processing completed ({method})"
        _log_timed_steps(document_id, event)
        logger.info("[job:%s document:%s] persisting completed status", job_id, document_id)
        await update_document_status(document_id, "completed", stage="completed", progress=100, job_id=job_id)
        logger.info(
            "[job:%s document:%s] processing completed in %.2fs",
            job_id, document_id, time.monotonic() - started,
        )
    except Exception as exc:
        _log_timed_steps(document_id, event)
        if is_transient_processing_error(exc):
            retry_error = TransientDocumentProcessingError(type(exc).__name__)
            if _is_last_attempt(context, retry_error):
                await _best_effort_agent_cleanup(document_id)
                await _best_effort_status_update(document_id, mark_failed, exc, job_id)
                logger.error(
                    "[job:%s document:%s] transient failure; retries exhausted (%s): %s",
                    job_id,
                    document_id,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
            else:
                await _best_effort_status_update(document_id, mark_queued_for_retry, job_id)
                logger.warning(
                    "[job:%s document:%s] transient failure; retry scheduled (%s): %s",
                    job_id,
                    document_id,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
            raise retry_error from exc
        await _best_effort_status_update(document_id, mark_failed, exc, job_id)
        await _best_effort_agent_cleanup(document_id)
        logger.error(
            "[job:%s document:%s] permanent processing failure (%s): %s",
            job_id,
            document_id,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        raise


@app.task(
    queue="document-processing",
    retry=_retry_strategy,
    pass_context=True,
)
async def process_document_task(context: procrastinate.JobContext, document_id: int) -> None:
    job_id = context.job.id
    attempt = context.job.attempts + 1
    token = bind_log_context(
        job_id=job_id,
        document_id=document_id,
        attempt=attempt,
        queue="document-processing",
        worker_id=context.job.worker_id,
    )
    try:
        async with async_operation(
            "document_worker.job",
            "process_document",
            job_id=job_id,
            document_id=document_id,
            attempt=attempt,
            queue="document-processing",
            worker_id=context.job.worker_id,
        ):
            await _process_document_task(context, document_id)
    finally:
        reset_log_context(token)


async def defer_document(document_id: int) -> int:
    """Queue a document with deduplication and per-document serialization."""
    lock_key = f"document-processing:{document_id}"
    return await process_document_task.configure(
        queue="document-processing",
        lock=lock_key,
        queueing_lock=lock_key,
    ).defer_async(document_id=document_id)


async def dispatch_pending_document_jobs(
    *,
    document_id: Optional[int] = None,
    limit: int = 20,
) -> int:
    """Dispatch durable outbox records; repeated dispatch is safe per document."""
    dispatched = 0
    for _ in range(max(1, limit)):
        async with AsyncSessionLocal() as db:
            statement = (
                select(DocumentProcessingOutbox)
                .where(DocumentProcessingOutbox.state == "pending")
                .order_by(DocumentProcessingOutbox.id.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if document_id is not None:
                statement = statement.where(
                    DocumentProcessingOutbox.document_id == document_id
                )
            outbox = (await db.execute(statement)).scalar_one_or_none()
            if outbox is None:
                break

            outbox.attempts += 1
            document = (
                await db.execute(
                    select(Document)
                    .where(Document.id == outbox.document_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if document is None:
                await db.delete(outbox)
                await db.commit()
                continue

            metadata = dict(document.doc_metadata or {})
            if metadata.get("status") == "completed":
                outbox.state = "dispatched"
                outbox.dispatched_at = datetime.now(timezone.utc)
                await db.commit()
                continue

            try:
                job_id = await defer_document(document.id)
            except Exception as exc:
                outbox.last_error = type(exc).__name__[:300]
                await db.commit()
                logger.warning(
                    "[document:%s] outbox dispatch attempt %s failed (%s)",
                    document.id,
                    outbox.attempts,
                    type(exc).__name__,
                )
                break

            outbox.state = "dispatched"
            outbox.job_id = job_id
            outbox.last_error = None
            outbox.dispatched_at = datetime.now(timezone.utc)
            metadata["job_id"] = job_id
            document.doc_metadata = metadata
            await db.commit()
            dispatched += 1
    return dispatched
