"""Backfill content fingerprints without deleting or merging existing documents.

Run from ``app/backend`` after applying the idempotency SQL migration:

    python backfill_document_fingerprints.py --dry-run
    python backfill_document_fingerprints.py --apply
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Dict, Tuple

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from config import settings
from database import (
    AsyncSessionLocal,
    Document,
    DocumentFingerprint,
    dispose_async_engines,
)
from document_fingerprints import document_fingerprints

logger = logging.getLogger("document_fingerprint_backfill")


async def backfill(*, apply: bool) -> Dict[str, object]:
    async with AsyncSessionLocal() as db:
        documents = (
            await db.execute(select(Document).order_by(Document.id.asc()))
        ).scalars().all()
        existing_rows = (
            await db.execute(select(DocumentFingerprint.kind,
                                    DocumentFingerprint.digest,
                                    DocumentFingerprint.document_id))
        ).all()

    known: Dict[Tuple[str, str], int] = {
        (kind, digest): document_id
        for kind, digest, document_id in existing_rows
    }
    collisions = []
    failures = []
    added = 0

    for document in documents:
        file_path = Path(settings.upload_directory) / document.file_name
        if not file_path.is_file():
            failures.append({"document_id": document.id, "reason": "source_file_missing"})
            continue
        try:
            file_digest, text_digest = await asyncio.to_thread(
                document_fingerprints, str(file_path)
            )
        except Exception as exc:
            failures.append({
                "document_id": document.id,
                "reason": type(exc).__name__,
            })
            continue

        for kind, digest in (
            ("file_sha256", file_digest),
            ("normalized_text_sha256", text_digest),
        ):
            canonical_id = known.get((kind, digest))
            if canonical_id is not None:
                if canonical_id != document.id:
                    collisions.append({
                        "fingerprint_type": kind,
                        "canonical_document_id": canonical_id,
                        "duplicate_document_id": document.id,
                    })
                continue

            known[(kind, digest)] = document.id
            if not apply:
                continue

            async with AsyncSessionLocal() as db:
                statement = (
                    insert(DocumentFingerprint)
                    .values(
                        kind=kind,
                        digest=digest,
                        document_id=document.id,
                    )
                    .on_conflict_do_nothing(
                        constraint="uq_document_fingerprints_kind_digest"
                    )
                    .returning(DocumentFingerprint.id)
                )
                inserted_id = (await db.execute(statement)).scalar_one_or_none()
                await db.commit()
                if inserted_id is not None:
                    added += 1
                else:
                    persisted = (
                        await db.execute(
                            select(DocumentFingerprint.document_id).where(
                                DocumentFingerprint.kind == kind,
                                DocumentFingerprint.digest == digest,
                            )
                        )
                    ).scalar_one()
                    if persisted != document.id:
                        collisions.append({
                            "fingerprint_type": kind,
                            "canonical_document_id": persisted,
                            "duplicate_document_id": document.id,
                        })

    return {
        "mode": "apply" if apply else "dry-run",
        "documents_examined": len(documents),
        "fingerprints_added": added,
        "preexisting_collisions": collisions,
        "documents_not_fingerprinted": failures,
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        result = await backfill(apply=args.apply)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    finally:
        await dispose_async_engines()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
