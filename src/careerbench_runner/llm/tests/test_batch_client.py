"""The Anthropic batch client: request shape and result parsing, against a fake SDK."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

from django.test import SimpleTestCase

from careerbench_runner.evals.schemas import JudgeVerdict
from careerbench_runner.llm.batch import (
    MAX_REQUESTS_PER_BATCH,
    AnthropicBatchClient,
    BatchRequest,
    batch_client_for,
    chunk_requests,
)


def request(i: int = 1) -> BatchRequest:
    return BatchRequest(custom_id=f"judge-{i}", prompt=f"Judge this {i}", model="claude-sonnet-4-6", schema=JudgeVerdict)


def succeeded(custom_id: str, data: dict, *, in_tokens=100, out_tokens=20, cached=0):
    message = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="hmm"),
                                       SimpleNamespace(type="text", text=json.dumps(data))],
                              usage=SimpleNamespace(input_tokens=in_tokens, output_tokens=out_tokens, cache_read_input_tokens=cached))
    return SimpleNamespace(custom_id=custom_id, result=SimpleNamespace(type="succeeded", message=message))


def errored(custom_id: str, etype: str, msg: str = "boom"):
    return SimpleNamespace(custom_id=custom_id, result=SimpleNamespace(type="errored", error=SimpleNamespace(error=SimpleNamespace(type=etype, message=msg))))


class RequestShapeTests(SimpleTestCase):
    def test_params_carry_the_verdict_schema_as_the_output_format(self) -> None:
        params = AnthropicBatchClient.request_params(request())
        self.assertEqual(params["model"], "claude-sonnet-4-6")
        self.assertEqual(params["messages"], [{"role": "user", "content": "Judge this 1"}])
        self.assertNotIn("tools", params)
        self.assertNotIn("tool_choice", params)
        output_format = params["output_config"]["format"]
        self.assertEqual(output_format["type"], "json_schema")
        schema = output_format["schema"]
        self.assertEqual(set(schema["required"]), {"passed", "reasoning"})
        self.assertEqual(schema["properties"]["passed"]["type"], "boolean")
        self.assertIs(schema["additionalProperties"], False)
        self.assertNotIn("minLength", schema["properties"]["reasoning"])
        self.assertNotIn("effort", params["output_config"])
        self.assertNotIn("thinking", params)

    def test_params_carry_adaptive_thinking_when_effort_is_set(self) -> None:
        req = BatchRequest(
            custom_id="judge-1", prompt="Judge this 1", model="claude-sonnet-4-6",
            schema=JudgeVerdict, effort="low",
        )
        params = AnthropicBatchClient.request_params(req)
        self.assertEqual(params["thinking"], {"type": "adaptive"})
        self.assertEqual(params["output_config"]["effort"], "low")
        self.assertEqual(params["output_config"]["format"]["type"], "json_schema")

    def test_submit_sends_custom_ids_and_returns_the_batch_id(self) -> None:
        sdk = Mock()
        sdk.messages.batches.create.return_value = SimpleNamespace(id="msgbatch_1")
        client = AnthropicBatchClient(client=sdk)
        self.assertEqual(client.submit([request(1), request(2)]), "msgbatch_1")
        sent = sdk.messages.batches.create.call_args.kwargs["requests"]
        self.assertEqual([r["custom_id"] for r in sent], ["judge-1", "judge-2"])
        self.assertEqual(sent[0]["params"]["max_tokens"], 2000)

    def test_chunking_respects_the_count_limit_and_keeps_order(self) -> None:
        requests = [request(i) for i in range(MAX_REQUESTS_PER_BATCH + 3)]
        chunks = chunk_requests(requests)
        self.assertEqual([len(c) for c in chunks], [MAX_REQUESTS_PER_BATCH, 3])
        self.assertEqual(chunks[1][0].custom_id, f"judge-{MAX_REQUESTS_PER_BATCH}")
        self.assertEqual(chunk_requests([]), [])

    def test_factory_knows_anthropic_only(self) -> None:
        self.assertIsInstance(batch_client_for("Anthropic"), AnthropicBatchClient)
        self.assertIsNone(batch_client_for("openai"))
        self.assertIsNone(batch_client_for(""))


class ResultParsingTests(SimpleTestCase):
    def setUp(self) -> None:
        self.sdk = Mock()
        self.client = AnthropicBatchClient(client=self.sdk)

    def test_status_maps_processing_state_and_counts(self) -> None:
        self.sdk.messages.batches.retrieve.return_value = SimpleNamespace(
            processing_status="ended",
            request_counts=SimpleNamespace(processing=0, succeeded=3, errored=1, canceled=0, expired=0),
        )
        status = self.client.status("msgbatch_1")
        self.assertTrue(status.ended)
        self.assertEqual(status.counts["succeeded"], 3)
        self.assertEqual(status.counts["errored"], 1)

    def test_results_are_parsed_by_kind(self) -> None:
        self.sdk.messages.batches.results.return_value = iter([
            succeeded("judge-1", {"passed": True, "reasoning": "fine"}, in_tokens=300, out_tokens=40, cached=50),
            errored("judge-2", "invalid_request_error", "max_tokens too large"),
            errored("judge-3", "overloaded_error"),
            SimpleNamespace(custom_id="judge-4", result=SimpleNamespace(type="expired")),
            SimpleNamespace(custom_id="judge-5", result=SimpleNamespace(type="canceled")),
            SimpleNamespace(custom_id="judge-6", result=SimpleNamespace(type="succeeded", message=SimpleNamespace(content=[SimpleNamespace(type="text", text="not json")], usage=None))),
            SimpleNamespace(custom_id="judge-7", result=SimpleNamespace(type="succeeded", message=SimpleNamespace(content=[SimpleNamespace(type="text", text='["a list"]')], usage=None))),
        ])
        by_id = {o.custom_id: o for o in self.client.results("msgbatch_1")}
        ok = by_id["judge-1"]
        self.assertEqual((ok.kind, ok.data), ("succeeded", {"passed": True, "reasoning": "fine"}))
        self.assertEqual(ok.usage, {"input_tokens": 300, "output_tokens": 40, "cache_read_input_tokens": 50})
        self.assertEqual((by_id["judge-2"].kind, by_id["judge-2"].retryable), ("errored", False))
        self.assertIn("max_tokens too large", by_id["judge-2"].error)
        self.assertEqual((by_id["judge-3"].kind, by_id["judge-3"].retryable), ("errored", True))
        self.assertEqual((by_id["judge-4"].kind, by_id["judge-4"].retryable), ("expired", True))
        self.assertEqual((by_id["judge-5"].kind, by_id["judge-5"].retryable), ("canceled", False))
        self.assertEqual((by_id["judge-6"].kind, by_id["judge-6"].retryable), ("errored", False))
        self.assertIn("no structured output", by_id["judge-6"].error)
        self.assertEqual((by_id["judge-7"].kind, by_id["judge-7"].retryable), ("errored", False))

    def test_cancel_forwards_to_the_sdk(self) -> None:
        self.client.cancel("msgbatch_1")
        self.sdk.messages.batches.cancel.assert_called_once_with("msgbatch_1")
