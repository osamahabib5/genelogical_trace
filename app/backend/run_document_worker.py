"""Entry point for the separate, conservatively sized upload worker."""

import asyncio
import logging
import os
import time
from pathlib import Path

from worker_json_logging import JsonArrayLogHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("document_worker")
root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
worker_log_path = Path(__file__).resolve().parents[2] / "run_worker_log.json"
json_log_handler = JsonArrayLogHandler(worker_log_path)
root_logger.addHandler(json_log_handler)

from config import settings
from document_queue import (
    app,
    dispatch_pending_document_jobs,
    reconcile_stale_document_jobs,
)
from database import dispose_async_engines
from embedding_service import embedding_service


async def _run_worker() -> None:
    await embedding_service.start()
    try:
        async with app.open_async():
            async def dispatch_outbox() -> None:
                last_reconciliation = 0.0
                while True:
                    try:
                        if time.monotonic() - last_reconciliation >= 60:
                            last_reconciliation = time.monotonic()
                            recovered = await reconcile_stale_document_jobs()
                            if recovered:
                                logger.warning(
                                    "Reconciled %s stale document job(s)", recovered
                                )
                        await dispatch_pending_document_jobs()
                    except Exception:
                        logger.exception("Document recovery/outbox poll failed")
                    await asyncio.sleep(5)

            dispatcher = asyncio.create_task(
                dispatch_outbox(), name="document-outbox-dispatcher"
            )
            try:
                await app.run_worker_async(
                    queues=["document-processing"],
                    concurrency=max(1, settings.document_worker_concurrency),
                    name="document-processing-worker",
                )
            finally:
                dispatcher.cancel()
                await asyncio.gather(dispatcher, return_exceptions=True)
    finally:
        await embedding_service.close()
        await dispose_async_engines()


if __name__ == "__main__":
    # Psycopg's async pool is not compatible with Windows' default
    # ProactorEventLoop. Use the selector loop for this worker process.
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    logger.info(
        "Starting document worker: queue=document-processing concurrency=%s "
        "embedding_provider=%s embed_model=%s batch_size=%s max_attempts=%s json_log=%s",
        max(1, settings.document_worker_concurrency),
        settings.embedding_provider,
        settings.ollama_embed_model if settings.embedding_provider == "ollama" else settings.embedding_provider,
        settings.embed_batch_size,
        max(1, settings.document_job_max_attempts),
        worker_log_path,
    )
    try:
        asyncio.run(_run_worker())
    except Exception:
        logger.exception("Document worker process crashed")
        raise
    finally:
        logger.info("Document worker process stopped")
        root_logger.removeHandler(json_log_handler)
        json_log_handler.close()
