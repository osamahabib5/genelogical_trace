"""Privacy-conscious JSONL logging for async request and worker operations."""

import asyncio
import contextvars
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, Iterator, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import settings

_log_context: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar(
    "async_operations_log_context", default={}
)
_configuration_lock = threading.Lock()
_configured = False
_logger = logging.getLogger("async_operations")
_MAX_ERROR_CHARS = 600
_SAFE_FIELDS = {
    "request_id", "job_id", "document_id", "attempt", "stage", "queue",
    "provider", "model", "batch_number", "batch_count", "input_count",
    "result_count", "session_id", "connection_id", "http_method", "path",
    "status_code", "reason", "outcome", "worker_id", "progress_percent",
}
_SENSITIVE_KEY = re.compile(r"(?i)(password|secret|api.?key|authorization|token|prompt|content|embedding|connection.?string|dsn)")
_SENSITIVE_VALUE = re.compile(
    r"(?i)(api[_-]?key|password|secret|authorization|access[_-]?token)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_URL_CREDENTIALS = re.compile(r"(?i)(\w+://)[^/@\s]+:[^/@\s]+@")


def configure_async_operation_logging() -> None:
    """Install a bounded rotating JSONL handler; failures never block startup."""
    global _configured
    if _configured:
        return
    with _configuration_lock:
        if _configured:
            return
        try:
            log_path = Path(settings.async_operations_log_path).expanduser()
            if not log_path.is_absolute():
                log_path = Path(__file__).resolve().parent / log_path
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                log_path,
                maxBytes=max(1024 * 1024, int(settings.async_operations_log_max_bytes)),
                backupCount=max(1, int(settings.async_operations_log_backup_count)),
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            _logger.handlers.clear()
            _logger.addHandler(handler)
            _logger.setLevel(logging.INFO)
            _logger.propagate = False
            _configured = True
        except Exception:
            # A file logging configuration issue must never disable the app.
            _logger.addHandler(logging.NullHandler())
            _logger.propagate = False
            _configured = True


def bind_log_context(**fields: Any):
    """Set safe correlation fields in this async context and return reset token."""
    safe = {key: value for key, value in fields.items() if key in _SAFE_FIELDS and value is not None}
    return _log_context.set({**_log_context.get(), **safe})


def reset_log_context(token) -> None:
    try:
        _log_context.reset(token)
    except Exception:
        pass


@contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    token = bind_log_context(**fields)
    try:
        yield
    finally:
        reset_log_context(token)


def _safe_error(error: Any) -> str:
    value = str(error)
    value = _URL_CREDENTIALS.sub(r"\1[REDACTED]@", value)
    value = _SENSITIVE_VALUE.sub(r"\1\2[REDACTED]", value)
    value = _BEARER.sub("Bearer [REDACTED]", value)
    return value[:_MAX_ERROR_CHARS] + ("...[truncated]" if len(value) > _MAX_ERROR_CHARS else "")


def _timestamp_pair() -> Dict[str, str]:
    now = datetime.now(timezone.utc)
    try:
        zone_name = settings.async_operations_log_timezone
        local = now.astimezone(ZoneInfo(zone_name))
    except (ZoneInfoNotFoundError, ValueError):
        local = now.astimezone()
        zone_name = f"local ({local.tzname()})"
    return {
        "timestamp_utc": now.isoformat(timespec="milliseconds"),
        "timestamp_local": local.isoformat(timespec="milliseconds"),
        "timezone": zone_name,
    }


def log_event(
    component: str,
    action: str,
    status: str,
    *,
    duration_seconds: Optional[float] = None,
    error: Optional[BaseException] = None,
    **fields: Any,
) -> None:
    """Write one bounded JSON event. Unknown/sensitive fields are discarded."""
    try:
        configure_async_operation_logging()
        task = None
        try:
            task = asyncio.current_task()
        except RuntimeError:
            pass
        event: Dict[str, Any] = {
            **_timestamp_pair(),
            **_log_context.get(),
            "process_id": os.getpid(),
            "thread_id": threading.get_native_id(),
            "thread_name": threading.current_thread().name,
            "async_task_id": id(task) if task is not None else None,
            "async_task_name": task.get_name() if task is not None else None,
            "component": component[:100],
            "action": action[:100],
            "status": status,
        }
        for key, value in fields.items():
            if key not in _SAFE_FIELDS or _SENSITIVE_KEY.search(key):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                event[key] = value[:200] if isinstance(value, str) else value
        if duration_seconds is not None:
            event["duration_seconds"] = round(max(0.0, duration_seconds), 6)
        if error is not None:
            event["error_type"] = type(error).__name__[:120]
            event["error_message"] = _safe_error(error)
        _logger.info(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
    except Exception:
        # Logging must never fail a request, worker operation, or shutdown.
        return


@asynccontextmanager
async def async_operation(component: str, action: str, **fields: Any):
    """Emit start/end/failure/cancellation events for an awaited operation."""
    started = time.perf_counter()
    log_event(component, action, "started", **fields)
    try:
        yield
    except asyncio.CancelledError as exc:
        log_event(
            component, action, "cancelled",
            duration_seconds=time.perf_counter() - started, error=exc, **fields,
        )
        raise
    except BaseException as exc:
        log_event(
            component, action, "failed",
            duration_seconds=time.perf_counter() - started, error=exc, **fields,
        )
        raise
    else:
        log_event(
            component, action, "completed",
            duration_seconds=time.perf_counter() - started, **fields,
        )


def log_async_call(component: str, action: Optional[str] = None):
    """Decorator for async methods; logs only safe correlation/operation metadata."""
    def decorate(function):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            async with async_operation(component, action or function.__name__):
                return await function(*args, **kwargs)
        return wrapped
    return decorate


def request_id_from_header(value: Optional[str]) -> str:
    """Accept a short safe client request ID or create a UUID."""
    if value and re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", value):
        return value
    return str(uuid.uuid4())
