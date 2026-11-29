"""Focused queue/status/idempotency unit tests (no DB or model services)."""

import asyncio
from types import SimpleNamespace

import document_processing
import document_queue


class _FakeSession:
    def __init__(self, row):
        self.row = row
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, _statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.row)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

def test_enqueue_uses_document_id_and_per_document_lock(monkeypatch):
    captured = {}

    class Deferrer:
        async def defer_async(self, **kwargs):
            captured["kwargs"] = kwargs
            return 321

    class Task:
        def configure(self, **kwargs):
            captured["configure"] = kwargs
            return Deferrer()

    monkeypatch.setattr(document_queue, "process_document_task", Task())
    result = asyncio.run(document_queue.defer_document(45))

    assert result == 321
    assert captured["kwargs"] == {"document_id": 45}
    assert captured["configure"]["lock"] == "document-processing:45"
    assert captured["configure"]["queueing_lock"] == "document-processing:45"


def test_worker_claim_marks_processing_before_reading_upload(monkeypatch):
    row = SimpleNamespace(
        file_name="stored.pdf",
        doc_metadata={"status": "queued", "processing_progress": 0},
    )
    session = _FakeSession(row)
    monkeypatch.setattr(document_queue, "AsyncSessionLocal", lambda: session)

    path, status = asyncio.run(
        document_queue._claim_document_for_processing(45, 321)
    )

    assert path.endswith("stored.pdf")
    assert status == "processing"
    assert row.doc_metadata["status"] == "processing"
    assert row.doc_metadata["job_id"] == 321
    assert session.commits == 1


def test_worker_claim_skips_document_owned_by_another_job(monkeypatch):
    row = SimpleNamespace(
        file_name="stored.pdf",
        doc_metadata={"status": "processing", "job_id": 321},
    )
    session = _FakeSession(row)
    monkeypatch.setattr(document_queue, "AsyncSessionLocal", lambda: session)

    _path, status = asyncio.run(
        document_queue._claim_document_for_processing(45, 654)
    )

    assert status == "already_processing"
    assert row.doc_metadata["job_id"] == 321
    assert session.commits == 0


def test_status_transitions_persist_without_exposing_document_text(monkeypatch):
    row = SimpleNamespace(doc_metadata={"original_filename": "archive.pdf"})
    session = _FakeSession(row)
    monkeypatch.setattr(document_processing, "AsyncSessionLocal", lambda: session)

    for status, stage, progress in (
        ("queued", "waiting for worker", 0),
        ("processing", "embedding chunks", 40),
        ("completed", "completed", 100),
    ):
        assert asyncio.run(document_processing.update_document_status(
            7, status, stage=stage, progress=progress, job_id=99
        ))
        assert row.doc_metadata["status"] == status
        assert row.doc_metadata["processing_stage"] == stage
        assert row.doc_metadata["processing_progress"] == progress
        assert row.doc_metadata["job_id"] == 99
    assert "content" not in row.doc_metadata
    assert session.commits == 3


def test_transient_failures_retry_but_invalid_documents_do_not():
    assert document_processing.is_transient_processing_error(TimeoutError("timed out"))
    assert document_processing.is_transient_processing_error(ConnectionError("connection refused"))
    assert not document_processing.is_transient_processing_error(ValueError("bad file format"))


def test_retry_decision_is_bounded():
    retry_context = SimpleNamespace(
        task=SimpleNamespace(retry_strategy=SimpleNamespace(get_retry_decision=lambda **_kw: object())),
        job=SimpleNamespace(id=12),
    )
    final_context = SimpleNamespace(
        task=SimpleNamespace(retry_strategy=SimpleNamespace(get_retry_decision=lambda **_kw: None)),
        job=SimpleNamespace(id=12),
    )
    error = document_queue.TransientDocumentProcessingError("timeout")
    assert not document_queue._is_last_attempt(retry_context, error)
    assert document_queue._is_last_attempt(final_context, error)


def test_retry_cleanup_uses_async_delete_statements():
    class Session:
        def __init__(self):
            self.statements = []

        async def execute(self, statement):
            self.statements.append(statement)

    session = Session()
    asyncio.run(document_processing._remove_previous_results(session, 4))
    assert len(session.statements) == 3
