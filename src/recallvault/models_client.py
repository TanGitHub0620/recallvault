"""Optional, bounded auxiliary models with secret-free diagnostics.

Async methods are primary. The sync adapters run a private event loop in a
worker when the caller already has a running loop (e.g. a Web/MCP handler).
Default HTTP clients are request-local, so they never cross event loops.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import math
import time
from typing import Any

import httpx

from .config import EmbeddingConfig, RerankerConfig


def run_sync(awaitable):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, awaitable).result()


async def invoke(client: Any, method: str, *args):
    function = getattr(client, method)
    if inspect.iscoroutinefunction(function):
        return await function(*args)
    result = await asyncio.to_thread(function, *args)
    return await result if inspect.isawaitable(result) else result


def normalize_vector(vector) -> list[float]:
    if not isinstance(vector, (list, tuple)) or not vector:
        raise ValueError("Empty or invalid embedding vector")
    values = [float(item) for item in vector]
    if not all(math.isfinite(item) for item in values):
        raise ValueError("Non-finite embedding vector")
    norm = math.sqrt(sum(item * item for item in values))
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("Zero or invalid embedding norm")
    return [item / norm for item in values]


class _ModelClient:
    def __init__(self, config, *, http_client: httpx.AsyncClient | None = None, timeout: float = 1.5):
        self.config = config
        self.http_client = http_client
        self.timeout = timeout
        self.last_error = ""
        self.last_state = "skipped" if not self.is_configured else "ready"

    @property
    def is_configured(self) -> bool:
        return bool(self.config.url.strip() and self.config.model.strip())

    @property
    def model_id(self) -> str:
        # Provider/base URL is part of the identity, but credentials in URL
        # parameters are never stored or surfaced as diagnostics.
        provider = hashlib.sha256(self.config.url.encode()).hexdigest()[:12]
        return f"{self.config.model}@{provider}"

    def _endpoint(self, suffix: str) -> str:
        url = self.config.url.rstrip("/")
        if getattr(self.config, "provider", "") == "cloudflare":
            return url  # Cloudflare Workers AI uses a full /ai/run/<model> URL.
        return url if url.rsplit("/", 1)[-1] == suffix else url + "/" + suffix

    async def _post(self, suffix: str, payload: dict, headers: dict) -> httpx.Response:
        if self.http_client is None:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
                return await client.post(self._endpoint(suffix), json=payload, headers=headers)
        return await self.http_client.post(self._endpoint(suffix), json=payload, headers=headers, timeout=self.timeout)

    async def _request(self, suffix: str, payload: dict) -> dict | None:
        if not self.is_configured:
            self.last_error, self.last_state = "", "skipped"
            return None
        key = self.config.api_key.get_secret_value()
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        for attempt in range(2):
            retryable = False
            try:
                response = await asyncio.wait_for(self._post(suffix, payload, headers), timeout=self.timeout)
                if response.is_success:
                    data = response.json()
                    if not isinstance(data, dict):
                        raise ValueError("Invalid response")
                    self.last_error, self.last_state = "", "ready"
                    return data
                self.last_error = f"HTTP {response.status_code}"
                retryable = response.status_code in {408, 429} or response.status_code >= 500
            except (httpx.TimeoutException, TimeoutError):
                self.last_error, retryable = "Model request timed out", True
            except httpx.HTTPError:
                self.last_error, retryable = "Model connection failed", True
            except (ValueError, TypeError, RuntimeError):
                # Never include exception text: HTTP bodies/URLs can echo keys.
                self.last_error = "Invalid model response"
            if not retryable or attempt:
                break
            await asyncio.sleep(0.05)
        self.last_state = "degraded"
        return None

    async def probe(self) -> dict:
        start = time.perf_counter()
        if not self.is_configured:
            return dict(configured=False, ok=False, latency_ms=0.0, dimensions=0, error="")
        result = await self._probe_request()
        return dict(configured=True, ok=result is not None, latency_ms=round((time.perf_counter() - start) * 1000, 3),
                    dimensions=getattr(self, "dimensions", 0), error=self.last_error)

    def probe_sync(self) -> dict:
        return run_sync(self.probe())


class EmbeddingClient(_ModelClient):
    def __init__(self, config: EmbeddingConfig | dict | None = None, **kwargs):
        super().__init__(config if isinstance(config, EmbeddingConfig) else EmbeddingConfig.model_validate(config or {}), **kwargs)
        self.dimensions = self.config.dimensions

    async def embed_many(self, texts: list[str]) -> list[list[float]] | None:
        if not texts:
            return []
        payload = {"model": self.config.model, "input": texts}
        if self.config.dimensions:
            payload["dimensions"] = self.config.dimensions
        data = await self._request("embeddings", payload)
        if data is None:
            return None
        try:
            rows = sorted(data["data"], key=lambda row: row["index"])
            if [row["index"] for row in rows] != list(range(len(texts))):
                raise ValueError("Embedding indices do not match input")
            vectors = [normalize_vector(row["embedding"]) for row in rows]
            dimensions = len(vectors[0])
            if any(len(vector) != dimensions for vector in vectors) or (self.config.dimensions and dimensions != self.config.dimensions):
                raise ValueError("Embedding dimensions do not match")
            self.dimensions = dimensions
            return vectors
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            self.last_error, self.last_state = "Invalid embedding response or dimensions", "degraded"
            return None

    async def embed(self, text: str) -> list[float] | None:
        result = await self.embed_many([text])
        return result[0] if result else None

    def embed_sync(self, text: str) -> list[float] | None:
        return run_sync(self.embed(text))

    async def _probe_request(self):
        return await self.embed("RecallVault health check")


class RerankerClient(_ModelClient):
    def __init__(self, config: RerankerConfig | dict | None = None, **kwargs):
        super().__init__(config if isinstance(config, RerankerConfig) else RerankerConfig.model_validate(config or {}), **kwargs)

    async def rerank(self, query: str, documents: list[str]) -> list[tuple[int, float]] | None:
        if not documents:
            return []
        payload = {"model": self.config.model, "query": query, "documents": documents}
        if self.config.provider == "cloudflare":
            payload = {"query": query, "contexts": [{"text": text} for text in documents]}
        data = await self._request("rerank", payload)
        if data is None:
            return None
        try:
            rows = data.get("results", data.get("data"))
            if rows is None and isinstance(data.get("result"), dict):
                rows = data["result"].get("response", data["result"].get("results"))
            if not isinstance(rows, list) or not rows:
                raise ValueError("Missing rerank results")
            results = []
            seen = set()
            for row in rows:
                index = row.get("index", row.get("id"))
                score = float(row.get("relevance_score", row.get("score")))
                if not isinstance(index, int) or not 0 <= index < len(documents) or index in seen or not math.isfinite(score):
                    raise ValueError("Invalid rerank result")
                seen.add(index)
                results.append((index, min(1.0, max(0.0, score))))
            return sorted(results, key=lambda item: (-item[1], item[0]))
        except (ValueError, TypeError, KeyError):
            self.last_error, self.last_state = "Invalid reranker response", "degraded"
            return None

    def rerank_sync(self, query: str, documents: list[str]) -> list[tuple[int, float]] | None:
        return run_sync(self.rerank(query, documents))

    async def _probe_request(self):
        return await self.rerank("health check", ["RecallVault health check"])
