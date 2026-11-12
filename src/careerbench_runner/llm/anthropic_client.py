"""Anthropic Messages API client (native structured outputs for structured)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, TypeVar

from anthropic import AsyncAnthropic, transform_schema
from django.conf import settings
from pydantic import BaseModel

from careerbench_runner.llm.errors import AnthropicError, ToolLoopError
from careerbench_runner.llm.base import BaseLLMClient
from careerbench_runner.llm.ratelimit import RateLimitGuard
from careerbench_runner.llm.retry import log_persona_retry, persona_backoff_seconds

logger = logging.getLogger(__name__)

THINKING_MAX_TOKENS = 16_000

MCP_CONNECTOR_BETA = "mcp-client-2025-11-20"
# One request may run several tool calls on Anthropic's side before it answers.
TOOL_REQUEST_TIMEOUT_S = 600.0
TOOL_RESULT_MAX_CHARS = 4000

T = TypeVar("T", bound=BaseModel)


def mcp_request(servers: list[dict[str, Any]]) -> dict[str, Any]:
    """``mcp_servers`` and one allow-listing ``mcp_toolset`` per server, for the MCP connector.

    ``servers`` come from ``evals.tool_servers.bind``: ``{name, url, authorization_token?, allow}``.
    """
    mcp_servers = []
    toolsets = []
    for server in servers:
        definition = {"type": "url", "name": server["name"], "url": server["url"]}
        if server.get("authorization_token"):
            definition["authorization_token"] = server["authorization_token"]
        mcp_servers.append(definition)
        toolsets.append(
            {
                "type": "mcp_toolset",
                "mcp_server_name": server["name"],
                "default_config": {"enabled": False},
                "configs": {tool: {"enabled": True} for tool in server["allow"]},
            }
        )
    return {"mcp_servers": mcp_servers, "tools": toolsets}


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(getattr(item, "text", str(item)) for item in content or [])


def final_text(content: list[Any]) -> str:
    """The last non-empty text block: the answer after any tool calls."""
    for block in reversed(content):
        if getattr(block, "type", None) == "text" and (getattr(block, "text", "") or "").strip():
            return block.text
    return ""


def final_parsed_output(content: list[Any]) -> Any:
    """The last text block's structured output.

    A model that calls tools can write a text block before its calls and another after;
    the SDK's ``parsed_output`` returns the first, the answer is the last.
    """
    for block in reversed(content):
        if getattr(block, "type", None) == "text" and getattr(block, "parsed_output", None) is not None:
            return block.parsed_output
    return None


def tool_call_log(blocks: list[Any], max_chars: int | None = TOOL_RESULT_MAX_CHARS) -> list[dict[str, Any]]:
    """Each MCP tool call paired with its result, in call order; results are cut to ``max_chars`` (None: whole)."""
    results = {block.tool_use_id: block for block in blocks if getattr(block, "type", None) == "mcp_tool_result"}
    calls = []
    for block in blocks:
        if getattr(block, "type", None) != "mcp_tool_use":
            continue
        result = results.get(block.id)
        calls.append(
            {
                "server": block.server_name,
                "tool": block.name,
                "input": block.input,
                "result": (_result_text(result.content)[:max_chars] if max_chars else _result_text(result.content)) if result else "",
                "is_error": result is None or bool(result.is_error),
            }
        )
    return calls


def add_usage(totals: dict[str, int], usage: Any) -> None:
    """Add one response's tokens to ``totals``: input (cache reads and writes included) and output."""
    if usage is None:
        return
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    written = getattr(usage, "cache_creation_input_tokens", 0) or 0
    totals["input_tokens"] = totals.get("input_tokens", 0) + (getattr(usage, "input_tokens", 0) or 0) + read + written
    totals["output_tokens"] = totals.get("output_tokens", 0) + (getattr(usage, "output_tokens", 0) or 0)


class AnthropicClient(BaseLLMClient):
    """Client for Anthropic Messages API with adaptive thinking support."""

    provider = "anthropic"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        thinking_type: str | None = None,
        thinking_effort: str | None = None,
        timeout: float = 120.0,
        max_retries: int | None = None,
        rate_limits: RateLimitGuard | None = None,
    ) -> None:
        super().__init__(rate_limits)
        self.api_key = api_key or settings.ANTHROPIC_API_KEY
        self.base_url = (base_url or settings.ANTHROPIC_BASE_URL).rstrip("/")
        self.thinking_type = thinking_type or getattr(
            settings, "ANTHROPIC_THINKING_TYPE", "disabled"
        )
        self.thinking_effort = thinking_effort or getattr(
            settings, "ANTHROPIC_THINKING_EFFORT", "high"
        )
        self.timeout = timeout
        self.max_retries = (
            max_retries if max_retries is not None else settings.PERSONA_MAX_RETRIES
        )
        if not self.api_key:
            raise ValueError("ANTHROPIC_API_KEY is required")

        self._client = AsyncAnthropic(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout,
            max_retries=0,
        )

    @property
    def _thinking_enabled(self) -> bool:
        return self.thinking_type in ("adaptive", "enabled")

    def _thinking_kwargs(
        self,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        """Build Anthropic create() kwargs for thinking vs plain completion.

        ``temperature`` is accepted for interface symmetry with the OpenAI client
        but never forwarded: ``anthropic>=1.0`` removed the ``temperature``
        parameter from ``messages.create()`` (Claude 4.6+ sampling is controlled
        by ``thinking`` / ``output_config``), and passing it raises ``TypeError``.
        """
        kwargs: dict[str, Any] = {
            "max_tokens": THINKING_MAX_TOKENS if self._thinking_enabled else max_tokens,
        }
        if self._thinking_enabled:
            thinking: dict[str, Any] = {"type": self.thinking_type}
            if self.thinking_type == "enabled":
                thinking["budget_tokens"] = max(1024, max_tokens)
            kwargs["thinking"] = thinking
            if self.thinking_type == "adaptive":
                kwargs["output_config"] = {"effort": self.thinking_effort}
        return kwargs

    async def aclose(self) -> None:
        await self._client.close()

    async def generate_completion(
        self,
        prompt: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 500,
    ) -> str:
        """
        Generate a completion via the Anthropic Messages API.

        When thinking is enabled (adaptive or manual), temperature is omitted
        (incompatible with thinking) and max_tokens is raised to accommodate
        thinking + response tokens.

        Args:
            prompt: Full prompt text.
            model: Anthropic model identifier (e.g. claude-sonnet-4-6).
            temperature: Sampling temperature (ignored when thinking is active).
            max_tokens: Max response tokens (used as-is without thinking,
                        or as budget_tokens floor with manual thinking).

        Returns:
            Stripped response text content (thinking blocks are excluded).

        Raises:
            AnthropicError: On failure after retries, including a reply that is
                still empty or cut off at ``max_tokens`` on the last attempt.
        """
        last_error: Exception | None = None
        create_kwargs = self._thinking_kwargs(temperature, max_tokens)
        max_attempts = max(1, self.max_retries)

        for attempt in range(1, max_attempts + 1):
            await self._before_attempt(model)
            try:
                response = await self._client.messages.create(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    **create_kwargs,
                )
                text_parts = [
                    block.text
                    for block in response.content
                    if getattr(block, "type", None) == "text"
                    and getattr(block, "text", None)
                ]
                content = " ".join(text_parts).strip()
                if response.stop_reason == "max_tokens":
                    problem = "reply cut off at max_tokens"
                elif not content:
                    problem = "empty response"
                else:
                    return content
                if attempt < max_attempts:
                    delay = persona_backoff_seconds(attempt)
                    log_persona_retry(
                        "generate_completion",
                        attempt,
                        max_attempts,
                        delay,
                        AnthropicError(problem),
                    )
                    await asyncio.sleep(delay)
                    continue
                raise AnthropicError(f"{problem} after retries")
            except AnthropicError:
                raise
            except Exception as e:
                last_error = AnthropicError(str(e))
                if attempt >= max_attempts:
                    break
                await self._backoff("generate_completion", model, attempt, max_attempts, e)

        raise last_error or AnthropicError("Failed after retries")

    async def generate_structured(
        self,
        prompt: str,
        model: str,
        response_model: type[T],
        temperature: float = 0.1,
        max_tokens: int = 2000,
    ) -> T:
        """Generate structured output via the Messages API's JSON schema output format.

        Not a forced tool call: newer models (Claude Opus 5.5) reject ``tool_choice``
        ``tool`` and ``any``. ``temperature`` is ignored (see ``_thinking_kwargs``).
        """
        last_error: Exception | None = None
        create_kwargs = self._thinking_kwargs(temperature, max_tokens)
        max_attempts = max(1, self.max_retries)
        for attempt in range(1, max_attempts + 1):
            await self._before_attempt(model)
            try:
                response = await self._client.messages.parse(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    output_format=response_model,
                    **create_kwargs,
                )
                if response.parsed_output is None:
                    raise AnthropicError("no structured output in the reply")
                return response.parsed_output
            except Exception as e:
                last_error = AnthropicError(str(e))
                if attempt >= max_attempts:
                    break
                await self._backoff("generate_structured", model, attempt, max_attempts, e)
        raise last_error or AnthropicError("Structured generation failed after retries")

    async def generate_structured_with_tools(
        self,
        prompt: str,
        model: str,
        response_model: type[T],
        servers: list[dict[str, Any]],
        max_tokens: int = 2000,
    ) -> tuple[T, list[dict[str, Any]]]:
        """Structured output from a model that may call MCP tools first, through Anthropic's MCP connector.

        Anthropic runs the tool calls; a long tool loop comes back as ``pause_turn`` and is
        resumed up to ``JUDGE_TOOL_MAX_CONTINUATIONS`` times. Returns the parsed output and
        the tool calls (``tool_call_log``). Raises ``ToolLoopError`` carrying the calls made
        so far when the loop never answers.
        """
        response, calls = await self._tool_loop(prompt, model, servers, max_tokens, response_model=response_model)
        parsed = final_parsed_output(response.content)
        if parsed is None:
            raise ToolLoopError(f"no structured output in the reply (stop_reason={response.stop_reason})", calls)
        return parsed, calls

    async def generate_json_with_tools(
        self,
        prompt: str,
        model: str,
        schema: dict[str, Any],
        servers: list[dict[str, Any]],
        max_tokens: int = 2000,
        *,
        result_max_chars: int | None = TOOL_RESULT_MAX_CHARS,
        usage: dict[str, int] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """JSON matching ``schema`` (a JSON Schema such as an eval's output.schema.json), with the same tool loop.

        ``servers`` may be empty: the prompt then calls no tools. The schema goes through the
        SDK's ``transform_schema`` (objects closed, unsupported keywords moved into descriptions).
        ``result_max_chars=None`` keeps every tool result whole; ``usage``, when given, is
        increased by each request's input and output tokens.
        """
        response, calls = await self._tool_loop(
            prompt, model, servers, max_tokens, json_schema=schema, result_max_chars=result_max_chars, usage=usage
        )
        text = final_text(response.content)
        try:
            return json.loads(text), calls
        except json.JSONDecodeError as exc:
            raise ToolLoopError(f"the reply is not JSON (stop_reason={response.stop_reason})", calls) from exc

    async def _tool_loop(
        self,
        prompt: str,
        model: str,
        servers: list[dict[str, Any]],
        max_tokens: int,
        *,
        response_model: type[BaseModel] | None = None,
        json_schema: dict[str, Any] | None = None,
        result_max_chars: int | None = TOOL_RESULT_MAX_CHARS,
        usage: dict[str, int] | None = None,
    ) -> tuple[Any, list[dict[str, Any]]]:
        """Request, and resume while the API pauses the tool loop; returns the last reply and every tool call."""
        create_kwargs = self._thinking_kwargs(0.0, max_tokens)
        if servers:
            create_kwargs.update(mcp_request(servers))
            create_kwargs["betas"] = [MCP_CONNECTOR_BETA]
        if json_schema is not None:
            output_format = {"type": "json_schema", "schema": transform_schema(json_schema)}
            create_kwargs["output_config"] = {**create_kwargs.get("output_config", {}), "format": output_format}
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        blocks: list[Any] = []
        continuations = settings.JUDGE_TOOL_MAX_CONTINUATIONS
        for _request in range(continuations + 1):
            response = await self._request_with_tools(model, messages, response_model, create_kwargs, blocks)
            blocks.extend(response.content)
            if usage is not None:
                add_usage(usage, getattr(response, "usage", None))
            if response.stop_reason != "pause_turn":
                return response, tool_call_log(blocks, result_max_chars)
            # The API resumes a paused tool loop from the partial turn; no extra user message.
            messages = [*messages, {"role": "assistant", "content": response.content}]
        raise ToolLoopError(f"tool loop still paused after {continuations} continuations", tool_call_log(blocks))

    async def _request_with_tools(
        self,
        model: str,
        messages: list[dict[str, Any]],
        response_model: type[BaseModel] | None,
        create_kwargs: dict[str, Any],
        blocks: list[Any],
    ) -> Any:
        """One connector request, retried like ``generate_structured``; ``blocks`` only feeds the error's call log."""
        max_attempts = max(1, self.max_retries)
        client = self._client.with_options(timeout=TOOL_REQUEST_TIMEOUT_S)
        for attempt in range(1, max_attempts + 1):
            await self._before_attempt(model)
            try:
                if response_model is not None:
                    return await client.beta.messages.parse(
                        model=model, messages=messages, output_format=response_model, **create_kwargs
                    )
                return await client.beta.messages.create(model=model, messages=messages, **create_kwargs)
            except Exception as exc:
                if attempt >= max_attempts:
                    raise ToolLoopError(str(exc), tool_call_log(blocks)) from exc
                await self._backoff("generate_with_tools", model, attempt, max_attempts, exc)
        raise AssertionError("unreachable")
