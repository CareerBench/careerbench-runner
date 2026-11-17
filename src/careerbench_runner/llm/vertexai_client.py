"""Gemini on Vertex AI for judge calls (google-genai, structured output as a JSON schema)."""
from __future__ import annotations

import asyncio
import json
from typing import Any, TypeVar

from django.conf import settings
from pydantic import BaseModel

from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.llm.base import BaseLLMClient
from careerbench_runner.llm.errors import VertexAIError
from careerbench_runner.llm.ratelimit import RateLimitGuard
from careerbench_runner.llm.retry import log_persona_retry, persona_backoff_seconds

T = TypeVar("T", bound=BaseModel)

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


def vertexai_credentials():
    """The service account in ``VERTEXAI_CREDENTIALS_JSON``, or None for Application Default Credentials."""
    raw = settings.VERTEXAI_CREDENTIALS_JSON
    if not raw:
        return None
    from google.oauth2 import service_account

    return service_account.Credentials.from_service_account_info(json.loads(raw), scopes=SCOPES)


def vertexai_sdk_client():
    """A google-genai client on Vertex AI for ``VERTEXAI_PROJECT_ID`` / ``VERTEXAI_LOCATION``."""
    if not settings.VERTEXAI_PROJECT_ID:
        raise ValueError("VERTEXAI_PROJECT_ID is required")
    from google import genai

    return genai.Client(
        vertexai=True,
        project=settings.VERTEXAI_PROJECT_ID,
        location=settings.VERTEXAI_LOCATION,
        credentials=vertexai_credentials(),
    )


def output_tokens(max_tokens: int) -> int:
    """Gemini 2.5 and later think by default and the thinking counts toward the output ceiling."""
    return max(max_tokens, THINKING_MAX_TOKENS)


class VertexAIClient(BaseLLMClient):
    """Client for Gemini models on Vertex AI.

    The judge's effort is not sent: the models think at their own default, and
    the output ceiling leaves room for it.
    """

    provider = "vertexai"

    def __init__(
        self,
        sdk_client: Any = None,
        max_retries: int | None = None,
        rate_limits: RateLimitGuard | None = None,
    ) -> None:
        super().__init__(rate_limits)
        self._client = sdk_client or vertexai_sdk_client()
        self.max_retries = max_retries if max_retries is not None else settings.PERSONA_MAX_RETRIES

    async def aclose(self) -> None:
        await self._client.aio.aclose()

    async def _generate(self, operation: str, prompt: str, model: str, config: dict[str, Any]) -> str:
        """The reply text, retried like the other clients; an empty or cut-off reply counts as a failure."""
        last_error: Exception | None = None
        max_attempts = max(1, self.max_retries)
        for attempt in range(1, max_attempts + 1):
            await self._before_attempt(model)
            try:
                response = await self._client.aio.models.generate_content(model=model, contents=prompt, config=config)
                candidates = response.candidates or []
                finish = str(getattr(candidates[0], "finish_reason", "") or "") if candidates else ""
                text = (response.text or "").strip()
                if finish.endswith("MAX_TOKENS"):
                    problem = "reply cut off at max_output_tokens"
                elif not text:
                    problem = "empty response"
                else:
                    return text
                last_error = VertexAIError(problem)
                if attempt < max_attempts:
                    delay = persona_backoff_seconds(attempt)
                    log_persona_retry(operation, attempt, max_attempts, delay, last_error)
                    await asyncio.sleep(delay)
            except Exception as e:
                last_error = VertexAIError(str(e))
                if attempt >= max_attempts:
                    break
                await self._backoff(operation, model, attempt, max_attempts, e)
        raise last_error or VertexAIError(f"{operation} failed after retries")

    async def generate_completion(
        self,
        prompt: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 500,
    ) -> str:
        config = {"temperature": temperature, "max_output_tokens": output_tokens(max_tokens)}
        return await self._generate("generate_completion", prompt, model, config)

    async def generate_structured(
        self,
        prompt: str,
        model: str,
        response_model: type[T],
        temperature: float = 0.1,
        max_tokens: int = 2000,
    ) -> T:
        config = {
            "temperature": temperature,
            "max_output_tokens": output_tokens(max_tokens),
            "response_mime_type": "application/json",
            "response_json_schema": response_model.model_json_schema(),
        }
        text = await self._generate("generate_structured", prompt, model, config)
        try:
            return response_model.model_validate_json(text)
        except ValueError as e:
            raise VertexAIError(f"reply did not match {response_model.__name__}: {e}") from e
