"""Entry point for the separate, conservatively sized upload worker."""

from config import settings
from document_queue import app


if __name__ == "__main__":
    app.run_worker(
        queues=["document-processing"],
        concurrency=max(1, settings.document_worker_concurrency),
        name="document-processing-worker",
    )
