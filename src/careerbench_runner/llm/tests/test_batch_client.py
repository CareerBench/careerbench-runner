"""The batch clients: request shape and result parsing, against fake SDKs."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

from django.test import SimpleTestCase, override_settings

from careerbench_runner.evals.schemas import JudgeVerdict
from careerbench_runner.llm.batch import (
    MAX_REQUESTS_PER_BATCH,
    AnthropicBatchClient,
    BatchRequest,
    OpenAIBatchClient,
    VertexAIBatchClient,
    anthropic_cache_groups,
    anthropic_cache_ttl,
    batch_client_for,
    batch_providers,
    chunk_requests,
)


def request(i: int = 1) -> BatchRequest:
    return BatchRequest(custom_id=f"judge-{i}", prompt=f"Judge this {i}", model="claude-sonnet-4-6", schema=JudgeVerdict)


def cached_request(name: str, rubric: str, effort: str | None = None) -> BatchRequest:
    return BatchRequest(
        custom_id=f"judge-{name}", prompt=f"{rubric}transcript {name}", model="claude-sonnet-4-6",
        schema=JudgeVerdict, effort=effort, cacheable_prefix_chars=len(rubric),
    )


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

    def test_without_a_cacheable_prefix_no_cache_hint_is_sent(self) -> None:
        sdk = Mock()
        sdk.messages.batches.create.return_value = SimpleNamespace(id="msgbatch_1")
        AnthropicBatchClient(client=sdk).submit([request(1), request(2), request(3)])
        sent = sdk.messages.batches.create.call_args.kwargs["requests"]
        self.assertEqual([r["params"]["messages"][0]["content"] for r in sent], ["Judge this 1", "Judge this 2", "Judge this 3"])

    def test_cache_ttl_follows_how_many_requests_share_the_prefix(self) -> None:
        sdk = Mock()
        sdk.messages.batches.create.return_value = SimpleNamespace(id="msgbatch_1")
        requests = (
            [cached_request("solo", "RUBRIC A\n\n")]
            + [cached_request(f"pair-{i}", "RUBRIC B\n\n") for i in range(2)]
            + [cached_request(f"many-{i}", "RUBRIC C\n\n") for i in range(3)]
        )
        AnthropicBatchClient(client=sdk).submit(requests)
        sent = {r["custom_id"]: r["params"]["messages"][0]["content"] for r in sdk.messages.batches.create.call_args.kwargs["requests"]}
        self.assertEqual(sent["judge-solo"], "RUBRIC A\n\ntranscript solo")
        self.assertEqual(sent["judge-pair-0"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(sent["judge-many-2"][0]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        blocks = sent["judge-many-2"]
        self.assertEqual(blocks[0]["text"] + blocks[1]["text"], "RUBRIC C\n\ntranscript many-2")
        self.assertNotIn("cache_control", blocks[1])

    def test_anthropic_cache_ttl_rule(self) -> None:
        self.assertEqual([anthropic_cache_ttl(n) for n in (1, 2, 3, 5000)], [None, "5m", "1h", "1h"])

    def test_effort_splits_cache_groups(self) -> None:
        requests = [cached_request("a", "RUBRIC\n\n"), cached_request("b", "RUBRIC\n\n", effort="high")]
        self.assertEqual(sorted(anthropic_cache_groups(requests).values()), [1, 1])

    def test_chunking_respects_the_count_limit_and_keeps_order(self) -> None:
        requests = [request(i) for i in range(MAX_REQUESTS_PER_BATCH + 3)]
        chunks = chunk_requests(requests)
        self.assertEqual([len(c) for c in chunks], [MAX_REQUESTS_PER_BATCH, 3])
        self.assertEqual(chunks[1][0].custom_id, f"judge-{MAX_REQUESTS_PER_BATCH}")
        self.assertEqual(chunk_requests([]), [])

    def test_factory_knows_anthropic_and_openai(self) -> None:
        self.assertIsInstance(batch_client_for("Anthropic"), AnthropicBatchClient)
        self.assertIsInstance(batch_client_for("openai"), OpenAIBatchClient)
        self.assertIsNone(batch_client_for("openrouter"))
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
        self.assertEqual(
            ok.usage,
            {
                "input_tokens": 300,
                "output_tokens": 40,
                "cache_read_input_tokens": 50,
                "reasoning_tokens": 0,
                "cache_write_5m_tokens": 0,
                "cache_write_1h_tokens": 0,
            },
        )
        self.assertEqual((by_id["judge-2"].kind, by_id["judge-2"].retryable), ("errored", False))
        self.assertIn("max_tokens too large", by_id["judge-2"].error)
        self.assertEqual((by_id["judge-3"].kind, by_id["judge-3"].retryable), ("errored", True))
        self.assertEqual((by_id["judge-4"].kind, by_id["judge-4"].retryable), ("expired", True))
        self.assertEqual((by_id["judge-5"].kind, by_id["judge-5"].retryable), ("canceled", False))
        self.assertEqual((by_id["judge-6"].kind, by_id["judge-6"].retryable), ("errored", False))
        self.assertIn("no structured output", by_id["judge-6"].error)
        self.assertEqual((by_id["judge-7"].kind, by_id["judge-7"].retryable), ("errored", False))

    def test_cache_writes_are_read_by_ttl(self) -> None:
        message = SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps({"passed": True, "reasoning": "fine"}))],
            usage=SimpleNamespace(
                input_tokens=1200, output_tokens=40, cache_read_input_tokens=0, cache_creation_input_tokens=3000,
                cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=3000),
            ),
        )
        item = SimpleNamespace(custom_id="judge-1", result=SimpleNamespace(type="succeeded", message=message))
        self.sdk.messages.batches.results.return_value = iter([item])
        [outcome] = list(self.client.results("msgbatch_1"))
        self.assertEqual(outcome.usage["cache_write_1h_tokens"], 3000)
        self.assertEqual(outcome.usage["cache_write_5m_tokens"], 0)
        self.assertEqual(outcome.usage["input_tokens"], 1200)

    def test_cancel_forwards_to_the_sdk(self) -> None:
        self.client.cancel("msgbatch_1")
        self.sdk.messages.batches.cancel.assert_called_once_with("msgbatch_1")


def openai_request(i: int = 1, effort: str | None = None) -> BatchRequest:
    return BatchRequest(custom_id=f"judge-{i}", prompt=f"Judge this {i}", model="gpt-6.1-sol", schema=JudgeVerdict, effort=effort)


def openai_line(custom_id: str, *, status_code: int = 200, content: str | None = None, error: dict | None = None,
                prompt_tokens: int = 100, completion_tokens: int = 20, cached: int = 0, reasoning_tokens: int = 0) -> str:
    body: dict = {}
    if status_code == 200:
        body = {
            "choices": [{"message": {"content": content}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "prompt_tokens_details": {"cached_tokens": cached},
                "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
            },
        }
    elif error:
        body = {"error": error}
    return json.dumps({"custom_id": custom_id, "response": {"status_code": status_code, "body": body}, "error": None})


def openai_batch(status: str = "completed", **files) -> SimpleNamespace:
    return SimpleNamespace(
        status=status, input_file_id="file-in", output_file_id=files.get("output"), error_file_id=files.get("error"),
        errors=files.get("errors"),
        request_counts=SimpleNamespace(total=files.get("total", 0), completed=files.get("completed", 0), failed=files.get("failed", 0)),
    )


class OpenAIRequestShapeTests(SimpleTestCase):
    def test_body_carries_the_schema_and_a_temperature_without_effort(self) -> None:
        body = OpenAIBatchClient.request_body(openai_request())
        self.assertEqual(body["model"], "gpt-6.1-sol")
        self.assertEqual(body["messages"], [{"role": "user", "content": "Judge this 1"}])
        self.assertEqual(body["response_format"]["type"], "json_schema")
        schema = body["response_format"]["json_schema"]["schema"]
        self.assertEqual(set(schema["properties"]), {"passed", "reasoning"})
        self.assertEqual(body["max_completion_tokens"], 2000)
        self.assertEqual(body["temperature"], 0.1)
        self.assertNotIn("reasoning_effort", body)
        self.assertNotIn("max_tokens", body)

    def test_a_reasoning_judge_gets_reasoning_effort_and_no_temperature(self) -> None:
        body = OpenAIBatchClient.request_body(openai_request(effort="medium"))
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertNotIn("temperature", body)
        self.assertNotIn("reasoning_effort", OpenAIBatchClient.request_body(openai_request(effort="none")))

    def test_a_cacheable_prefix_adds_a_prompt_cache_key(self) -> None:
        def body_for(transcript: str) -> dict:
            req = BatchRequest(
                custom_id="judge-1", prompt=f"RUBRIC\n\n{transcript}", model="gpt-6.1-sol",
                schema=JudgeVerdict, cacheable_prefix_chars=len("RUBRIC\n\n"),
            )
            return OpenAIBatchClient.request_body(req)

        first = body_for("one transcript")
        self.assertEqual(first["messages"], [{"role": "user", "content": "RUBRIC\n\none transcript"}])
        self.assertTrue(first["prompt_cache_key"])
        self.assertEqual(first["prompt_cache_key"], body_for("another transcript")["prompt_cache_key"])
        self.assertNotIn("prompt_cache_retention", first)
        self.assertNotIn("prompt_cache_key", OpenAIBatchClient.request_body(openai_request()))
        with self.settings(OPENAI_PROMPT_CACHE_RETENTION="24h"):
            self.assertEqual(body_for("x")["prompt_cache_retention"], "24h")

    def test_submit_uploads_one_jsonl_line_per_request_and_creates_a_batch(self) -> None:
        sdk = Mock()
        sdk.files.create.return_value = SimpleNamespace(id="file-in")
        sdk.batches.create.return_value = SimpleNamespace(id="batch_1")
        client = OpenAIBatchClient(client=sdk)
        self.assertEqual(client.submit([openai_request(1), openai_request(2)]), "batch_1")
        name, payload = sdk.files.create.call_args.kwargs["file"]
        self.assertEqual(sdk.files.create.call_args.kwargs["purpose"], "batch")
        lines = [json.loads(line) for line in payload.decode().splitlines()]
        self.assertEqual([line["custom_id"] for line in lines], ["judge-1", "judge-2"])
        self.assertEqual({line["url"] for line in lines}, {"/v1/chat/completions"})
        self.assertEqual(lines[0]["body"]["model"], "gpt-6.1-sol")
        sdk.batches.create.assert_called_once_with(
            input_file_id="file-in", endpoint="/v1/chat/completions", completion_window="24h"
        )


class OpenAIResultParsingTests(SimpleTestCase):
    def setUp(self) -> None:
        self.sdk = Mock()
        self.client = OpenAIBatchClient(client=self.sdk)

    def files(self, contents: dict[str, list[str]]) -> None:
        self.sdk.files.content.side_effect = lambda file_id: SimpleNamespace(text="\n".join(contents.get(file_id, [])))

    def inputs(self, *ids: str) -> list[str]:
        return [json.dumps({"custom_id": i, "method": "POST", "url": "/v1/chat/completions", "body": {}}) for i in ids]

    def test_status_maps_openai_states_and_counts(self) -> None:
        for openai_status, expected in [("validating", "in_progress"), ("in_progress", "in_progress"),
                                        ("finalizing", "in_progress"), ("cancelling", "canceling"),
                                        ("completed", "ended"), ("failed", "ended"), ("expired", "ended"),
                                        ("cancelled", "ended")]:
            self.sdk.batches.retrieve.return_value = openai_batch(openai_status, total=5, completed=3, failed=1)
            status = self.client.status("batch_1")
            self.assertEqual(status.processing_status, expected, openai_status)
        self.assertEqual(status.counts, {"processing": 1, "succeeded": 3, "errored": 1, "canceled": 0, "expired": 0})

    def test_results_are_parsed_by_kind(self) -> None:
        self.sdk.batches.retrieve.return_value = openai_batch(output="file-out", error="file-err")
        self.files({
            "file-out": [
                openai_line(
                    "judge-1",
                    content=json.dumps({"passed": True, "reasoning": "fine"}),
                    prompt_tokens=300,
                    completion_tokens=40,
                    cached=50,
                    reasoning_tokens=12,
                ),
                openai_line("judge-2", content="not json"),
            ],
            "file-err": [
                openai_line("judge-3", status_code=400, error={"code": "invalid_request_error", "message": "temperature unsupported"}),
                openai_line("judge-4", status_code=500, error={"code": "server_error", "message": "boom"}),
                openai_line("judge-5", status_code=429, error={"code": "rate_limit_exceeded", "message": "slow down"}),
                json.dumps({"custom_id": "judge-6", "response": None, "error": {"code": "batch_expired", "message": "expired"}}),
            ],
            "file-in": self.inputs("judge-1", "judge-2", "judge-3", "judge-4", "judge-5", "judge-6"),
        })
        by_id = {o.custom_id: o for o in self.client.results("batch_1")}
        self.assertEqual(len(by_id), 6)
        ok = by_id["judge-1"]
        self.assertEqual((ok.kind, ok.data), ("succeeded", {"passed": True, "reasoning": "fine"}))
        self.assertEqual(
            ok.usage,
            {"input_tokens": 250, "output_tokens": 40, "cache_read_input_tokens": 50, "reasoning_tokens": 12},
        )
        self.assertEqual((by_id["judge-2"].kind, by_id["judge-2"].retryable), ("errored", False))
        self.assertIn("no structured output", by_id["judge-2"].error)
        self.assertEqual((by_id["judge-3"].kind, by_id["judge-3"].retryable), ("errored", False))
        self.assertIn("temperature unsupported", by_id["judge-3"].error)
        self.assertEqual((by_id["judge-4"].kind, by_id["judge-4"].retryable), ("errored", True))
        self.assertEqual((by_id["judge-5"].kind, by_id["judge-5"].retryable), ("errored", True))
        self.assertEqual((by_id["judge-6"].kind, by_id["judge-6"].retryable), ("expired", True))

    def test_requests_a_failed_batch_never_answered_come_back_as_errors(self) -> None:
        errors = SimpleNamespace(data=[SimpleNamespace(message="Model not available for batch")])
        self.sdk.batches.retrieve.return_value = openai_batch("failed", errors=errors)
        self.files({"file-in": self.inputs("judge-1", "judge-2")})
        outcomes = list(self.client.results("batch_1"))
        self.assertEqual([o.custom_id for o in outcomes], ["judge-1", "judge-2"])
        self.assertEqual({(o.kind, o.retryable) for o in outcomes}, {("errored", False)})
        self.assertIn("Model not available for batch", outcomes[0].error)

    def test_unanswered_requests_of_an_expired_batch_are_retryable(self) -> None:
        self.sdk.batches.retrieve.return_value = openai_batch("expired", output="file-out")
        self.files({
            "file-out": [openai_line("judge-1", content=json.dumps({"passed": False, "reasoning": "no"}))],
            "file-in": self.inputs("judge-1", "judge-2"),
        })
        by_id = {o.custom_id: o for o in self.client.results("batch_1")}
        self.assertEqual(by_id["judge-1"].kind, "succeeded")
        self.assertEqual((by_id["judge-2"].kind, by_id["judge-2"].retryable), ("expired", True))

    def test_cancel_forwards_to_the_sdk(self) -> None:
        self.client.cancel("batch_1")
        self.sdk.batches.cancel.assert_called_once_with("batch_1")


class FakeStorage:
    """Cloud Storage as a dict of gs:// URIs to text."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = dict(files or {})

    def bucket(self, name: str):
        storage = self

        class Blob:
            def __init__(self, path: str) -> None:
                self.uri = f"gs://{name}/{path}"
                self.name = path

            def upload_from_string(self, text: str, content_type: str = "") -> None:
                storage.files[self.uri] = text

            def download_as_text(self) -> str:
                return storage.files[self.uri]

        return SimpleNamespace(blob=Blob)

    def list_blobs(self, bucket: str, prefix: str):
        return [self.bucket(bucket).blob(uri.removeprefix(f"gs://{bucket}/"))
                for uri in sorted(self.files) if uri.startswith(f"gs://{bucket}/{prefix}")]


def vertex_request(i: int = 1) -> BatchRequest:
    return BatchRequest(custom_id=f"judge-{i}", prompt=f"Judge this {i}", model="gemini-2.5-pro", schema=JudgeVerdict)


def vertex_line(prompt: str, *, data: dict | None = None, text: str | None = None, status: str = "",
                prompt_tokens: int = 100, output_tokens: int = 20, thoughts: int = 0, cached: int = 0) -> str:
    response: dict = {}
    if not status:
        reply = text if text is not None else json.dumps(data)
        response = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "thinking...", "thought": True}, {"text": reply}]}}],
            "usageMetadata": {"promptTokenCount": prompt_tokens, "candidatesTokenCount": output_tokens,
                              "thoughtsTokenCount": thoughts, "cachedContentTokenCount": cached},
        }
    request = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    return json.dumps({"status": status, "processed_time": "2026-11-17T00:00:00Z", "request": request, "response": response})


def vertex_job(state: str = "JOB_STATE_SUCCEEDED", folder: str = "gs://judging/runs/abc", error: str = "", **stats) -> SimpleNamespace:
    return SimpleNamespace(
        name="projects/p/locations/l/batchPredictionJobs/1", state=SimpleNamespace(name=state),
        src=SimpleNamespace(gcs_uri=[f"{folder}/input.jsonl"]), dest=SimpleNamespace(gcs_uri=f"{folder}/output"),
        output_info=SimpleNamespace(gcs_output_directory=f"{folder}/output/prediction-model-1"),
        error=SimpleNamespace(message=error) if error else None,
        completion_stats=SimpleNamespace(successful_count=stats.get("ok", 0), failed_count=stats.get("failed", 0),
                                         incomplete_count=stats.get("incomplete", 0)),
    )


class VertexAIBatchClientTests(SimpleTestCase):
    def setUp(self) -> None:
        self.sdk = Mock()
        self.storage = FakeStorage()
        self.client = VertexAIBatchClient(client=self.sdk, storage=self.storage)

    def sent(self, *requests: BatchRequest, folder: str = "gs://judging/runs/abc") -> None:
        """What submit() leaves in the bucket for these requests."""
        self.storage.files[f"{folder}/input.jsonl"] = "\n".join(json.dumps({"request": VertexAIBatchClient.request_body(r)}) for r in requests)
        self.storage.files[f"{folder}/keys.json"] = json.dumps([r.custom_id for r in requests])

    def output(self, *lines: str, folder: str = "gs://judging/runs/abc") -> None:
        self.storage.files[f"{folder}/output/prediction-model-1/predictions.jsonl"] = "\n".join(lines)

    @override_settings(VERTEXAI_JUDGES_ENABLED=True)
    def test_only_a_configured_location_makes_vertexai_a_batch_provider(self) -> None:
        with override_settings(VERTEXAI_BATCH_URI=""):
            self.assertIsNone(batch_client_for("vertexai"))
            self.assertNotIn("vertexai", batch_providers())
        with override_settings(VERTEXAI_BATCH_URI="gs://judging/runs"):
            self.assertIsInstance(batch_client_for("VertexAI"), VertexAIBatchClient)
            self.assertIn("vertexai", batch_providers())
        with override_settings(VERTEXAI_BATCH_URI="gs://judging/runs", VERTEXAI_JUDGES_ENABLED=False):
            self.assertIsNone(batch_client_for("vertexai"))

    def test_body_carries_the_prompt_and_the_verdict_schema(self) -> None:
        body = VertexAIBatchClient.request_body(vertex_request())
        self.assertEqual(body["contents"], [{"role": "user", "parts": [{"text": "Judge this 1"}]}])
        config = body["generationConfig"]
        self.assertEqual(config["responseMimeType"], "application/json")
        self.assertEqual(config["responseJsonSchema"], JudgeVerdict.model_json_schema())
        self.assertEqual(config["temperature"], OpenAIBatchClient.TEMPERATURE)

    @override_settings(VERTEXAI_BATCH_URI="gs://judging/runs/")
    def test_submit_writes_the_input_and_keys_and_creates_a_job(self) -> None:
        self.sdk.batches.create.return_value = SimpleNamespace(name="projects/p/locations/l/batchPredictionJobs/7")
        batch_id = self.client.submit([vertex_request(1), vertex_request(2)])
        self.assertEqual(batch_id, "projects/p/locations/l/batchPredictionJobs/7")
        kwargs = self.sdk.batches.create.call_args.kwargs
        folder = kwargs["src"].removesuffix("/input.jsonl")
        self.assertTrue(folder.startswith("gs://judging/runs/") and "//" not in folder.removeprefix("gs://"))
        self.assertEqual((kwargs["model"], kwargs["config"]), ("gemini-2.5-pro", {"dest": f"{folder}/output"}))
        lines = [json.loads(line) for line in self.storage.files[kwargs["src"]].splitlines()]
        self.assertEqual([line["request"]["contents"][0]["parts"][0]["text"] for line in lines], ["Judge this 1", "Judge this 2"])
        self.assertEqual(json.loads(self.storage.files[f"{folder}/keys.json"]), ["judge-1", "judge-2"])

    @override_settings(VERTEXAI_BATCH_URI="")
    def test_submit_without_a_location_fails(self) -> None:
        with self.assertRaisesMessage(ValueError, "VERTEXAI_BATCH_URI"):
            self.client.submit([vertex_request()])

    def test_status_maps_job_states_and_counts(self) -> None:
        for state, expected in [("JOB_STATE_QUEUED", "in_progress"), ("JOB_STATE_PENDING", "in_progress"),
                                ("JOB_STATE_RUNNING", "in_progress"), ("JOB_STATE_CANCELLING", "canceling"),
                                ("JOB_STATE_SUCCEEDED", "ended"), ("JOB_STATE_PARTIALLY_SUCCEEDED", "ended"),
                                ("JOB_STATE_FAILED", "ended"), ("JOB_STATE_CANCELLED", "ended"), ("JOB_STATE_EXPIRED", "ended")]:
            self.sdk.batches.get.return_value = vertex_job(state, ok=3, failed=1, incomplete=1)
            self.assertEqual(self.client.status("job").processing_status, expected, state)
        self.assertEqual(self.client.status("job").counts,
                         {"processing": 1, "succeeded": 3, "errored": 1, "canceled": 0, "expired": 0})

    def test_results_are_matched_back_by_prompt_and_parsed(self) -> None:
        self.sdk.batches.get.return_value = vertex_job()
        self.sent(vertex_request(1), vertex_request(2), vertex_request(3), vertex_request(4))
        self.output(
            vertex_line("Judge this 3", status="RESOURCE_EXHAUSTED: try later"),
            vertex_line("Judge this 1", data={"passed": True, "reasoning": "fine"}, prompt_tokens=300, output_tokens=40, thoughts=60, cached=50),
            vertex_line("Judge this 4", status="INVALID_ARGUMENT: bad schema"),
            vertex_line("Judge this 2", text="not json"),
        )
        by_id = {o.custom_id: o for o in self.client.results("job")}
        self.assertEqual(len(by_id), 4)
        ok = by_id["judge-1"]
        self.assertEqual((ok.kind, ok.data), ("succeeded", {"passed": True, "reasoning": "fine"}))
        self.assertEqual(ok.usage, {"input_tokens": 250, "output_tokens": 100, "cache_read_input_tokens": 50})
        self.assertEqual((by_id["judge-2"].kind, by_id["judge-2"].retryable), ("errored", False))
        self.assertEqual((by_id["judge-3"].kind, by_id["judge-3"].retryable), ("errored", True))
        self.assertEqual((by_id["judge-4"].kind, by_id["judge-4"].retryable), ("errored", False))

    def test_repeat_votes_with_one_prompt_each_get_one_result(self) -> None:
        self.sdk.batches.get.return_value = vertex_job()
        votes = [BatchRequest(custom_id=f"judge-{i}", prompt="Same pair", model="gemini-2.5-pro", schema=JudgeVerdict) for i in (1, 2)]
        self.sent(*votes)
        self.output(vertex_line("Same pair", data={"passed": True, "reasoning": "a"}),
                    vertex_line("Same pair", data={"passed": False, "reasoning": "b"}))
        outcomes = list(self.client.results("job"))
        self.assertEqual(sorted(o.custom_id for o in outcomes), ["judge-1", "judge-2"])
        self.assertEqual({o.kind for o in outcomes}, {"succeeded"})

    def test_unanswered_requests_follow_the_job_state(self) -> None:
        for state, kind, retryable in [("JOB_STATE_EXPIRED", "expired", True), ("JOB_STATE_CANCELLED", "canceled", False),
                                       ("JOB_STATE_FAILED", "errored", False)]:
            self.sdk.batches.get.return_value = vertex_job(state, error="quota")
            self.sent(vertex_request(1), vertex_request(2))
            self.output(vertex_line("Judge this 1", data={"passed": True, "reasoning": "ok"}))
            by_id = {o.custom_id: o for o in self.client.results("job")}
            self.assertEqual(by_id["judge-1"].kind, "succeeded", state)
            self.assertEqual((by_id["judge-2"].kind, by_id["judge-2"].retryable), (kind, retryable), state)

    def test_cancel_forwards_to_the_sdk(self) -> None:
        self.client.cancel("job")
        self.sdk.batches.cancel.assert_called_once_with(name="job")
