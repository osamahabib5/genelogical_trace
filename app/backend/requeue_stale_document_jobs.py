"""Re-enqueue documents left queued by an API crash after the DB commit.

Run manually or from a scheduled operator job; Procrastinate's queueing lock
prevents duplicate waiting jobs for the same document.
"""

import asyncio
import logging
import time

from database import Document, SessionLocal
from document_queue import app, defer_document
from config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def _stale_document_ids():
    cutoff = time.time() - max(1, settings.document_stale_queue_minutes) * 60
    db = SessionLocal()
    try:
        candidates = db.query(Document.id, Document.doc_metadata).all()
        return [
            document_id
            for document_id, metadata in candidates
            if (metadata or {}).get("status") == "queued"
            and (metadata or {}).get("status_updated_at", 0) < cutoff
        ]
    finally:
        db.close()


async def _requeue():
    async with app.open_async():
        for document_id in _stale_document_ids():
            try:
                job_id = await defer_document(document_id)
                logger.info("Re-enqueued stale document_id=%s job_id=%s", document_id, job_id)
            except Exception as exc:
                # Includes AlreadyEnqueued, which means the durable queue still
                # has a waiting job for this document.
                logger.info(
                    "Skipped stale document_id=%s (%s)", document_id, type(exc).__name__
                )


if __name__ == "__main__":
    asyncio.run(_requeue())
