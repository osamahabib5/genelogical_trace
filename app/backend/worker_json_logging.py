"""Thread-safe structured JSON-array logging for the document worker."""

import json
import logging
import os
import re
import tempfile
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_EASTERN = None
try:
    _EASTERN = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    # Windows installations without the IANA timezone database fall back to
    # the machine's configured local timezone, which should be Eastern here.
    pass

_SENSITIVE_VALUE = re.compile(
    r"(?i)(api[_-]?key|password|secret|authorization|access[_-]?token)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_BEARER_VALUE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_JOB_DOCUMENT_IDS = re.compile(r"\[job:(\d+) document:(\d+)\]")
_DOCUMENT_ID = re.compile(r"\[(?:document|upload):(\d+)\]")
_FAILURE_WORDS = re.compile(r"\b(fail(?:ed|ure)?|timeout|timed out|error|exception)\b", re.I)
_MAX_MESSAGE_CHARS = 6000
_MAX_TRACEBACK_CHARS = 16000


def _safe_text(value: str, limit: int) -> str:
    value = _SENSITIVE_VALUE.sub(r"\1\2[REDACTED]", value)
    value = _BEARER_VALUE.sub("Bearer [REDACTED]", value)
    if len(value) > limit:
        return value[:limit] + "...[truncated]"
    return value


class JsonArrayLogHandler(logging.Handler):
    """Persist each log record immediately as an item in a valid JSON array."""

    def __init__(self, path: Path) -> None:
        super().__init__(level=logging.INFO)
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _timestamp(self) -> Dict[str, str]:
        now = datetime.now(_EASTERN) if _EASTERN is not None else datetime.now().astimezone()
        return {
            "timestamp": now.isoformat(timespec="milliseconds"),
            "timezone": "America/New_York" if _EASTERN is not None else f"local ({now.tzname()})",
        }

    @staticmethod
    def _step_name(message: str) -> str:
        stage = re.search(r"\bstage=([^ ]+)", message)
        if stage:
            return f"stage: {stage.group(1)}"
        batch = re.search(r"Embedding batch (\d+)", message)
        if batch:
            return f"embedding batch {batch.group(1)}"
        completed = re.search(r"step complete: ([^ ]+(?: [^ ]+)*)", message)
        if completed:
            return f"completed: {completed.group(1)}"
        return message[:200]

    def _make_event(self, record: logging.LogRecord) -> Dict[str, Any]:
        message = _safe_text(record.getMessage(), _MAX_MESSAGE_CHARS)
        event: Dict[str, Any] = {
            **self._timestamp(),
            "level": record.levelname,
            "service": record.name,
            "step": self._step_name(message),
            "message": message,
            "process_id": record.process,
            "thread": record.threadName,
        }

        ids = _JOB_DOCUMENT_IDS.search(message)
        if ids:
            event["job_id"] = int(ids.group(1))
            event["document_id"] = int(ids.group(2))
        else:
            document = _DOCUMENT_ID.search(message)
            if document:
                event["document_id"] = int(document.group(1))

        is_failure = (
            record.levelno >= logging.ERROR
            or record.exc_info is not None
            or (record.levelno >= logging.WARNING and _FAILURE_WORDS.search(message) is not None)
        )
        if is_failure:
            error: Dict[str, Any] = {"message": message}
            if record.exc_info:
                error["type"] = record.exc_info[0].__name__
                formatted = "".join(traceback.format_exception(*record.exc_info))
                error["traceback"] = _safe_text(formatted, _MAX_TRACEBACK_CHARS)
            event["error"] = error
        return event

    def emit(self, record: logging.LogRecord) -> None:
        try:
            event = self._make_event(record)
            existing: list = []
            if self.path.exists():
                try:
                    with self.path.open("r", encoding="utf-8") as log_file:
                        existing = json.load(log_file)
                    if not isinstance(existing, list):
                        raise ValueError("Worker log JSON root must be an array")
                except json.JSONDecodeError as exc:
                    raise RuntimeError(f"Existing worker log is not valid JSON: {exc}") from exc

            existing.append(event)
            temp_name: Optional[str] = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.path.parent,
                    prefix=f".{self.path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as temp_file:
                    temp_name = temp_file.name
                    json.dump(existing, temp_file, ensure_ascii=False, indent=2)
                    temp_file.write("\n")
                    temp_file.flush()
                    os.fsync(temp_file.fileno())
                os.replace(temp_name, self.path)
            finally:
                if temp_name and os.path.exists(temp_name):
                    os.unlink(temp_name)
        except Exception:
            # File logging must not stop the worker; standard terminal logging
            # remains available if the JSON log cannot be written.
            self.handleError(record)
