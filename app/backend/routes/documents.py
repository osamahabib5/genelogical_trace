"""
API routes for document management
"""

import os
import asyncio
import logging
from fastapi import APIRouter, UploadFile, File, Depends, Header, HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from typing import Any, Dict, Optional
import uuid
import time

from database import (
    AsyncSessionLocal,
    Document,
    DocumentFingerprint,
    DocumentProcessingOutbox,
)
from config import settings
from document_queue import (
    dispatch_pending_document_jobs,
    reconcile_stale_document_jobs,
)
from document_fingerprints import document_fingerprints
from idempotency import (
    IdempotencyClaim,
    claim_idempotency,
    complete_idempotency,
    fail_idempotency,
)
from rag_logging import rag_event_context, step_timer

logger = logging.getLogger(__name__)
router = APIRouter()


async def get_db():
    async with AsyncSessionLocal() as db:
        yield db


def _content_matches_extension(filename: str, content: bytes) -> bool:
    """Magic-byte check: reject files whose content does not match their
    declared extension (defense-in-depth on top of the extension whitelist)."""
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".pdf":
        return content.startswith(b"%PDF-")
    if ext == ".docx":
        return content[:4] == b"PK\x03\x04"
    if ext in {".txt", ".json"}:
        try:
            content.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


def _write_upload_file(file_path: str, content: bytes) -> None:
    with open(file_path, "wb") as output_file:
        output_file.write(content)


@router.post("/upload", status_code=202)
async def upload_document(
    file: UploadFile = File(...),
    document_type: str = "journal",
    db: AsyncSession = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """
    Validate and queue a document. Extraction and embeddings run in a worker.

    Default: direct pipeline (regex entities + Ollama embeddings, no LLM calls).
    Set USE_AGENT_PROCESSING=true in .env for the DeepSeek agent instead.
    """
    temp_path = None
    final_path = None
    idempotency_claim: Optional[IdempotencyClaim] = None
    try:
        original_filename = os.path.basename(file.filename or "upload")
        file_ext = os.path.splitext(original_filename)[1].lower()
        if file_ext not in {'.pdf', '.docx', '.txt', '.json'}:
            raise HTTPException(status_code=400, detail=f"Unsupported file type: {file_ext}")

        content = await file.read()
        if not content:
            raise HTTPException(status_code=400, detail="Empty file")
        if len(content) > settings.max_upload_size:
            raise HTTPException(status_code=413, detail="File too large")
        if not _content_matches_extension(original_filename, content):
            raise HTTPException(
                status_code=400,
                detail="File content does not match its extension (magic-byte check failed)",
            )

        os.makedirs(settings.upload_directory, exist_ok=True)
        temp_path = os.path.join(
            settings.upload_directory, f".upload-{uuid.uuid4()}{file_ext}"
        )
        await asyncio.to_thread(_write_upload_file, temp_path, content)
        try:
            file_sha256, normalized_text_sha256 = await asyncio.to_thread(
                document_fingerprints, temp_path
            )
        except ImportError:
            raise
        except Exception as exc:
            logger.info(
                "Upload extraction rejected fingerprint_status=failed error_type=%s",
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=400,
                detail="Could not extract searchable text from this file.",
            ) from exc
        normalized_document_type = document_type.lower()
        idempotency_claim = await claim_idempotency(
            db,
            scope="document-upload",
            key=idempotency_key,
            payload={
                "file_sha256": file_sha256,
                "filename": original_filename,
                "document_type": normalized_document_type,
            },
        )
        if idempotency_claim and idempotency_claim.is_replay:
            if temp_path and os.path.exists(temp_path):
                await asyncio.to_thread(os.remove, temp_path)
                temp_path = None
            return idempotency_claim.cached_response

        duplicate = (
            await db.execute(
                select(DocumentFingerprint, Document)
                .join(Document, Document.id == DocumentFingerprint.document_id)
                .where(
                    or_(
                        and_(
                            DocumentFingerprint.kind == "file_sha256",
                            DocumentFingerprint.digest == file_sha256,
                        ),
                        and_(
                            DocumentFingerprint.kind == "normalized_text_sha256",
                            DocumentFingerprint.digest == normalized_text_sha256,
                        ),
                    )
                )
                .order_by(Document.id.asc())
                .limit(1)
            )
        ).first()
        if duplicate is not None:
            fingerprint, existing_document = duplicate
            logger.info(
                "Duplicate upload rejected existing_document_id=%s "
                "fingerprint_type=%s status=%s",
                existing_document.id,
                fingerprint.kind,
                (existing_document.doc_metadata or {}).get("status", "queued"),
            )
            await fail_idempotency(db, idempotency_claim)
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "This document's content has already been uploaded.",
                    "document_id": existing_document.id,
                    "title": existing_document.title,
                    "status": (existing_document.doc_metadata or {}).get("status", "queued"),
                    "fingerprint_type": fingerprint.kind,
                },
            )

        unique_filename = f"{uuid.uuid4()}_{original_filename}"
        final_path = os.path.join(settings.upload_directory, unique_filename)
        await asyncio.to_thread(os.replace, temp_path, final_path)
        temp_path = None
        with rag_event_context("file_upload", file_name=original_filename) as event:
            with step_timer(event, "fingerprint and save uploaded file"):
                pass

            processing_method = "agentic_ai" if settings.use_agent_processing else "direct_pipeline"
            document = Document(
                title=original_filename,
                document_type=normalized_document_type,
                file_name=unique_filename,
                content=f"Queued for processing ({processing_method}).",
                doc_metadata={
                    "original_filename": original_filename,
                    "file_size": len(content),
                    "processing_method": processing_method,
                    "status": "queued",
                    "processing_stage": "waiting for worker",
                    "processing_progress": 0,
                    "status_updated_at": time.time(),
                },
            )
            db.add(document)
            await db.flush()
            document_id = document.id
            db.add_all([
                DocumentFingerprint(
                    kind="file_sha256",
                    digest=file_sha256,
                    document_id=document_id,
                ),
                DocumentFingerprint(
                    kind="normalized_text_sha256",
                    digest=normalized_text_sha256,
                    document_id=document_id,
                ),
                DocumentProcessingOutbox(document_id=document_id),
            ])
            response_body = {
                "success": True,
                "document_id": document_id,
                "job_id": None,
                "status": "queued",
                "processing_method": processing_method,
                "title": original_filename,
                "message": "Document uploaded and queued for background processing.",
            }
            await complete_idempotency(
                db, idempotency_claim, response_body, commit=False
            )
            try:
                await db.commit()
            except IntegrityError as exc:
                await db.rollback()
                if final_path and os.path.exists(final_path):
                    await asyncio.to_thread(os.remove, final_path)
                    final_path = None
                await fail_idempotency(db, idempotency_claim)
                concurrent_duplicate = (
                    await db.execute(
                        select(DocumentFingerprint, Document)
                        .join(Document, Document.id == DocumentFingerprint.document_id)
                        .where(
                            or_(
                                and_(
                                    DocumentFingerprint.kind == "file_sha256",
                                    DocumentFingerprint.digest == file_sha256,
                                ),
                                and_(
                                    DocumentFingerprint.kind == "normalized_text_sha256",
                                    DocumentFingerprint.digest == normalized_text_sha256,
                                ),
                            )
                        )
                        .order_by(Document.id.asc())
                        .limit(1)
                    )
                ).first()
                if concurrent_duplicate:
                    fingerprint, existing_document = concurrent_duplicate
                    logger.info(
                        "Concurrent duplicate upload rejected document_id=%s "
                        "existing_document_id=%s fingerprint_type=%s status=%s",
                        document_id,
                        existing_document.id,
                        fingerprint.kind,
                        (existing_document.doc_metadata or {}).get("status", "queued"),
                    )
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": "This document's content has already been uploaded.",
                            "document_id": existing_document.id,
                            "title": existing_document.title,
                            "status": (existing_document.doc_metadata or {}).get("status", "queued"),
                            "fingerprint_type": fingerprint.kind,
                        },
                    ) from exc
                raise

        try:
            await dispatch_pending_document_jobs(document_id=document_id, limit=1)
        except Exception:
            logger.exception(
                "Document %s was committed to the processing outbox but immediate dispatch failed",
                document_id,
            )
        logger.info("Accepted document %s for processing", document_id)
        return response_body
    except HTTPException:
        if idempotency_claim and not idempotency_claim.is_replay:
            await fail_idempotency(db, idempotency_claim)
        else:
            await db.rollback()
        if temp_path and os.path.exists(temp_path):
            try:
                await asyncio.to_thread(os.remove, temp_path)
            except OSError:
                logger.warning("Could not remove temporary rejected upload")
        raise
    except Exception as exc:
        if idempotency_claim and not idempotency_claim.is_replay:
            await fail_idempotency(db, idempotency_claim)
        else:
            await db.rollback()
        logger.error("Error accepting document upload (%s)", type(exc).__name__)
        for path in (temp_path, final_path):
            if path and os.path.exists(path):
                try:
                    await asyncio.to_thread(os.remove, path)
                except OSError:
                    logger.warning("Could not remove failed upload file")
        raise HTTPException(status_code=500, detail="Unable to accept document upload") from exc


@router.get("/{document_id}/status")
async def get_document_status(document_id: int, db: AsyncSession = Depends(get_db)):
    """Return safe processing status for frontend polling."""
    document = (
        await db.execute(select(Document).where(Document.id == document_id))
    ).scalar_one_or_none()
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    metadata = document.doc_metadata or {}
    return {
        "document_id": document.id,
        "title": document.title,
        "status": metadata.get("status", "queued"),
        "stage": metadata.get("processing_stage", "waiting for worker"),
        "progress": metadata.get("processing_progress", 0),
        "job_id": metadata.get("job_id"),
        "error": metadata.get("error_message"),
        "chunks": metadata.get("chunk_count"),
        "footnotes": metadata.get("footnote_count"),
        "person_records": metadata.get("person_records"),
    }


@router.get("/list")
async def list_documents(
    doc_type: Optional[str] = None,
    skip: int = 0,
    limit: int = 10,
    db: AsyncSession = Depends(get_db)
):
    try:
        filters = []
        if doc_type:
            filters.append(Document.document_type == doc_type.lower())
        total = (
            await db.execute(select(func.count(Document.id)).where(*filters))
        ).scalar_one()
        statement = (
            select(Document)
            .options(
                selectinload(Document.chunks),
                selectinload(Document.footnotes),
                selectinload(Document.ancestry_data),
            )
            .where(*filters)
            .order_by(Document.upload_date.desc())
            .offset(skip)
            .limit(limit)
        )
        documents = (await db.execute(statement)).scalars().unique().all()
        return {
            "total": total,
            "documents": [
                {
                    "id": doc.id,
                    "title": doc.title,
                    "type": doc.document_type,
                    "filename": doc.file_name,
                    "upload_date": doc.upload_date.isoformat() if doc.upload_date else None,
                    "chunks": len(doc.chunks),
                    "footnotes": len(doc.footnotes),
                    "ancestors_found": len(doc.ancestry_data)
                }
                for doc in documents
            ]
        }
    except Exception as e:
        logger.error(f"Error listing documents: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{document_id}")
async def get_document(document_id: int, db: AsyncSession = Depends(get_db)):
    try:
        statement = (
            select(Document)
            .options(
                selectinload(Document.chunks),
                selectinload(Document.footnotes),
                selectinload(Document.ancestry_data),
            )
            .where(Document.id == document_id)
        )
        document = (await db.execute(statement)).scalars().unique().first()
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")

        with rag_event_context("file_view", file_name=document.file_name) as event:
            with step_timer(event, "load document relationships"):
                result = {
                    "id": document.id,
                    "title": document.title,
                    "type": document.document_type,
                    "filename": document.file_name,
                    "upload_date": document.upload_date.isoformat() if document.upload_date else None,
                    "content_preview": document.content[:500] if document.content else None,
                    "chunks": len(document.chunks),
                    "footnotes": len(document.footnotes),
                    "ancestry_records": len(document.ancestry_data),
                    "metadata": document.doc_metadata
                }
            event["final_response"] = f"Viewed document {document_id}: {document.title}"

        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting document: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{document_id}/footnotes")
async def get_document_footnotes(document_id: int, db: AsyncSession = Depends(get_db)):
    try:
        statement = (
            select(Document)
            .options(selectinload(Document.footnotes))
            .where(Document.id == document_id)
        )
        document = (await db.execute(statement)).scalars().unique().first()
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        return {
            "document_id": document_id,
            "title": document.title,
            "footnote_count": len(document.footnotes),
            "footnotes": [fn.to_dict() for fn in document.footnotes]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting footnotes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{document_id}")
async def delete_document(document_id: int, db: AsyncSession = Depends(get_db)):
    try:
        document = (
            await db.execute(
                select(Document)
                .where(Document.id == document_id)
            )
        ).scalar_one_or_none()
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        status = (document.doc_metadata or {}).get("status", "queued")
        if status == "processing":
            await reconcile_stale_document_jobs(document_id=document_id)
        document = (
            await db.execute(
                select(Document)
                .where(Document.id == document_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        status = (document.doc_metadata or {}).get("status", "queued")
        if status == "processing":
            raise HTTPException(
                status_code=409,
                detail="Document processing is in progress; try deleting it again when processing finishes.",
            )

        file_path = os.path.join(settings.upload_directory, document.file_name)

        with rag_event_context("file_delete", file_name=document.file_name) as event:
            with step_timer(event, "delete document + chunks"):
                await db.delete(document)
                await db.commit()
            with step_timer(event, "remove file from disk"):
                if os.path.exists(file_path):
                    await asyncio.to_thread(os.remove, file_path)
            event["final_response"] = f"Deleted document {document_id}"

        return {"success": True, "message": "Document deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting document: {e}")
        raise HTTPException(status_code=500, detail=str(e))
