"""
Genealogy Ancestry Chatbot Backend
Main FastAPI application for processing documents and answering genealogical queries
"""

import os
import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Make app-level INFO logs (pipeline steps, embeddings, entity extraction)
# visible in the uvicorn console.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)

from config import settings
from routes import documents, queries
from database import create_tables_async, dispose_async_engines
from document_queue import app as document_queue_app
from embedding_service import embedding_service
from async_operations_logging import (
    bind_log_context,
    configure_async_operation_logging,
    log_event,
    request_id_from_header,
    reset_log_context,
)

# Procrastinate's async Psycopg connector requires a SelectorEventLoop on
# Windows. Set policy before Uvicorn creates the application's event loop.
if os.name == "nt":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger = logging.getLogger(__name__)
    configure_async_operation_logging()
    log_event("api.lifecycle", "startup", "started")
    logger.info("Starting up - creating/verifying database tables asynchronously")
    await create_tables_async()
    await embedding_service.start()
    try:
        # The queue has its own connector/pool; SQLAlchemy uses the centralized
        # AsyncEngine pool configured in database.py.
        async with document_queue_app.open_async():
            yield
    finally:
        await embedding_service.close()
        await dispose_async_engines()
        log_event("api.lifecycle", "shutdown", "completed")
        logger.info("Application async clients and database pools closed")


app = FastAPI(
    title="Genealogy Ancestry Chatbot",
    description="AI-powered chatbot for tracing African American genealogical ancestry",
    version="1.0.0",
    lifespan=lifespan
)


@app.middleware("http")
async def log_async_request(request, call_next):
    request_id = request_id_from_header(request.headers.get("x-request-id"))
    token = bind_log_context(request_id=request_id)
    started = asyncio.get_running_loop().time()
    method = request.method
    path = request.url.path
    log_event("api.request", "request", "started", http_method=method, path=path)
    try:
        response = await call_next(request)
    except asyncio.CancelledError as exc:
        log_event(
            "api.request", "request", "cancelled",
            duration_seconds=asyncio.get_running_loop().time() - started,
            error=exc, http_method=method, path=path,
        )
        raise
    except Exception as exc:
        log_event(
            "api.request", "request", "failed",
            duration_seconds=asyncio.get_running_loop().time() - started,
            error=exc, http_method=method, path=path,
        )
        raise
    else:
        response.headers["X-Request-ID"] = request_id
        log_event(
            "api.request", "request", "completed",
            duration_seconds=asyncio.get_running_loop().time() - started,
            http_method=method, path=path, status_code=response.status_code,
        )
        return response
    finally:
        reset_log_context(token)

# Configure CORS
origins = [
    "http://localhost:3000",
    "http://localhost:8000",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8000",
]

if settings.allowed_origins:
    origins.extend(settings.allowed_origins.split(","))

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routes
app.include_router(documents.router, prefix="/api/documents", tags=["documents"])
app.include_router(queries.router, prefix="/api/queries", tags=["queries"])


@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "message": "Genealogy Ancestry Chatbot API",
        "version": "1.0.0",
        "docs": "/docs"
    }


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "service": "genealogy-chatbot-backend"
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
