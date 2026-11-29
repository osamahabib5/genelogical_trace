"""Database-backed idempotency records for retryable API operations."""

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database import IdempotencyRequest

_RECORD_TTL = timedelta(hours=24)
_PROCESSING_LEASE = timedelta(minutes=30)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IdempotencyClaim:
    record_id: int
    scope: str
    key: str
    lease_token: str
    cached_response: Optional[Dict[str, Any]] = None
    is_replay: bool = False


def request_fingerprint(payload: Any) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def claim_idempotency(
    db: AsyncSession,
    *,
    scope: str,
    key: Optional[str],
    payload: Any,
) -> Optional[IdempotencyClaim]:
    """Reserve a request key, replay a completed response, or reject conflicts."""
    if key is None:
        return None
    key = key.strip()
    if not key or len(key) > 200:
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key header")

    now = datetime.now(timezone.utc)
    lease_token = str(uuid.uuid4())
    payload_hash = request_fingerprint(payload)
    statement = (
        insert(IdempotencyRequest)
        .values(
            scope=scope,
            key=key,
            request_hash=payload_hash,
            state="in_progress",
            created_at=now,
            updated_at=now,
            lease_expires_at=now + _PROCESSING_LEASE,
            expires_at=now + _RECORD_TTL,
            lease_token=lease_token,
        )
        .on_conflict_do_nothing(
            constraint="uq_idempotency_requests_scope_key"
        )
        .returning(IdempotencyRequest.id)
    )
    inserted_id = (await db.execute(statement)).scalar_one_or_none()
    if inserted_id is not None:
        await db.commit()
        return IdempotencyClaim(inserted_id, scope, key, lease_token)

    record = (
        await db.execute(
            select(IdempotencyRequest)
            .where(
                IdempotencyRequest.scope == scope,
                IdempotencyRequest.key == key,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if record is None:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Could not reserve request key; retry")
    if record.expires_at <= now:
        record.request_hash = payload_hash
        record.state = "in_progress"
        record.response = None
        record.updated_at = now
        record.lease_expires_at = now + _PROCESSING_LEASE
        record.expires_at = now + _RECORD_TTL
        record.lease_token = lease_token
        await db.commit()
        return IdempotencyClaim(record.id, scope, key, lease_token)
    if record.request_hash != payload_hash:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This Idempotency-Key was already used with a different request.",
        )
    if record.state == "failed":
        record.state = "in_progress"
        record.response = None
        record.updated_at = now
        record.lease_expires_at = now + _PROCESSING_LEASE
        record.expires_at = now + _RECORD_TTL
        record.lease_token = lease_token
        await db.commit()
        return IdempotencyClaim(record.id, scope, key, lease_token)
    if record.state == "completed":
        response = dict(record.response or {})
        await db.commit()
        return IdempotencyClaim(
            record.id, scope, key, record.lease_token,
            cached_response=response, is_replay=True,
        )
    if record.lease_expires_at <= now:
        record.updated_at = now
        record.lease_expires_at = now + _PROCESSING_LEASE
        record.expires_at = now + _RECORD_TTL
        record.lease_token = lease_token
        await db.commit()
        return IdempotencyClaim(record.id, scope, key, lease_token)

    await db.rollback()
    raise HTTPException(
        status_code=409,
        detail="A request with this Idempotency-Key is still being processed.",
    )


async def complete_idempotency(
    db: AsyncSession,
    claim: Optional[IdempotencyClaim],
    response: Dict[str, Any],
    *,
    commit: bool = True,
) -> None:
    if claim is None:
        return
    record = await db.get(IdempotencyRequest, claim.record_id)
    if (
        record is None
        or record.lease_token != claim.lease_token
        or record.state != "in_progress"
    ):
        raise RuntimeError("Idempotency reservation is no longer owned by this request")
    record.state = "completed"
    record.response = jsonable_encoder(response)
    record.updated_at = datetime.now(timezone.utc)
    if commit:
        await db.commit()


async def fail_idempotency(db: AsyncSession, claim: Optional[IdempotencyClaim]) -> None:
    if claim is None or claim.is_replay:
        return
    try:
        await db.rollback()
        record = await db.get(IdempotencyRequest, claim.record_id)
        if (
            record is not None
            and record.lease_token == claim.lease_token
            and record.state == "in_progress"
        ):
            record.state = "failed"
            record.updated_at = datetime.now(timezone.utc)
            record.lease_expires_at = datetime.now(timezone.utc)
            await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning("Could not release idempotency reservation (%s)", type(exc).__name__)
