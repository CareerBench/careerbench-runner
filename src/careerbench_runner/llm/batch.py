"""Provider batch APIs for the judges.

Judging is offline work. A provider batch takes thousands of requests in one
submission, runs within a day (usually well under an hour), costs half the
synchronous price and counts against separate limits. This module is the thin
adapter: build the requests, submit, poll, stream the results back keyed by
``custom_id``. What the requests mean and where the verdicts go is
:mod:`careerbench_runner.evals.batching`.

Structured output travels as each provider's native JSON schema format
(Anthropic ``output_config.format``, OpenAI ``response_format``, Vertex AI
``responseJsonSchema``), the same
mechanism the synchronous clients use. Forced tool calls are not an option:
newer models (Claude Opus 5.5) reject ``tool_choice`` ``tool`` and ``any``. No
retry loop is needed, because a batch result is parsed once and a bad one is
recorded as an error, not retried in place.
"""
from __future__ import annotations

import json
import logging
import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from django.conf import settings
from pydantic import BaseModel

from careerbench_runner.llm.anthropic_client import user_content
from careerbench_runner.llm.base import prompt_cache_key
from careerbench_runner.llm.openai_client import openai_cache_fields
from careerbench_runner.llm.usage import anthropic_cache_writes

logger = logging.getLogger(__name__)

BATCH_PRICE_FACTOR = 0.5
"""Anthropic, OpenAI and Vertex AI all bill batch requests at half the synchronous price."""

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
    cacheable_prefix_chars: int = 0

    @property
    def size(self) -> int:
        return len(self.prompt.encode("utf-8")) + 512

    def cache_key(self) -> str:
        return prompt_cache_key(self.prompt, self.cacheable_prefix_chars)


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


def anthropic_cache_ttl(requests_sharing_prefix: int) -> str | None:
    """The cache TTL for a group of requests of one batch that share a cacheable prefix.

    A single request has nobody to share a cache write with, so it gets no hint.
    Two requests may well run within five minutes of each other (a 5m write costs
    1.25x input). Three or more get the 1h TTL Anthropic recommends for batches:
    the batch runs them in no set order and over an unknown span, and the 2x
    write is repaid by the 0.1x reads.
    """
    if requests_sharing_prefix <= 1:
        return None
    if requests_sharing_prefix == 2:
        return "5m"
    return "1h"


def anthropic_cache_groups(requests: Sequence[BatchRequest]) -> dict[tuple[str, str | None, str], int]:
    """How many requests of a batch share each (model, effort, cacheable prefix).

    Thinking settings are part of Anthropic's cache key, so the effort splits groups.
    """
    sizes: dict[tuple[str, str | None, str], int] = {}
    for request in requests:
        key = (request.model, request.effort, request.cache_key())
        sizes[key] = sizes.get(key, 0) + 1
    return sizes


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
    def request_params(request: BatchRequest, cache_ttl: str | None = None) -> dict[str, Any]:
        """The Messages params for one request: the prompt plus the verdict schema as the output format.

        With a ``cache_ttl``, the request's cacheable prefix is marked for prompt caching.
        """
        from anthropic import transform_schema

        output_config: dict[str, Any] = {
            "format": {"type": "json_schema", "schema": transform_schema(request.schema)},
        }
        content = user_content(request.prompt, request.cacheable_prefix_chars, cache_ttl)
        params: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": [{"role": "user", "content": content}],
            "output_config": output_config,
        }
        if request.effort:
            params["thinking"] = {"type": "adaptive"}
            output_config["effort"] = request.effort
        return params

    def submit(self, requests: Sequence[BatchRequest]) -> str:
        # Requests sharing a prefix run concurrently and in no set order, so cache hits
        # are best-effort: siblings that start before the first write lands each pay a
        # write. Possible future optimization (not built): if the logged hit rates are
        # low, warm each prefix group with one request first (1h TTL) and submit the rest
        # once it has answered. That needs a check that a cache entry written by the
        # synchronous Messages API is read by Batch API requests, and it would have to
        # run per chunk, since a 1h entry can age out before a later chunk starts.
        group_sizes = anthropic_cache_groups(requests)
        entries = []
        for r in requests:
            group_size = group_sizes[(r.model, r.effort, r.cache_key())]
            params = self.request_params(r, anthropic_cache_ttl(group_size))
            entries.append({"custom_id": r.custom_id, "params": params})
        batch = self.client.messages.batches.create(requests=entries)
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
            write_5m, write_1h = anthropic_cache_writes(usage)
            usage_dict = {
                "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
                "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
                "cache_read_input_tokens": int(getattr(usage, "cache_read_input_tokens", 0) or 0),
                "reasoning_tokens": 0,
                "cache_write_5m_tokens": write_5m,
                "cache_write_1h_tokens": write_1h,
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


class OpenAIBatchClient(BaseBatchClient):
    """OpenAI Batch API over Chat Completions: a JSONL input file in, output and error files back.

    Each request is the call the synchronous client makes: a JSON schema response
    format, and either ``temperature`` with ``max_completion_tokens`` or, for a
    reasoning judge, ``reasoning_effort`` (reasoning models reject a temperature).
    """

    provider = "openai"
    ENDPOINT = "/v1/chat/completions"
    TEMPERATURE = 0.1
    _ENDED = {"completed", "failed", "expired", "cancelled"}

    def __init__(self, client: Any = None) -> None:
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import openai

            from careerbench_runner.llm.openai_client import _openai_sdk_base_url

            self._client = openai.OpenAI(
                api_key=settings.OPENAI_API_KEY, base_url=_openai_sdk_base_url(settings.OPENAI_BASE_URL)
            )
        return self._client

    @classmethod
    def request_body(cls, request: BatchRequest) -> dict[str, Any]:
        """The Chat Completions body for one request: the prompt plus the verdict schema as the response format.

        Caching is automatic on OpenAI; the body adds the same ``prompt_cache_key``
        (and optional retention) as the synchronous client.
        """
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [{"role": "user", "content": request.prompt}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": request.schema.__name__, "schema": request.schema.model_json_schema()},
            },
            "max_completion_tokens": request.max_tokens,
        }
        if request.effort and request.effort != "none":
            body["reasoning_effort"] = request.effort
        else:
            body["temperature"] = cls.TEMPERATURE
        cache_fields = openai_cache_fields(request.prompt, request.cacheable_prefix_chars)
        body.update(cache_fields)
        return body

    def submit(self, requests: Sequence[BatchRequest]) -> str:
        lines = [
            json.dumps({"custom_id": r.custom_id, "method": "POST", "url": self.ENDPOINT, "body": self.request_body(r)})
            for r in requests
        ]
        upload = self.client.files.create(file=("batch.jsonl", "\n".join(lines).encode("utf-8")), purpose="batch")
        batch = self.client.batches.create(input_file_id=upload.id, endpoint=self.ENDPOINT, completion_window="24h")
        logger.info("Submitted OpenAI batch %s with %d requests", batch.id, len(requests))
        return batch.id

    def status(self, batch_id: str) -> BatchStatus:
        batch = self.client.batches.retrieve(batch_id)
        counts = batch.request_counts
        total = int(getattr(counts, "total", 0) or 0)
        completed = int(getattr(counts, "completed", 0) or 0)
        failed = int(getattr(counts, "failed", 0) or 0)
        if batch.status in self._ENDED:
            processing_status = "ended"
        elif batch.status == "cancelling":
            processing_status = "canceling"
        else:
            processing_status = "in_progress"
        return BatchStatus(
            processing_status=processing_status,
            counts={"processing": max(total - completed - failed, 0), "succeeded": completed, "errored": failed,
                    "canceled": 0, "expired": 0},
        )

    def results(self, batch_id: str) -> Iterator[BatchOutcome]:
        """Every request of the batch, once: answered ones from the output and error files, the rest as failures.

        A batch that failed validation, expired or was canceled leaves requests in
        neither file; they come back as outcomes too, so no row waits forever.
        """
        batch = self.client.batches.retrieve(batch_id)
        seen: set[str] = set()
        for file_id in (batch.output_file_id, batch.error_file_id):
            for line in self._lines(file_id):
                outcome = self._outcome(line)
                seen.add(outcome.custom_id)
                yield outcome
        for line in self._lines(batch.input_file_id):
            if line["custom_id"] not in seen:
                yield self._unanswered(line["custom_id"], batch)

    def cancel(self, batch_id: str) -> None:
        self.client.batches.cancel(batch_id)

    def _lines(self, file_id: str | None) -> Iterator[dict[str, Any]]:
        if not file_id:
            return
        for raw in self.client.files.content(file_id).text.splitlines():
            if raw.strip():
                yield json.loads(raw)

    @staticmethod
    def _unanswered(custom_id: str, batch: Any) -> BatchOutcome:
        if batch.status == "expired":
            return BatchOutcome(custom_id, "expired", error="expired before it was processed", retryable=True)
        if batch.status == "cancelled":
            return BatchOutcome(custom_id, "canceled", error="canceled", retryable=False)
        errors = getattr(getattr(batch, "errors", None), "data", None) or []
        reason = "; ".join(str(getattr(e, "message", "") or "") for e in errors) or "no result in the batch output"
        return BatchOutcome(custom_id, "errored", error=f"batch {batch.status}: {reason}", retryable=False)

    @staticmethod
    def _outcome(line: dict[str, Any]) -> BatchOutcome:
        custom_id = line["custom_id"]
        response = line.get("response") or {}
        body = response.get("body") or {}
        error = line.get("error") or body.get("error")
        status_code = int(response.get("status_code") or 0)
        if error or status_code != 200:
            code = str((error or {}).get("code") or (error or {}).get("type") or status_code or "")
            message = str((error or {}).get("message") or "")
            if code == "batch_expired":
                return BatchOutcome(custom_id, "expired", error="expired before it was processed", retryable=True)
            if code == "batch_cancelled":
                return BatchOutcome(custom_id, "canceled", error="canceled", retryable=False)
            retryable = status_code == 429 or status_code >= 500
            return BatchOutcome(custom_id, "errored", error=f"{code}: {message}".strip(": "), retryable=retryable)
        usage = body.get("usage") or {}
        cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        reasoning = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        usage_dict = {
            "input_tokens": int(usage.get("prompt_tokens") or 0) - cached,
            "output_tokens": int(usage.get("completion_tokens") or 0),
            "cache_read_input_tokens": cached,
            "reasoning_tokens": reasoning,
        }
        choices = body.get("choices") or [{}]
        text = (choices[0].get("message") or {}).get("content") or ""
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return BatchOutcome(custom_id, "succeeded", data=data, usage=usage_dict)
        return BatchOutcome(custom_id, "errored", usage=usage_dict, error="no structured output in the reply", retryable=False)


class VertexAIBatchClient(BaseBatchClient):
    """Vertex AI batch inference for Gemini: JSONL in Cloud Storage in, JSONL in Cloud Storage out.

    Vertex takes no inline requests and no per-request id. Each batch gets its own
    folder under ``VERTEXAI_BATCH_URI``: ``input.jsonl`` (one ``request`` per line)
    and ``keys.json`` (the custom ids in the same order). Every output line echoes
    its request, so results are matched back by prompt text. Two requests of one
    batch share a prompt only when they are repeat votes of the same model on the
    same pair, and those are interchangeable.

    Not yet run against a live Vertex project; the request and output shapes follow
    Google's batch inference documentation.
    """

    provider = "vertexai"
    _ENDED = {"JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED", "JOB_STATE_FAILED",
              "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"}

    def __init__(self, client: Any = None, storage: Any = None) -> None:
        self._client = client
        self._storage = storage

    @property
    def client(self):
        if self._client is None:
            from careerbench_runner.llm.vertexai_client import vertexai_sdk_client

            self._client = vertexai_sdk_client()
        return self._client

    @property
    def storage(self):
        if self._storage is None:
            from google.cloud import storage

            from careerbench_runner.llm.vertexai_client import vertexai_credentials

            self._storage = storage.Client(project=settings.VERTEXAI_PROJECT_ID, credentials=vertexai_credentials())
        return self._storage

    @staticmethod
    def request_body(request: BatchRequest) -> dict[str, Any]:
        """The generateContent request for one line: the prompt plus the verdict schema as the response format."""
        from careerbench_runner.llm.vertexai_client import output_tokens

        return {
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": {
                "temperature": OpenAIBatchClient.TEMPERATURE,
                "maxOutputTokens": output_tokens(request.max_tokens),
                "responseMimeType": "application/json",
                "responseJsonSchema": request.schema.model_json_schema(),
            },
        }

    def submit(self, requests: Sequence[BatchRequest]) -> str:
        if not settings.VERTEXAI_BATCH_URI:
            raise ValueError("VERTEXAI_BATCH_URI is required for vertexai batch judging")
        folder = f"{settings.VERTEXAI_BATCH_URI.rstrip('/')}/{uuid.uuid4().hex}"
        self._write(f"{folder}/input.jsonl", "\n".join(json.dumps({"request": self.request_body(r)}) for r in requests))
        self._write(f"{folder}/keys.json", json.dumps([r.custom_id for r in requests]))
        job = self.client.batches.create(model=requests[0].model, src=f"{folder}/input.jsonl", config={"dest": f"{folder}/output"})
        logger.info("Submitted Vertex AI batch %s with %d requests", job.name, len(requests))
        return job.name

    def status(self, batch_id: str) -> BatchStatus:
        job = self.client.batches.get(name=batch_id)
        state = self._state(job)
        if state in self._ENDED:
            processing_status = "ended"
        elif state == "JOB_STATE_CANCELLING":
            processing_status = "canceling"
        else:
            processing_status = "in_progress"
        stats = job.completion_stats
        return BatchStatus(
            processing_status=processing_status,
            counts={"processing": int(getattr(stats, "incomplete_count", 0) or 0),
                    "succeeded": int(getattr(stats, "successful_count", 0) or 0),
                    "errored": int(getattr(stats, "failed_count", 0) or 0), "canceled": 0, "expired": 0},
        )

    def results(self, batch_id: str) -> Iterator[BatchOutcome]:
        """Every request of the batch, once: answered ones from the output files, the rest as failures."""
        job = self.client.batches.get(name=batch_id)
        input_uri = job.src.gcs_uri[0]
        folder = input_uri.rsplit("/", 1)[0]
        keys = json.loads(self._read(f"{folder}/keys.json"))
        pending: dict[str, list[str]] = {}
        for custom_id, raw in zip(keys, self._read(input_uri).splitlines(), strict=True):
            pending.setdefault(self._prompt(json.loads(raw)["request"]), []).append(custom_id)
        output_dir = getattr(job.output_info, "gcs_output_directory", None) or job.dest.gcs_uri
        for line in self._output_lines(output_dir):
            ids = pending.get(self._prompt(line.get("request") or {}))
            if not ids:
                logger.warning("Vertex AI batch %s returned a request it was not sent", batch_id)
                continue
            yield self._outcome(ids.pop(0), line)
        for ids in pending.values():
            for custom_id in ids:
                yield self._unanswered(custom_id, job)

    def cancel(self, batch_id: str) -> None:
        self.client.batches.cancel(name=batch_id)

    @staticmethod
    def _state(job: Any) -> str:
        state = getattr(job, "state", None)
        return str(getattr(state, "name", state) or "")

    @staticmethod
    def _prompt(request: dict[str, Any]) -> str:
        contents = request.get("contents") or [{}]
        return "".join(part.get("text", "") for part in contents[0].get("parts") or [])

    @staticmethod
    def _split(uri: str) -> tuple[str, str]:
        bucket, _, path = uri.removeprefix("gs://").partition("/")
        return bucket, path

    def _write(self, uri: str, text: str) -> None:
        bucket, path = self._split(uri)
        self.storage.bucket(bucket).blob(path).upload_from_string(text, content_type="application/jsonl")

    def _read(self, uri: str) -> str:
        bucket, path = self._split(uri)
        return self.storage.bucket(bucket).blob(path).download_as_text()

    def _output_lines(self, output_dir: str) -> Iterator[dict[str, Any]]:
        bucket, prefix = self._split(output_dir)
        for blob in self.storage.list_blobs(bucket, prefix=prefix.rstrip("/") + "/"):
            if blob.name.endswith(".jsonl"):
                for raw in blob.download_as_text().splitlines():
                    if raw.strip():
                        yield json.loads(raw)

    def _unanswered(self, custom_id: str, job: Any) -> BatchOutcome:
        state = self._state(job)
        if state == "JOB_STATE_EXPIRED":
            return BatchOutcome(custom_id, "expired", error="expired before it was processed", retryable=True)
        if state == "JOB_STATE_CANCELLED":
            return BatchOutcome(custom_id, "canceled", error="canceled", retryable=False)
        reason = str(getattr(job.error, "message", "") or "") if job.error else ""
        return BatchOutcome(custom_id, "errored", error=f"batch {state}: {reason or 'no result in the batch output'}", retryable=False)

    @staticmethod
    def _outcome(custom_id: str, line: dict[str, Any]) -> BatchOutcome:
        status = line.get("status")
        response = line.get("response") or {}
        if status or not response:
            message = status if isinstance(status, str) else json.dumps(status)
            retryable = not any(code in (message or "") for code in ("INVALID_ARGUMENT", "PERMISSION_DENIED", "NOT_FOUND"))
            return BatchOutcome(custom_id, "errored", error=message or "no response", retryable=retryable)
        usage = response.get("usageMetadata") or {}
        cached = int(usage.get("cachedContentTokenCount") or 0)
        usage_dict = {
            "input_tokens": int(usage.get("promptTokenCount") or 0) - cached,
            "output_tokens": int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0),
            "cache_read_input_tokens": cached,
        }
        candidates = response.get("candidates") or [{}]
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return BatchOutcome(custom_id, "succeeded", data=data, usage=usage_dict)
        return BatchOutcome(custom_id, "errored", usage=usage_dict, error="no structured output in the reply", retryable=False)


_CLIENTS: dict[str, type[BaseBatchClient]] = {
    AnthropicBatchClient.provider: AnthropicBatchClient,
    OpenAIBatchClient.provider: OpenAIBatchClient,
    VertexAIBatchClient.provider: VertexAIBatchClient,
}


def _configured(provider: str) -> bool:
    """Vertex AI batches need the provider enabled and a Cloud Storage location; without one its judges run synchronously."""
    return provider != VertexAIBatchClient.provider or (settings.VERTEXAI_JUDGES_ENABLED and bool(settings.VERTEXAI_BATCH_URI))


def batch_providers() -> tuple[str, ...]:
    """Providers with a batch client; a batch run's judges on any other run as Celery tasks."""
    return tuple(p for p in _CLIENTS if _configured(p))


def batch_client_for(provider: str) -> BaseBatchClient | None:
    """The batch client for a provider, or None when that provider runs synchronously only."""
    name = (provider or "").strip().lower()
    cls = _CLIENTS.get(name)
    return cls() if cls and _configured(name) else None
