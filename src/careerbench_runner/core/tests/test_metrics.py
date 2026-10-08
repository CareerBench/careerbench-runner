"""Queue / capacity metrics collection and CloudWatch publishing."""
from __future__ import annotations

import uuid
from unittest.mock import Mock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings

from careerbench_runner.jobs import queues
from careerbench_runner.jobs.enums import TranscriptStatus
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.core.metrics import Metric, collect_metrics, contributors, publish_cloudwatch, publish_metrics, register_contributor
from careerbench_runner.jobs.models import SyntheticJob, Transcript
from careerbench_runner.content.models import Persona
from careerbench_runner.llm.tests.test_ratelimit import make_guard
from careerbench_runner.targets.models import Target


class FakeRedis:
    def __init__(self, depths: dict[str, int]) -> None:
        self.depths = depths

    def llen(self, key: str) -> int:
        return self.depths.get(key, 0)


class CollectMetricsTests(TestCase):
    def test_depth_active_work_and_contributors(self) -> None:
        persona = Persona.objects.create(user_persona="p", slug="p")
        target = Target.objects.create(name="t", interface="echo", status=TargetStatus.READY, url="http://x.test/")
        job = SyntheticJob.objects.create(name="j", target=target)
        for _ in range(3):
            Transcript.objects.create(parent_job=job, persona=persona, status=TranscriptStatus.IN_PROGRESS)

        def fake_contributor(environment: str) -> list[Metric]:
            return [Metric("ProvisionedTargets", 1, {"Environment": environment})]

        guard, _ = make_guard()
        metrics = collect_metrics(
            "sandbox", broker_client=FakeRedis({queues.GEN: 7, queues.EVAL: 1}), rate_limits=guard,
            extra=[fake_contributor],
        )
        by_key = {(m.name, m.dimensions.get("Queue")): m.value for m in metrics}

        self.assertEqual(by_key[("QueueDepth", queues.GEN)], 7)
        self.assertEqual(by_key[("QueueDepth", queues.EVAL)], 1)
        self.assertEqual(by_key[("QueueDepth", queues.DEFAULT)], 0)
        self.assertEqual(by_key[("ActiveWork", queues.GEN)], 3)
        self.assertEqual(by_key[("ActiveWork", queues.EVAL)], 0)
        self.assertNotIn(("ActiveWork", queues.DEFAULT), by_key)  # not a gated queue
        self.assertEqual(by_key[("ProvisionedTargets", None)], 1)
        self.assertTrue(all(m.dimensions["Environment"] == "sandbox" for m in metrics))

    def test_registering_a_contributor_is_idempotent(self) -> None:
        def fake(environment: str) -> list[Metric]:
            return []

        before = len(contributors())
        try:
            register_contributor(fake)
            register_contributor(fake)
            self.assertEqual(len(contributors()), before + 1)
        finally:
            from careerbench_runner.core import metrics as module

            module._contributors.remove(fake)

    def test_rate_limit_counters_become_per_model_datums_and_a_total(self) -> None:
        guard, clock = make_guard()
        guard.record_hit("anthropic", "claude-x", 4.0)
        guard.record_hit("openai", "gpt-x", 2.0)
        guard.record_hit("openai", "gpt-x", 2.0)
        async_to_sync(guard.wait)("openai", "gpt-x")

        metrics = collect_metrics("sandbox", broker_client=FakeRedis({}), rate_limits=guard)
        rl = {(m.name, m.dimensions.get("Provider"), m.dimensions.get("Model")): m for m in metrics if m.name.startswith("RateLimit")}

        self.assertEqual(rl[("RateLimitHits", "anthropic", "claude-x")].value, 1)
        self.assertEqual(rl[("RateLimitHits", "openai", "gpt-x")].value, 2)
        self.assertEqual(rl[("RateLimitWaitSeconds", "openai", "gpt-x")].value, 2.0)
        self.assertEqual(rl[("RateLimitWaitSeconds", "openai", "gpt-x")].unit, "Seconds")
        self.assertEqual(rl[("RateLimitHits", None, None)].value, 3)
        self.assertEqual(rl[("RateLimitWaitSeconds", None, None)].value, 2.0)

        again = collect_metrics("sandbox", broker_client=FakeRedis({}), rate_limits=guard)
        totals = [m for m in again if m.name == "RateLimitHits"]
        self.assertEqual([(m.dimensions, m.value) for m in totals], [({"Environment": "sandbox"}, 0)], "drained, zero still published")


class PublishTests(TestCase):
    def test_put_metric_data_payload(self) -> None:
        client = Mock()
        metrics = collect_metrics("sandbox", broker_client=FakeRedis({}), rate_limits=make_guard()[0])
        n = publish_cloudwatch(metrics, "CareerBench", client=client)
        kwargs = client.put_metric_data.call_args.kwargs
        self.assertEqual(kwargs["Namespace"], "CareerBench")
        self.assertEqual(len(kwargs["MetricData"]), n)
        first = kwargs["MetricData"][0]
        self.assertEqual(first["Unit"], "Count")
        self.assertIn({"Name": "Environment", "Value": "sandbox"}, first["Dimensions"])

    @override_settings(METRICS_CLOUDWATCH_ENABLED=False)
    def test_task_is_a_noop_when_disabled(self) -> None:
        with patch("careerbench_runner.core.metrics.collect_metrics") as collect:
            self.assertEqual(publish_metrics(), 0)
        collect.assert_not_called()

    @override_settings(METRICS_CLOUDWATCH_ENABLED=True, ENVIRONMENT_NAME="sandbox", METRICS_NAMESPACE="CB")
    def test_task_publishes_when_enabled(self) -> None:
        with patch("careerbench_runner.core.metrics.collect_metrics", return_value=[]) as collect, \
             patch("careerbench_runner.core.metrics.publish_cloudwatch", return_value=0) as publish:
            publish_metrics()
        collect.assert_called_once_with("sandbox")
        publish.assert_called_once_with([], "CB")
