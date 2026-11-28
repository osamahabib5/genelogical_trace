"""
API routes for document management
"""

import os
import asyncio
import logging
from fastapi import APIRouter, UploadFile, File, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from typing import Any, Dict, Optional
import uuid
import time

from database import AsyncSessionLocal, Document
from config import settings
from document_processing import set_document_job_id, update_document_status
from document_queue import defer_document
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
    db: AsyncSession = Depends(get_db)
):
    """
    Validate and queue a document. Extraction and embeddings run in a worker.

    Default: direct pipeline (regex entities + Ollama embeddings, no LLM calls).
    Set USE_AGENT_PROCESSING=true in .env for the DeepSeek agent instead.
    """
    file_path = None
    document_id = None
    preserve_saved_file = False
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
        unique_filename = f"{uuid.uuid4()}_{original_filename}"
        file_path = os.path.join(settings.upload_directory, unique_filename)
        with rag_event_context("file_upload", file_name=original_filename) as event:
            with step_timer(event, "save uploaded file"):
                await asyncio.to_thread(_write_upload_file, file_path, content)

            processing_method = "agentic_ai" if settings.use_agent_processing else "direct_pipeline"
            document = Document(
                title=original_filename,
                document_type=document_type.lower(),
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
            with step_timer(event, "create queued document record"):
                db.add(document)
                await db.flush()
                document_id = document.id
                await db.commit()

        try:
            job_id = await defer_document(document_id)
        except Exception as exc:
            logger.error("Unable to enqueue document %s (%s)", document_id, type(exc).__name__)
            preserve_saved_file = True
            await update_document_status(
                document_id,
                "failed",
                stage="queue unavailable",
                error_message="The upload was saved, but processing could not be scheduled. Please retry or contact support.",
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "The upload was saved, but processing could not be scheduled.",
                    "document_id": document_id,
                    "status": "failed",
                },
            ) from exc
        try:
            await set_document_job_id(document_id, job_id)
        except Exception as exc:
            # The durable job already exists. Do not mark it failed or tell the
            # client the enqueue failed; the worker also records its job ID.
            logger.warning(
                "Could not save queue correlation ID for document %s (%s)",
                document_id,
                type(exc).__name__,
            )

        logger.info("Queued document %s as job %s", document_id, job_id)
        return {
            "success": True,
            "document_id": document_id,
            "job_id": job_id,
            "status": "queued",
            "processing_method": processing_method,
            "title": original_filename,
            "message": "Document uploaded and queued for processing.",
        }
    except HTTPException:
        await db.rollback()
        if file_path and not preserve_saved_file and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                logger.warning("Could not remove rejected upload file")
        raise
    except Exception as exc:
        await db.rollback()
        logger.error("Error accepting document upload (%s)", type(exc).__name__)
        if file_path and document_id is None and os.path.exists(file_path):
            try:
                os.remove(file_path)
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
            await db.execute(select(Document).where(Document.id == document_id))
        ).scalar_one_or_none()
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")

        file_path = os.path.join(settings.upload_directory, document.file_name)

        with rag_event_context("file_delete", file_name=document.file_name) as event:
            with step_timer(event, "remove file from disk"):
                if os.path.exists(file_path):
                    os.remove(file_path)
            with step_timer(event, "delete document + chunks"):
                await db.delete(document)
                await db.commit()
            event["final_response"] = f"Deleted document {document_id}"

        return {"success": True, "message": "Document deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting document: {e}")
        raise HTTPException(status_code=500, detail=str(e))
