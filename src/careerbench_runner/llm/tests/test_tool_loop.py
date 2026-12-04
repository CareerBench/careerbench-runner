"""The MCP connector tool loop behind llm steps: the request, resuming a paused loop, the call log."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from careerbench_runner.llm.anthropic_client import MCP_CONNECTOR_BETA, AnthropicClient, add_usage
from careerbench_runner.llm.errors import ToolLoopError

SCHEMA = {"type": "object", "properties": {"passed": {"type": "boolean"}}, "required": ["passed"]}


def tool_use(block_id: str, name: str, query: str) -> SimpleNamespace:
    return SimpleNamespace(type="mcp_tool_use", id=block_id, name=name, server_name="occupation_reference", input={"query": query})


def tool_result(block_id: str, text: str, is_error: bool = False) -> SimpleNamespace:
    return SimpleNamespace(type="mcp_tool_result", tool_use_id=block_id, content=[SimpleNamespace(text=text)], is_error=is_error)


def text(value: dict) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=json.dumps(value))


def reply(content: list, stop_reason: str, answer: dict | None = None) -> SimpleNamespace:
    """A reply whose last block is a JSON text block when ``answer`` is given."""
    if answer is not None:
        content = [*content, text(answer)]
    return SimpleNamespace(content=content, stop_reason=stop_reason)


@override_settings(JUDGE_TOOL_MAX_CONTINUATIONS=2, ANTHROPIC_API_KEY="k", PERSONA_MAX_RETRIES=1)
class ToolLoopTests(SimpleTestCase):
    def client_replying(self, *replies) -> tuple[AnthropicClient, AsyncMock]:
        client = AnthropicClient(thinking_type="adaptive", thinking_effort="medium", rate_limits=MagicMock(wait=AsyncMock()))
        create = AsyncMock(side_effect=list(replies))
        sdk = MagicMock()
        sdk.with_options.return_value.beta.messages.create = create
        client._client = sdk
        return client, create

    def servers(self) -> list[dict]:
        return [{"name": "occupation_reference", "url": "https://mcp.example.org/", "authorization_token": "secret", "allow": ["find_occupation"]}]

    def generate(self, client: AnthropicClient, servers: list[dict] | None = None):
        return async_to_sync(client.generate_json_with_tools)("p", "claude-x", SCHEMA, self.servers() if servers is None else servers)

    def test_the_request_names_the_server_and_allows_only_its_listed_tools(self) -> None:
        client, create = self.client_replying(reply([], "end_turn", {"passed": True}))
        self.assertEqual(self.generate(client), ({"passed": True}, []))
        kwargs = create.await_args.kwargs
        self.assertEqual(kwargs["betas"], [MCP_CONNECTOR_BETA])
        self.assertEqual(
            kwargs["mcp_servers"],
            [{"type": "url", "name": "occupation_reference", "url": "https://mcp.example.org/", "authorization_token": "secret"}],
        )
        self.assertEqual(
            kwargs["tools"],
            [{"type": "mcp_toolset", "mcp_server_name": "occupation_reference", "default_config": {"enabled": False}, "configs": {"find_occupation": {"enabled": True}}}],
        )
        self.assertEqual(kwargs["output_config"]["effort"], "medium")
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")

    def test_no_servers_means_no_connector(self) -> None:
        client, create = self.client_replying(reply([], "end_turn", {"passed": False}))
        self.assertEqual(self.generate(client, servers=[]), ({"passed": False}, []))
        kwargs = create.await_args.kwargs
        self.assertNotIn("betas", kwargs)
        self.assertNotIn("mcp_servers", kwargs)

    def test_a_paused_tool_loop_is_resumed_and_every_call_is_logged(self) -> None:
        first = [tool_use("t1", "find_occupation", "biologist"), tool_result("t1", "OC-05")]
        second = [tool_use("t2", "related_occupations", "OC-05"), tool_result("t2", "x" * 5000)]
        client, create = self.client_replying(reply(first, "pause_turn"), reply(second, "end_turn", {"passed": False}))
        output, calls = self.generate(client)
        self.assertEqual(output, {"passed": False})
        resumed = create.await_args_list[1].kwargs["messages"]  # the first reply carries no answer yet
        self.assertEqual(resumed, [{"role": "user", "content": "p"}, {"role": "assistant", "content": first}])
        self.assertEqual([c["tool"] for c in calls], ["find_occupation", "related_occupations"])
        self.assertEqual(calls[0], {"server": "occupation_reference", "tool": "find_occupation", "input": {"query": "biologist"}, "result": "OC-05", "is_error": False})
        self.assertEqual(len(calls[1]["result"]), 4000)

    def test_a_loop_that_never_answers_fails_with_its_calls(self) -> None:
        paused = reply([tool_use("t1", "find_occupation", "biologist"), tool_result("t1", "OC-05")], "pause_turn")
        client, create = self.client_replying(paused, paused, paused)
        with self.assertRaises(ToolLoopError) as ctx:
            self.generate(client)
        self.assertEqual(create.await_count, 3)
        self.assertEqual(len(ctx.exception.tool_calls), 3)

    def test_the_answer_after_the_tool_calls_wins_over_a_text_block_before_them(self) -> None:
        blocks = [text({"passed": False}), tool_use("t1", "find_occupation", "receptionist"), tool_result("t1", "OC-17")]
        client, _create = self.client_replying(reply(blocks, "end_turn", {"passed": True}))
        output, calls = self.generate(client)
        self.assertEqual(output, {"passed": True})
        self.assertEqual(len(calls), 1)

    def test_a_reply_without_json_fails_with_its_calls(self) -> None:
        client, _create = self.client_replying(reply([tool_use("t1", "find_occupation", "x"), tool_result("t1", "boom", True)], "refusal"))
        with self.assertRaises(ToolLoopError) as ctx:
            self.generate(client)
        self.assertIn("refusal", str(ctx.exception))
        self.assertTrue(ctx.exception.tool_calls[0]["is_error"])


@override_settings(JUDGE_TOOL_MAX_CONTINUATIONS=2, ANTHROPIC_API_KEY="k", PERSONA_MAX_RETRIES=5)
class McpAuthFailFastTests(SimpleTestCase):
    def client_failing(self, exc: Exception) -> tuple[AnthropicClient, AsyncMock]:
        client = AnthropicClient(thinking_type="adaptive", thinking_effort="medium", rate_limits=MagicMock(wait=AsyncMock()))
        create = AsyncMock(side_effect=exc)
        sdk = MagicMock()
        sdk.with_options.return_value.beta.messages.create = create
        client._client = sdk
        return client, create

    def servers(self) -> list[dict]:
        return [{"name": "career_pathways", "url": "https://mcp.example.org/", "authorization_token": "bad", "allow": ["lookup"]}]

    def test_mcp_auth_errors_are_not_retried(self) -> None:
        message = (
            "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
            "\"message\": \"mcp_servers[0] 'career_pathways': Authentication error while communicating "
            "with MCP server. Please check your API key.\"}}"
        )
        err = type("APIError", (Exception,), {"status_code": 400})(message)
        client, create = self.client_failing(err)
        with self.assertRaises(ToolLoopError) as ctx:
            async_to_sync(client.generate_json_with_tools)("p", "claude-x", SCHEMA, self.servers())
        self.assertEqual(create.await_count, 1)
        self.assertIn("career_pathways", str(ctx.exception))
        self.assertIn("Explorer → Settings", str(ctx.exception))

    def test_rate_limits_are_still_retried(self) -> None:
        limited = type("RateLimitError", (Exception,), {"status_code": 429})("rate limited")
        # is_rate_limit_error keys off the class name.
        limited.__class__.__name__ = "RateLimitError"
        ok = reply([], "end_turn", {"passed": True})
        client = AnthropicClient(
            thinking_type="adaptive",
            thinking_effort="medium",
            rate_limits=MagicMock(wait=AsyncMock(), record_hit=MagicMock(return_value=False)),
        )
        create = AsyncMock(side_effect=[limited, ok])
        sdk = MagicMock()
        sdk.with_options.return_value.beta.messages.create = create
        client._client = sdk
        with patch("careerbench_runner.llm.base.asyncio.sleep", new=AsyncMock()):
            output, _calls = async_to_sync(client.generate_json_with_tools)("p", "claude-x", SCHEMA, self.servers())
        self.assertEqual(output, {"passed": True})
        self.assertEqual(create.await_count, 2)


class AddUsageTests(SimpleTestCase):
    def test_cache_reads_and_writes_are_kept_apart_from_the_input(self) -> None:
        totals: dict[str, int] = {}
        add_usage(totals, SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0))
        self.assertEqual(totals, {"input_tokens": 10, "output_tokens": 5})
        add_usage(totals, SimpleNamespace(input_tokens=20, output_tokens=7, cache_read_input_tokens=300, cache_creation_input_tokens=40))
        self.assertEqual(
            totals,
            {"input_tokens": 30, "output_tokens": 12, "cache_read_input_tokens": 300, "cache_write_5m_tokens": 40},
        )
