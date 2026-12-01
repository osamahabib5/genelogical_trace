"""Reconcile interrupted document jobs and dispatch pending outbox records."""

import asyncio
import logging
import os

from database import dispose_async_engines
from document_queue import (
    app,
    dispatch_pending_document_jobs,
    reconcile_stale_document_jobs,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


async def _requeue() -> None:
    try:
        async with app.open_async():
            recovered = await reconcile_stale_document_jobs()
            dispatched = await dispatch_pending_document_jobs()
            logger.info(
                "Stale recovery complete: recovered=%s pending_dispatched=%s",
                recovered,
                dispatched,
            )
    finally:
        await dispose_async_engines()


if __name__ == "__main__":
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_requeue())
