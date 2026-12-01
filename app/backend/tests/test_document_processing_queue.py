"""Focused queue/status/idempotency unit tests (no DB or model services)."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi import HTTPException

import document_processing
import document_queue
import routes.documents as document_routes
import pytest


class _FakeSession:
    def __init__(self, row):
        self.row = row
        self.commits = 0
        self.deleted = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, _statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.row)

    async def commit(self):
        self.commits += 1

    async def delete(self, row):
        self.deleted.append(row)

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

    path, status, attempts = asyncio.run(
        document_queue._claim_document_for_processing(45, 321)
    )

    assert path.endswith("stored.pdf")
    assert status == "processing"
    assert row.doc_metadata["status"] == "processing"
    assert row.doc_metadata["job_id"] == 321
    assert row.doc_metadata["processing_attempts"] == 1
    assert row.doc_metadata["last_claimed_job_id"] == 321
    assert attempts == 1
    assert session.commits == 1


def test_worker_claim_skips_document_owned_by_another_job(monkeypatch):
    row = SimpleNamespace(
        file_name="stored.pdf",
        doc_metadata={"status": "processing", "job_id": 321},
    )
    session = _FakeSession(row)
    monkeypatch.setattr(document_queue, "AsyncSessionLocal", lambda: session)

    _path, status, _attempts = asyncio.run(
        document_queue._claim_document_for_processing(45, 654)
    )

    assert status == "already_processing"
    assert row.doc_metadata["job_id"] == 321
    assert session.commits == 0


def test_worker_claim_counts_each_attempt_of_the_same_job(monkeypatch):
    row = SimpleNamespace(
        file_name="stored.pdf",
        doc_metadata={
            "status": "processing",
            "job_id": 321,
            "processing_attempts": 1,
            "last_claimed_job_id": 321,
        },
    )
    session = _FakeSession(row)
    monkeypatch.setattr(document_queue, "AsyncSessionLocal", lambda: session)

    _path, status, attempts = asyncio.run(
        document_queue._claim_document_for_processing(45, 321)
    )

    assert status == "processing"
    assert attempts == 2
    assert row.doc_metadata["processing_attempts"] == 2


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


def test_retry_status_resets_progress(monkeypatch):
    row = SimpleNamespace(
        doc_metadata={"processing_progress": 40, "processing_stage": "embedding chunks"}
    )
    session = _FakeSession(row)
    monkeypatch.setattr(document_processing, "AsyncSessionLocal", lambda: session)

    asyncio.run(document_processing.mark_queued_for_retry(7, 99))

    assert row.doc_metadata["status"] == "queued"
    assert row.doc_metadata["processing_stage"] == "retry scheduled"
    assert row.doc_metadata["processing_progress"] == 0
    assert row.doc_metadata["job_id"] == 99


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


def test_cancelled_document_task_persists_retry_state_and_reraises(monkeypatch):
    status_updates = []

    async def claim(_document_id, _job_id):
        return "stored.pdf", "processing", 1

    async def cancelled_processing(*_args):
        raise asyncio.CancelledError

    async def status_update(document_id, callback, *args):
        status_updates.append((document_id, callback, args))

    @contextmanager
    def fake_rag_context(*_args, **_kwargs):
        yield {"steps_taken": []}

    monkeypatch.setattr(document_queue, "_claim_document_for_processing", claim)
    monkeypatch.setattr(document_queue, "process_document_direct", cancelled_processing)
    monkeypatch.setattr(document_queue, "_best_effort_status_update", status_update)
    monkeypatch.setattr(document_queue, "rag_event_context", fake_rag_context)
    monkeypatch.setattr(document_queue.os.path, "isfile", lambda _path: True)
    monkeypatch.setattr(document_queue.os.path, "getsize", lambda _path: 10)
    monkeypatch.setattr(document_queue.settings, "use_agent_processing", False)

    context = SimpleNamespace(
        job=SimpleNamespace(id=321, attempts=0, worker_id=None),
        task=SimpleNamespace(retry_strategy=None),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(document_queue._process_document_task(context, 45))

    assert status_updates == [(45, document_queue.mark_queued_for_retry, (321,))]


def test_global_attempt_limit_stops_retries_across_replacement_jobs(monkeypatch):
    status_updates = []

    async def claim(_document_id, _job_id):
        return "stored.pdf", "processing", 3

    async def transient_processing(*_args):
        raise TimeoutError("embedding request timed out")

    async def status_update(document_id, callback, *args):
        status_updates.append((document_id, callback, args))

    @contextmanager
    def fake_rag_context(*_args, **_kwargs):
        yield {"steps_taken": []}

    monkeypatch.setattr(document_queue, "_claim_document_for_processing", claim)
    monkeypatch.setattr(document_queue, "process_document_direct", transient_processing)
    monkeypatch.setattr(document_queue, "_best_effort_status_update", status_update)
    monkeypatch.setattr(document_queue, "rag_event_context", fake_rag_context)
    monkeypatch.setattr(document_queue.os.path, "isfile", lambda _path: True)
    monkeypatch.setattr(document_queue.os.path, "getsize", lambda _path: 10)
    monkeypatch.setattr(document_queue.settings, "use_agent_processing", False)

    context = SimpleNamespace(
        job=SimpleNamespace(id=321, attempts=0, worker_id=None),
        task=SimpleNamespace(
            retry_strategy=SimpleNamespace(
                get_retry_decision=lambda **_kwargs: object()
            )
        ),
    )
    with pytest.raises(RuntimeError, match="attempts exhausted"):
        asyncio.run(document_queue._process_document_task(context, 45))

    assert len(status_updates) == 1
    assert status_updates[0][0:2] == (45, document_queue.mark_failed)
    assert isinstance(status_updates[0][2][0], TimeoutError)
    assert status_updates[0][2][1] == 321


def _job(status, *, attempts=0, worker_id=None):
    return SimpleNamespace(
        id=8,
        status=status,
        attempts=attempts,
        worker_id=worker_id,
        abort_requested=False,
        queueing_lock="document-processing:35",
    )


def test_orphaned_doing_job_without_worker_is_retried_on_same_job():
    action = document_queue._stale_job_recovery_action(
        {"status": "processing", "processing_attempts": 1},
        _job("doing", worker_id=None),
        outbox_state="dispatched",
        stalled_job_ids={8},
        max_attempts=3,
    )
    assert action == "retry"


def test_stale_job_retry_uses_procrastinate_existing_job_id(monkeypatch):
    calls = []
    manager = document_queue.app.job_manager
    queued_job = _job("todo")

    async def retry_job(job_id, *, retry_at):
        calls.append((job_id, retry_at))

    async def get_job(job_id):
        assert job_id == 8
        return queued_job

    monkeypatch.setattr(manager, "retry_job_by_id_async", retry_job)
    monkeypatch.setattr(document_queue, "_get_job", get_job)

    recovered = asyncio.run(
        document_queue._retry_stale_job(_job("doing"), retry_at=object())
    )

    assert recovered.id == 8
    assert recovered.status == "todo"
    assert len(calls) == 1
    assert calls[0][0] == 8


def test_live_worker_job_is_not_recovered():
    action = document_queue._stale_job_recovery_action(
        {"status": "processing", "processing_attempts": 1},
        _job("doing", worker_id=17),
        outbox_state="dispatched",
        stalled_job_ids=set(),
        max_attempts=3,
    )
    assert action == "skip"


def test_terminal_job_is_replaced_only_after_it_is_inactive():
    action = document_queue._stale_job_recovery_action(
        {"status": "queued", "processing_attempts": 1},
        _job("aborted"),
        outbox_state="dispatched",
        stalled_job_ids=set(),
        max_attempts=3,
    )
    assert action == "replace"


def test_terminal_job_recovery_resets_outbox_for_replacement():
    document = SimpleNamespace(
        id=35,
        doc_metadata={
            "status": "processing",
            "job_id": 8,
            "processing_attempts": 1,
        },
    )
    outbox = SimpleNamespace(
        state="dispatched",
        job_id=8,
        dispatched_at=object(),
        last_error=None,
    )

    document_queue._persist_recovery_state(
        SimpleNamespace(add=lambda _row: None),
        document,
        outbox,
        action="replace",
        job_id=8,
        attempts_used=2,
    )

    assert document.doc_metadata["status"] == "queued"
    assert "job_id" not in document.doc_metadata
    assert document.doc_metadata["processing_attempts"] == 2
    assert outbox.state == "pending"
    assert outbox.job_id is None
    assert outbox.dispatched_at is None


def test_recovery_marks_document_failed_after_attempt_limit():
    action = document_queue._stale_job_recovery_action(
        {"status": "queued", "processing_attempts": 1},
        _job("failed", attempts=2),
        outbox_state="dispatched",
        stalled_job_ids=set(),
        max_attempts=3,
    )
    assert action == "fail"


def test_exhausted_recovery_persists_failed_status():
    document = SimpleNamespace(
        id=35,
        doc_metadata={"status": "processing", "job_id": 8},
    )
    outbox = SimpleNamespace(last_error=None)

    document_queue._persist_recovery_state(
        SimpleNamespace(add=lambda _row: None),
        document,
        outbox,
        action="fail",
        job_id=8,
    )

    assert document.doc_metadata["status"] == "failed"
    assert document.doc_metadata["processing_stage"] == "failed"
    assert document.doc_metadata["error_message"] == document_processing.SAFE_FAILURE_MESSAGE
    assert outbox.last_error == "Document processing attempts exhausted"


def test_delete_keeps_409_when_reconciliation_finds_live_processing(monkeypatch):
    document = SimpleNamespace(
        file_name="stored.pdf",
        doc_metadata={"status": "processing"},
    )
    session = _FakeSession(document)
    calls = []

    async def reconcile(document_id):
        calls.append(document_id)
        return 0

    monkeypatch.setattr(document_routes, "reconcile_stale_document_jobs", reconcile)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(document_routes.delete_document(35, session))

    assert exc_info.value.status_code == 409
    assert calls == [35]
    assert session.deleted == []


def test_delete_proceeds_after_reconciliation_recovers_stale_document(monkeypatch):
    document = SimpleNamespace(
        file_name="stored.pdf",
        doc_metadata={"status": "processing"},
    )
    session = _FakeSession(document)

    async def reconcile(document_id):
        assert document_id == 35
        document.doc_metadata["status"] = "queued"
        return 1

    @contextmanager
    def fake_context(*_args, **_kwargs):
        yield {}

    @contextmanager
    def fake_timer(*_args, **_kwargs):
        yield

    monkeypatch.setattr(document_routes, "reconcile_stale_document_jobs", reconcile)
    monkeypatch.setattr(document_routes, "rag_event_context", fake_context)
    monkeypatch.setattr(document_routes, "step_timer", fake_timer)
    monkeypatch.setattr(document_routes.os.path, "exists", lambda _path: False)

    response = asyncio.run(document_routes.delete_document(35, session))

    assert response["success"] is True
    assert session.deleted == [document]
    assert session.commits == 1


def test_retry_cleanup_uses_async_delete_statements():
    class Session:
        def __init__(self):
            self.statements = []

        async def execute(self, statement):
            self.statements.append(statement)

    session = Session()
    asyncio.run(document_processing._remove_previous_results(session, 4))
    assert len(session.statements) == 3
