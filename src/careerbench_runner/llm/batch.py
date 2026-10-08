"""Provider batch APIs for the judges.

Judging is offline work. A provider batch takes thousands of requests in one
submission, runs within a day (usually well under an hour), costs half the
synchronous price and counts against separate limits. This module is the thin
adapter: build the requests, submit, poll, stream the results back keyed by
``custom_id``. What the requests mean and where the verdicts go is
:mod:`careerbench_runner.evals.batching`.

Structured output travels as the provider's native JSON schema format
(``output_config.format``), the same mechanism the synchronous Anthropic client
uses. Forced tool calls are not an option: newer models (Claude Opus 5.5) reject
``tool_choice`` ``tool`` and ``any``. No retry loop is needed, because a batch
result is parsed once and a bad one is recorded as an error, not retried in place.
"""
from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from django.conf import settings
from pydantic import BaseModel

logger = logging.getLogger(__name__)

BATCH_PRICE_FACTOR = 0.5
"""Anthropic and OpenAI both bill batch requests at half the synchronous price."""

MAX_REQUESTS_PER_BATCH = 5_000
"""Chunk size; the API allows 100,000 requests or 256 MB, we stay far inside."""

MAX_BYTES_PER_BATCH = 150 * 1024 * 1024


@dataclass(frozen=True)
class BatchRequest:
    """One request of a batch: a prompt, a model and the schema the answer must fit."""

    custom_id: str
    prompt: str
    model: str
    schema: type[BaseModel]
    max_tokens: int = 2000
    effort: str | None = None

    @property
    def size(self) -> int:
        return len(self.prompt.encode("utf-8")) + 512


@dataclass(frozen=True)
class BatchStatus:
    processing_status: str  # in_progress | canceling | ended
    counts: dict[str, int] = field(default_factory=dict)  # processing, succeeded, errored, canceled, expired

    @property
    def ended(self) -> bool:
        return self.processing_status == "ended"


@dataclass(frozen=True)
class BatchOutcome:
    """One request's result. ``kind`` is the provider's word: succeeded, errored, expired, canceled.

    ``data`` is the parsed structured output when succeeded. ``retryable`` marks
    failures on the provider's side (overloaded, internal error, expired) that a
    follow-up batch may resolve; an invalid request never is.
    """

    custom_id: str
    kind: str
    data: dict[str, Any] | None = None
    usage: dict[str, int] = field(default_factory=dict)
    error: str = ""
    retryable: bool = False


class BaseBatchClient(ABC):
    provider: ClassVar[str] = ""

    @abstractmethod
    def submit(self, requests: Sequence[BatchRequest]) -> str:
        """Create one batch; returns the provider's batch id."""

    @abstractmethod
    def status(self, batch_id: str) -> BatchStatus: ...

    @abstractmethod
    def results(self, batch_id: str) -> Iterator[BatchOutcome]:
        """Stream the results of an ended batch; order is not the submission order."""

    @abstractmethod
    def cancel(self, batch_id: str) -> None: ...


def chunk_requests(requests: Sequence[BatchRequest]) -> list[list[BatchRequest]]:
    """Split at the count and size limits, keeping order."""
    chunks: list[list[BatchRequest]] = [[]]
    size = 0
    for request in requests:
        if chunks[-1] and (len(chunks[-1]) >= MAX_REQUESTS_PER_BATCH or size + request.size > MAX_BYTES_PER_BATCH):
            chunks.append([])
            size = 0
        chunks[-1].append(request)
        size += request.size
    return [c for c in chunks if c]


class AnthropicBatchClient(BaseBatchClient):
    """Anthropic Message Batches over the synchronous SDK client (this runs in Celery)."""

    provider = "anthropic"
    _NON_RETRYABLE = {"invalid_request_error", "authentication_error", "permission_error", "not_found_error"}

    def __init__(self, client: Any = None) -> None:
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(
                api_key=settings.ANTHROPIC_API_KEY, base_url=settings.ANTHROPIC_BASE_URL or None
            )
        return self._client

    @staticmethod
    def request_params(request: BatchRequest) -> dict[str, Any]:
        """The Messages params for one request: the prompt plus the verdict schema as the output format."""
        from anthropic import transform_schema

        output_config: dict[str, Any] = {
            "format": {"type": "json_schema", "schema": transform_schema(request.schema)},
        }
        params: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": [{"role": "user", "content": request.prompt}],
            "output_config": output_config,
        }
        if request.effort:
            params["thinking"] = {"type": "adaptive"}
            output_config["effort"] = request.effort
        return params

    def submit(self, requests: Sequence[BatchRequest]) -> str:
        batch = self.client.messages.batches.create(
            requests=[{"custom_id": r.custom_id, "params": self.request_params(r)} for r in requests]
        )
        logger.info("Submitted Anthropic batch %s with %d requests", batch.id, len(requests))
        return batch.id

    def status(self, batch_id: str) -> BatchStatus:
        batch = self.client.messages.batches.retrieve(batch_id)
        counts = batch.request_counts
        return BatchStatus(
            processing_status=batch.processing_status,
            counts={k: int(getattr(counts, k, 0) or 0) for k in ("processing", "succeeded", "errored", "canceled", "expired")},
        )

    def results(self, batch_id: str) -> Iterator[BatchOutcome]:
        for item in self.client.messages.batches.results(batch_id):
            yield self._outcome(item)

    def cancel(self, batch_id: str) -> None:
        self.client.messages.batches.cancel(batch_id)

    def _outcome(self, item: Any) -> BatchOutcome:
        result = item.result
        kind = result.type
        if kind == "succeeded":
            message = result.message
            usage = getattr(message, "usage", None)
            usage_dict = {
                "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
                "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
                "cache_read_input_tokens": int(getattr(usage, "cache_read_input_tokens", 0) or 0),
            }
            text = "".join(
                block.text for block in message.content or [] if getattr(block, "type", "") == "text"
            )
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, dict):
                return BatchOutcome(item.custom_id, "succeeded", data=data, usage=usage_dict)
            return BatchOutcome(item.custom_id, "errored", usage=usage_dict, error="no structured output in the reply", retryable=False)
        if kind == "errored":
            error = getattr(result, "error", None)
            inner = getattr(error, "error", None) or error
            etype = str(getattr(inner, "type", "") or "")
            emsg = str(getattr(inner, "message", "") or "")
            return BatchOutcome(item.custom_id, "errored", error=f"{etype}: {emsg}".strip(": "), retryable=etype not in self._NON_RETRYABLE)
        if kind == "expired":
            return BatchOutcome(item.custom_id, "expired", error="expired before it was processed", retryable=True)
        return BatchOutcome(item.custom_id, "canceled", error="canceled", retryable=False)


_CLIENTS: dict[str, type[BaseBatchClient]] = {AnthropicBatchClient.provider: AnthropicBatchClient}


def batch_client_for(provider: str) -> BaseBatchClient | None:
    """The batch client for a provider, or None when that provider runs synchronously only."""
    cls = _CLIENTS.get((provider or "").strip().lower())
    return cls() if cls else None
