"""
Embedding service - supports Ollama (default), OpenAI, and Azure Foundry.
DeepSeek and Groq do not provide embedding endpoints. 
"""

import logging
import time
import asyncio
import requests
import httpx
from typing import List, Optional
from config import settings
from async_operations_logging import async_operation

logger = logging.getLogger(__name__)


class EmbeddingService:
    def __init__(self):
        self.provider = settings.embedding_provider
        self._async_http_client: Optional[httpx.AsyncClient] = None
        self._async_openai_client = None
        self._async_azure_client = None
        self._async_lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(max(1, settings.embedding_max_concurrency))
        logger.info(f"Embedding service using provider: {self.provider}")

    async def start(self) -> None:
        """Initialize reusable async embedding clients for this process."""
        async with async_operation("embedding.client", "start"):
            async with self._async_lock:
                if self._async_http_client is None:
                    timeout = httpx.Timeout(
                        settings.embedding_request_timeout_seconds,
                        connect=min(15.0, settings.embedding_request_timeout_seconds),
                    )
                    self._async_http_client = httpx.AsyncClient(timeout=timeout)
                if self.provider == "openai" and self._async_openai_client is None:
                    from openai import AsyncOpenAI
                    self._async_openai_client = AsyncOpenAI(
                        api_key=settings.openai_api_key,
                        timeout=settings.embedding_request_timeout_seconds,
                        max_retries=0,
                    )
                elif self.provider == "azure-foundry" and self._async_azure_client is None:
                    from openai import AsyncAzureOpenAI
                    self._async_azure_client = AsyncAzureOpenAI(
                        api_version=settings.azure_foundry_embed_version,
                        azure_endpoint=settings.azure_foundry_endpoint,
                        api_key=settings.azure_foundry_api_key,
                        timeout=settings.embedding_request_timeout_seconds,
                        max_retries=0,
                    )

    async def close(self) -> None:
        """Close reusable async clients during process shutdown."""
        async with async_operation("embedding.client", "close"):
            async with self._async_lock:
                if self._async_http_client is not None:
                    await self._async_http_client.aclose()
                    self._async_http_client = None
                if self._async_openai_client is not None:
                    await self._async_openai_client.close()
                    self._async_openai_client = None
                if self._async_azure_client is not None:
                    await self._async_azure_client.close()
                    self._async_azure_client = None

    def _active_embedding_model(self) -> str:
        if self.provider == "openai":
            return settings.openai_embedding_model
        if self.provider == "azure-foundry":
            return settings.azure_foundry_embed_model
        return settings.ollama_embed_model

    async def _ensure_async_clients(self) -> None:
        if self._async_http_client is None:
            await self.start()

    async def aembed_text(self, text: str) -> List[float]:
        """Asynchronously embed one query or record, preserving legacy fallback."""
        try:
            return (await self.aembed_texts([text]))[0]
        except Exception as exc:
            logger.error("Error generating embedding (%s): %s", type(exc).__name__, exc)
            return [0.0] * settings.embedding_dimension

    async def aembed_texts(
        self, texts: List[str], batch_size: Optional[int] = None
    ) -> List[List[float]]:
        """Embed text batches without blocking the current event loop."""
        if not texts:
            return []
        selected_batch_size = max(1, int(batch_size or settings.embed_batch_size))
        batch_count = (len(texts) + selected_batch_size - 1) // selected_batch_size
        all_embeddings: List[List[float]] = []
        for offset in range(0, len(texts), selected_batch_size):
            batch = texts[offset:offset + selected_batch_size]
            batch_number = offset // selected_batch_size + 1
            logger.info(
                "Embedding batch %s (%s-%s of %s)",
                batch_number,
                offset + 1,
                min(offset + selected_batch_size, len(texts)),
                len(texts),
            )
            async with async_operation(
                "embedding.batch", "embed_texts",
                provider=self.provider,
                model=self._active_embedding_model(),
                batch_number=batch_number,
                batch_count=batch_count,
                input_count=len(batch),
            ):
                embeddings = await self._embed_batch_with_retry_async(batch, batch_number)
            all_embeddings.extend(embeddings)
            logger.info(
                "Embedded batch %s: %s vectors (dim=%s)",
                batch_number,
                len(embeddings),
                len(embeddings[0]) if embeddings else "n/a",
            )
        return all_embeddings

    async def _embed_batch_with_retry_async(
        self, batch: List[str], batch_num: int, max_attempts: int = 2
    ) -> List[List[float]]:
        last_error: Optional[Exception] = None
        attempts_used = 0
        for attempt in range(1, max_attempts + 1):
            attempts_used = attempt
            try:
                async with async_operation(
                    "embedding.request", "embed_batch",
                    provider=self.provider,
                    model=self._active_embedding_model(),
                    batch_number=batch_num,
                    attempt=attempt,
                    input_count=len(batch),
                ):
                    await self._ensure_async_clients()
                    async with self._semaphore:
                        if self.provider == "openai":
                            response = await self._async_openai_client.embeddings.create(
                                input=batch, model=settings.openai_embedding_model
                            )
                            return [item.embedding for item in response.data]
                        if self.provider == "azure-foundry":
                            logger.info(
                                "Embedding %s texts using Azure Foundry: %s",
                                len(batch), settings.azure_foundry_embed_model,
                            )
                            response = await self._async_azure_client.embeddings.create(
                                input=batch, model=settings.azure_foundry_embed_model
                            )
                            return [item.embedding for item in response.data]

                        response = await self._async_http_client.post(
                            f"{settings.ollama_base_url}/api/embed",
                            json={"model": settings.ollama_embed_model, "input": batch},
                        )
                        response.raise_for_status()
                        embeddings = response.json()["embeddings"]
                        if embeddings:
                            logger.info(
                                "Ollama '%s' returned %s embeddings of dimension %s",
                                settings.ollama_embed_model,
                                len(embeddings),
                                len(embeddings[0]),
                            )
                        return embeddings
            except Exception as exc:
                last_error = exc
                if attempt < max_attempts and self._is_transient_embedding_error(exc):
                    logger.warning(
                        "Embedding batch %s failed on attempt %s: %s; retrying once...",
                        batch_num, attempt, exc,
                    )
                    await asyncio.sleep(min(2 ** (attempt - 1), 4))
                else:
                    break
        raise RuntimeError(
            f"Embedding batch {batch_num} failed after {attempts_used} attempt(s) "
            f"(max {max_attempts}): {last_error}"
        ) from last_error

    @staticmethod
    def _is_transient_embedding_error(exc: Exception) -> bool:
        """Retry timeouts/network errors and retryable HTTP/provider statuses only."""
        visited = set()
        current: Optional[BaseException] = exc
        while current is not None and id(current) not in visited:
            visited.add(id(current))
            if isinstance(current, (httpx.TimeoutException, httpx.NetworkError)):
                return True
            status_code = getattr(current, "status_code", None)
            if status_code is None:
                status_code = getattr(getattr(current, "response", None), "status_code", None)
            if status_code in {408, 409, 425, 429} or (
                isinstance(status_code, int) and status_code >= 500
            ):
                return True
            current = current.__cause__ or current.__context__
        return False

    def embed_text(self, text: str) -> List[float]:
        """Embed a single text string."""
        logger.info(f"Embedding single text ({len(text)} chars) via provider '{self.provider}'")
        try:
            if self.provider == "openai":
                return self._embed_openai_batch([text])[0]
            elif self.provider == "azure-foundry":
                return self._embed_azure_foundry_batch([text])[0]
            else:
                return self._embed_ollama_batch([text])[0]
        except Exception as e:
            logger.error(f"Error generating embedding: {e}")
            return [0.0] * settings.embedding_dimension

    def embed_texts(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
        """
        Embed multiple texts using batching for efficiency.
        """
        if not texts:
            return []

        all_embeddings = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            batch_num = i // batch_size + 1
            logger.info(f"Embedding batch {batch_num} ({i+1}-{min(i+batch_size, len(texts))} of {len(texts)})")
            batch_embeddings = self._embed_batch_with_retry(batch, batch_num)
            all_embeddings.extend(batch_embeddings)
            logger.info(
                f"Embedded batch {batch_num}: {len(batch_embeddings)} vectors"
                f" (dim={len(batch_embeddings[0]) if batch_embeddings else 'n/a'})"
            )

        return all_embeddings

    def _embed_batch_with_retry(
        self,
        batch: List[str],
        batch_num: int,
        max_attempts: int = 2,
    ) -> List[List[float]]:
        """Embed one batch, retrying once on transient failure.

        Raises on the final attempt instead of returning zero-vectors, so a
        failed upload fails loudly rather than silently corrupting the
        vector index with zero embeddings.
        """
        last_error: Optional[Exception] = None
        for attempt in range(1, max_attempts + 1):
            try:
                if self.provider == "openai":
                    return self._embed_openai_batch(batch)
                elif self.provider == "azure-foundry":
                    return self._embed_azure_foundry_batch(batch)
                else:
                    return self._embed_ollama_batch(batch)
            except Exception as exc:
                last_error = exc
                if attempt < max_attempts:
                    logger.warning(
                        f"Embedding batch {batch_num} failed on attempt {attempt}: "
                        f"{exc}; retrying once..."
                    )
                    time.sleep(1)
        raise RuntimeError(
            f"Embedding batch {batch_num} failed after {max_attempts} attempts: {last_error}"
        ) from last_error

    def _embed_ollama_batch(self, texts: List[str]) -> List[List[float]]:
        response = requests.post(
            f"{settings.ollama_base_url}/api/embed",
            json={
                "model": settings.ollama_embed_model,
                "input": texts
            },
            timeout=120
        )
        response.raise_for_status()
        embeddings = response.json()["embeddings"]
        if embeddings:
            logger.info(
                f"Ollama '{settings.ollama_embed_model}' returned {len(embeddings)} "
                f"embeddings of dimension {len(embeddings[0])}"
            )
        return embeddings

    def _embed_openai_batch(self, texts: List[str]) -> List[List[float]]:
        from openai import OpenAI
        client = OpenAI(api_key=settings.openai_api_key)
        response = client.embeddings.create(
            input=texts,
            model=settings.openai_embedding_model
        )
        return [item.embedding for item in response.data]

    def _embed_azure_foundry_batch(self, texts: List[str]) -> List[List[float]]:
        """
        Send multiple texts to Azure Foundry embeddings endpoint.
        """
        from openai import AzureOpenAI

        endpoint = settings.azure_foundry_endpoint
        if not endpoint.endswith('/'):
            endpoint += '/'

        # Standard OpenAI-style Azure authentication
        client = AzureOpenAI(
            api_version=settings.azure_foundry_embed_version,
            azure_endpoint=settings.azure_foundry_endpoint,
            api_key=settings.azure_foundry_api_key
        )

        logger.info(f"Embedding {len(texts)} texts using Azure Foundry: {settings.azure_foundry_embed_model}")
        response = client.embeddings.create(
            input=texts,
            model=settings.azure_foundry_embed_model
        )
        
        embeddings = [item.embedding for item in response.data]
        logger.info(f"Successfully generated {len(embeddings)} embeddings")
        return embeddings


embedding_service = EmbeddingService()
