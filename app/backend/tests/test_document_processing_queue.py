"""Focused queue/status/idempotency unit tests (no DB or model services)."""

import asyncio
from types import SimpleNamespace

import document_processing
import document_queue


class _FakeQuery:
    def __init__(self, row):
        self.row = row

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self.row

    def delete(self, **_kwargs):
        return None


class _FakeSession:
    def __init__(self, row):
        self.row = row
        self.commits = 0

    def query(self, _model):
        return _FakeQuery(self.row)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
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


def test_status_transitions_persist_without_exposing_document_text(monkeypatch):
    row = SimpleNamespace(doc_metadata={"original_filename": "archive.pdf"})
    session = _FakeSession(row)
    monkeypatch.setattr(document_processing, "SessionLocal", lambda: session)

    for status, stage, progress in (
        ("queued", "waiting for worker", 0),
        ("processing", "embedding chunks", 40),
        ("completed", "completed", 100),
    ):
        assert document_processing.update_document_status(
            7, status, stage=stage, progress=progress, job_id=99
        )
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


def test_retry_cleanup_removes_footnotes_before_chunks_and_ancestry():
    deleted = []

    class Query:
        def __init__(self, model):
            self.model = model

        def filter(self, *_args, **_kwargs):
            return self

        def delete(self, **_kwargs):
            deleted.append(self.model.__name__)

    class Session:
        def query(self, model):
            return Query(model)

    document_processing._remove_previous_results(Session(), 4)
    assert deleted == ["DocumentFootnote", "DocumentChunk", "AncestryData"]
