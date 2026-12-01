"""Procrastinate app and durable document-processing task.

Run schema setup and workers from ``app/backend``; see the README.
"""

import asyncio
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
    SAFE_FAILURE_MESSAGE,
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


def _metadata_int(metadata: dict, key: str) -> int:
    try:
        return max(0, int(metadata.get(key, 0)))
    except (TypeError, ValueError):
        return 0


def _metadata_is_stale(metadata: dict, cutoff: float) -> bool:
    try:
        return float(metadata.get("status_updated_at", 0)) < cutoff
    except (TypeError, ValueError):
        return True


def _processing_attempts_used(metadata: dict, job) -> int:
    attempts = _metadata_int(metadata, "processing_attempts")
    if job is None:
        return attempts
    job_attempts = max(0, int(job.attempts))
    job_runs = job_attempts + (0 if job.status == "todo" else 1)
    return max(attempts, job_runs)


def _stale_job_recovery_action(
    metadata: dict,
    job,
    *,
    outbox_state: Optional[str],
    stalled_job_ids: set[int],
    max_attempts: int,
) -> str:
    if metadata.get("status") not in {"queued", "processing"}:
        return "skip"
    if outbox_state == "pending" and (
        job is None or job.status in {"aborted", "cancelled", "succeeded"}
    ):
        return "queue" if metadata.get("status") == "processing" else "skip"

    attempts_used = _processing_attempts_used(metadata, job)
    if job is None:
        return "replace" if attempts_used < max_attempts else "fail"
    if job.status == "todo":
        return "queue"
    if job.status == "doing":
        if job.id not in stalled_job_ids:
            return "skip"
        return "retry" if attempts_used < max_attempts else "fail"
    if job.status == "failed":
        return "retry" if attempts_used < max_attempts else "fail"
    if job.status in {"aborted", "cancelled", "succeeded"}:
        return "replace" if attempts_used < max_attempts else "fail"
    return "skip"


async def _get_job(job_id: Optional[int]):
    if job_id is None:
        return None
    jobs = list(await app.job_manager.list_jobs_async(id=job_id))
    return jobs[0] if jobs else None


async def _retry_stale_job(job, *, retry_at: datetime):
    await app.job_manager.retry_job_by_id_async(job.id, retry_at=retry_at)
    refreshed = await _get_job(job.id)
    if (
        refreshed is not None
        and refreshed.status == "failed"
        and job.status == "doing"
        and job.abort_requested
    ):
        await app.job_manager.retry_job_by_id_async(job.id, retry_at=retry_at)
        refreshed = await _get_job(job.id)
    if refreshed is not None and refreshed.status == "failed" and job.queueing_lock:
        waiting_jobs = list(await app.job_manager.list_jobs_async(
            queue="document-processing",
            status="todo",
            queueing_lock=job.queueing_lock,
        ))
        if waiting_jobs:
            return waiting_jobs[0]
    return refreshed


def _persist_recovery_state(
    db,
    document: Document,
    outbox: Optional[DocumentProcessingOutbox],
    *,
    action: str,
    job_id: Optional[int],
    attempts_used: Optional[int] = None,
) -> None:
    metadata = dict(document.doc_metadata or {})
    now = time.time()
    if attempts_used is not None:
        metadata["processing_attempts"] = max(
            _metadata_int(metadata, "processing_attempts"),
            attempts_used,
        )
    if action == "fail":
        metadata.update({
            "status": "failed",
            "processing_stage": "failed",
            "status_updated_at": now,
            "error_message": SAFE_FAILURE_MESSAGE,
        })
        if outbox is not None:
            outbox.last_error = "Document processing attempts exhausted"
    elif action == "processing":
        metadata.update({
            "status": "processing",
            "processing_stage": "starting",
            "status_updated_at": now,
        })
        metadata.pop("error_message", None)
        if job_id is not None:
            metadata["job_id"] = job_id
        if outbox is not None and job_id is not None:
            outbox.state = "dispatched"
            outbox.job_id = job_id
            outbox.dispatched_at = datetime.now(timezone.utc)
            outbox.last_error = None
    else:
        metadata.update({
            "status": "queued",
            "processing_stage": "retry scheduled",
            "processing_progress": 0,
            "status_updated_at": now,
            "error_message": "Processing was interrupted; another attempt is scheduled.",
        })
        if action in {"pending", "replace"}:
            metadata.pop("job_id", None)
        elif job_id is not None:
            metadata["job_id"] = job_id
        if action == "replace":
            if outbox is None:
                outbox = DocumentProcessingOutbox(
                    document_id=document.id,
                    state="pending",
                    last_error="Replacing a terminal interrupted job",
                )
                db.add(outbox)
            else:
                outbox.state = "pending"
                outbox.job_id = None
                outbox.dispatched_at = None
                outbox.last_error = "Replacing a terminal interrupted job"
        elif action != "pending" and outbox is not None and job_id is not None:
            outbox.state = "dispatched"
            outbox.job_id = job_id
            outbox.dispatched_at = datetime.now(timezone.utc)
            outbox.last_error = None
    document.doc_metadata = metadata


async def _reconcile_stale_document(
    document_id: int,
    *,
    cutoff: float,
    stalled_job_ids: set[int],
) -> bool:
    replacement_needed = False
    async with AsyncSessionLocal() as db:
        document = (
            await db.execute(
                select(Document)
                .where(Document.id == document_id)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if document is None:
            return False

        metadata = dict(document.doc_metadata or {})
        if metadata.get("status") not in {"queued", "processing"}:
            return False
        if not _metadata_is_stale(metadata, cutoff):
            return False

        outbox = (
            await db.execute(
                select(DocumentProcessingOutbox)
                .where(DocumentProcessingOutbox.document_id == document_id)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if outbox is None:
            locked_outbox_id = (
                await db.execute(
                    select(DocumentProcessingOutbox.id).where(
                        DocumentProcessingOutbox.document_id == document_id
                    )
                )
            ).scalar_one_or_none()
            if locked_outbox_id is not None:
                return False
        metadata_job_id = metadata.get("job_id")
        outbox_job_id = outbox.job_id if outbox is not None else None
        raw_job_id = metadata_job_id if metadata_job_id is not None else outbox_job_id
        try:
            job_id = int(raw_job_id) if raw_job_id is not None else None
        except (TypeError, ValueError):
            logger.warning("[document:%s] stale recovery skipped: invalid job_id", document_id)
            return False
        if (
            metadata_job_id is not None
            and outbox_job_id is not None
            and job_id != outbox_job_id
        ):
            logger.warning(
                "[document:%s] stale recovery skipped: metadata job_id does not match outbox",
                document_id,
            )
            return False

        job = await _get_job(job_id)
        if job is not None and job.status == "doing":
            fresh_stalled_jobs = await app.job_manager.get_stalled_jobs(
                queue="document-processing",
                seconds_since_heartbeat=max(1, settings.document_stale_queue_minutes) * 60,
            )
            fresh_stalled_ids = {
                stalled.id for stalled in fresh_stalled_jobs if stalled.id is not None
            }
            if job.id not in fresh_stalled_ids:
                if (
                    job.worker_id is not None
                    and metadata.get("status") == "queued"
                ):
                    _persist_recovery_state(
                        db,
                        document,
                        outbox,
                        action="processing",
                        job_id=job.id,
                    )
                    await db.commit()
                    logger.info(
                        "[document:%s] synchronized status with live worker job %s",
                        document_id,
                        job.id,
                    )
                    return True
                logger.info(
                    "[document:%s] stale recovery skipped: job %s still has a live worker",
                    document_id,
                    job.id,
                )
                return False
            stalled_job_ids = fresh_stalled_ids
        action = _stale_job_recovery_action(
            metadata,
            job,
            outbox_state=outbox.state if outbox is not None else None,
            stalled_job_ids=stalled_job_ids,
            max_attempts=max(1, settings.document_job_max_attempts),
        )
        if action == "skip":
            return False
        if action == "queue":
            if (
                metadata.get("status") != "processing"
                and (outbox is None or outbox.state != "pending")
            ):
                return False
            pending_terminal_job = (
                outbox is not None
                and outbox.state == "pending"
                and (job is None or job.status in {"aborted", "cancelled", "succeeded"})
            )
            status_action = "pending" if pending_terminal_job else "retry"
            scheduled_job_id = None if pending_terminal_job else (
                job.id if job is not None else job_id
            )
            _persist_recovery_state(
                db,
                document,
                outbox,
                action=status_action,
                job_id=scheduled_job_id,
            )
            await db.commit()
            logger.info(
                "[document:%s] stale status synchronized; action=%s job_id=%s",
                document_id,
                status_action,
                scheduled_job_id,
            )
            return True
        if action == "retry":
            retried_job = await _retry_stale_job(
                job, retry_at=datetime.now(timezone.utc)
            )
            if retried_job is not None and retried_job.status in {"todo", "doing"}:
                status_action = "retry"
                if retried_job.status == "doing" and retried_job.worker_id is not None:
                    fresh_stalled_jobs = await app.job_manager.get_stalled_jobs(
                        queue="document-processing",
                        seconds_since_heartbeat=(
                            max(1, settings.document_stale_queue_minutes) * 60
                        ),
                    )
                    fresh_stalled_ids = {
                        stalled.id
                        for stalled in fresh_stalled_jobs
                        if stalled.id is not None
                    }
                    if retried_job.id not in fresh_stalled_ids:
                        status_action = "processing"
                _persist_recovery_state(
                    db,
                    document,
                    outbox,
                    action=status_action,
                    job_id=retried_job.id,
                )
                await db.commit()
                logger.warning(
                    "[document:%s] recovered stale job %s; status=%s",
                    document_id,
                    retried_job.id,
                    retried_job.status,
                )
                return True
            job = retried_job
            action = (
                "replace"
                if _processing_attempts_used(metadata, job)
                < max(1, settings.document_job_max_attempts)
                else "fail"
            )
        if action == "fail" and job is not None and job.status == "doing":
            await app.job_manager.cancel_job_by_id_async(job.id, abort=True)
            await app.job_manager.retry_job_by_id_async(
                job.id, retry_at=datetime.now(timezone.utc)
            )

        _persist_recovery_state(
            db,
            document,
            outbox,
            action=action,
            job_id=job_id,
            attempts_used=_processing_attempts_used(metadata, job),
        )
        await db.commit()
        replacement_needed = action == "replace"
        logger.warning(
            "[document:%s] stale processing recovery action=%s job_id=%s",
            document_id,
            action,
            job_id,
        )

    if replacement_needed:
        await dispatch_pending_document_jobs(document_id=document_id, limit=1)
    return True


async def reconcile_stale_document_jobs(document_id: Optional[int] = None) -> int:
    """Recover stale document states only when Procrastinate has no live owner."""
    stale_after_seconds = max(1, settings.document_stale_queue_minutes) * 60
    cutoff = time.time() - stale_after_seconds
    stalled_jobs = await app.job_manager.get_stalled_jobs(
        queue="document-processing",
        seconds_since_heartbeat=stale_after_seconds,
    )
    stalled_job_ids = {job.id for job in stalled_jobs if job.id is not None}
    statement = select(Document.id, Document.doc_metadata)
    if document_id is not None:
        statement = statement.where(Document.id == document_id)
    async with AsyncSessionLocal() as db:
        candidates = (await db.execute(statement)).all()

    recovered = 0
    for document_id, metadata in candidates:
        metadata = metadata or {}
        if metadata.get("status") not in {"queued", "processing"}:
            continue
        if not _metadata_is_stale(metadata, cutoff):
            continue
        try:
            if await _reconcile_stale_document(
                document_id,
                cutoff=cutoff,
                stalled_job_ids=stalled_job_ids,
            ):
                recovered += 1
        except Exception:
            logger.exception("[document:%s] stale recovery failed", document_id)
    return recovered


async def _claim_document_for_processing(
    document_id: int,
    job_id: int,
) -> Optional[tuple[str, str, int]]:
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
            return path, status, _metadata_int(metadata, "processing_attempts")
        if status == "processing" and metadata.get("job_id") != job_id:
            return path, "already_processing", _metadata_int(metadata, "processing_attempts")
        processing_attempts = _metadata_int(metadata, "processing_attempts") + 1
        metadata.update({
            "status": "processing",
            "processing_stage": "starting",
            "processing_progress": 1,
            "status_updated_at": time.time(),
            "job_id": job_id,
            "processing_attempts": processing_attempts,
            "last_claimed_job_id": job_id,
        })
        metadata.pop("error_message", None)
        document.doc_metadata = metadata
        await db.commit()
        return path, "processing", processing_attempts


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
    processing_attempts = 0
    event = {"steps_taken": []}
    try:
        logger.info("[job:%s document:%s] looking up stored document", job_id, document_id)
        document_info = await _claim_document_for_processing(document_id, job_id)
        if document_info is None:
            logger.warning("[job:%s document:%s] missing document row; acknowledging stale job", job_id, document_id)
            return
        path, current_status, processing_attempts = document_info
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
    except asyncio.CancelledError:
        _log_timed_steps(document_id, event)
        await _best_effort_agent_cleanup(document_id)
        await _best_effort_status_update(
            document_id, mark_queued_for_retry, job_id
        )
        logger.warning(
            "[job:%s document:%s] worker task cancelled; recovery will reconcile the queue job",
            job_id,
            document_id,
            exc_info=True,
        )
        raise
    except Exception as exc:
        _log_timed_steps(document_id, event)
        if is_transient_processing_error(exc):
            retry_error = TransientDocumentProcessingError(type(exc).__name__)
            final_procrastinate_attempt = _is_last_attempt(context, retry_error)
            configured_attempts_exhausted = (
                processing_attempts >= max(1, settings.document_job_max_attempts)
            )
            if final_procrastinate_attempt or configured_attempts_exhausted:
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
                if configured_attempts_exhausted and not final_procrastinate_attempt:
                    raise RuntimeError(
                        "Document processing attempts exhausted"
                    ) from exc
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
