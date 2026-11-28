"""Re-enqueue documents left queued by an API crash after the DB commit.

Run manually or from a scheduled operator job; Procrastinate's queueing lock
prevents duplicate waiting jobs for the same document.
"""

import asyncio
import logging
import os
import time

from sqlalchemy import select

from config import settings
from database import AsyncSessionLocal, Document, dispose_async_engines
from document_queue import app, defer_document

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


async def _stale_document_ids():
    cutoff = time.time() - max(1, settings.document_stale_queue_minutes) * 60
    async with AsyncSessionLocal() as db:
        candidates = (await db.execute(select(Document.id, Document.doc_metadata))).all()
        return [
            document_id
            for document_id, metadata in candidates
            if (metadata or {}).get("status") == "queued"
            and (metadata or {}).get("status_updated_at", 0) < cutoff
        ]


async def _requeue():
    try:
        document_ids = await _stale_document_ids()
        async with app.open_async():
            for document_id in document_ids:
                try:
                    job_id = await defer_document(document_id)
                    logger.info("Re-enqueued stale document_id=%s job_id=%s", document_id, job_id)
                except Exception as exc:
                    # Includes AlreadyEnqueued, meaning a waiting job already exists.
                    logger.info(
                        "Skipped stale document_id=%s (%s)", document_id, type(exc).__name__
                    )
    finally:
        await dispose_async_engines()


if __name__ == "__main__":
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_requeue())
