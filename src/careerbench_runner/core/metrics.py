"""Queue, capacity and upstream rate-limit metrics for autoscaling and alarms.

Published by beat (``metrics.publish``) to CloudWatch when
``METRICS_CLOUDWATCH_ENABLED`` is on. Per queue: ``QueueDepth`` (messages waiting
in the Redis broker list) and ``ActiveWork`` (pending + in-progress rows in the
database, the admission gate's view). Worker autoscaling in infra/ targets
QueueDepth per running task; alarms fire on depth stuck high.

Other apps add their own datums by registering a *contributor*, a callable
``(environment) -> list[Metric]``, in ``AppConfig.ready()``; an interface that
provisions runtimes contributes how many are provisioning or ready, for example.

Upstream rate limits: ``RateLimitHits`` (429s received from Anthropic / OpenAI
since the last publish) and ``RateLimitWaitSeconds`` (time callers spent holding
because of them), per ``Provider`` + ``Model`` and summed per ``Environment`` for
the alarm. Counted by ``llm.ratelimit.RateLimitGuard`` as they happen.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from celery import shared_task
from django.conf import settings

from careerbench_runner.jobs import queues
from careerbench_runner.llm.ratelimit import RateLimitGuard

logger = logging.getLogger(__name__)

@dataclass
class Metric:
    name: str
    value: float
    dimensions: dict[str, str]
    unit: str = "Count"


MetricContributor = Callable[[str], list[Metric]]
"""``(environment) -> metrics``; registered by apps that have something to publish."""

_contributors: list[MetricContributor] = []


def register_contributor(contributor: MetricContributor) -> MetricContributor:
    """Add a contributor (idempotent). Usable as a decorator."""
    if contributor not in _contributors:
        _contributors.append(contributor)
    return contributor


def contributors() -> tuple[MetricContributor, ...]:
    return tuple(_contributors)


def broker_queue_depths(client=None) -> dict[str, int]:
    """Messages waiting per queue. Celery's Redis transport keeps one list per queue."""
    if client is None:
        from careerbench_runner.celery import app

        with app.connection_for_read() as connection:
            redis_client = connection.channel().client
            return {q: int(redis_client.llen(q)) for q in queues.known_queues()}
    return {q: int(client.llen(q)) for q in queues.known_queues()}


def collect_metrics(
    environment: str,
    broker_client=None,
    rate_limits: RateLimitGuard | None = None,
    extra: Iterable[MetricContributor] | None = None,
) -> list[Metric]:
    """Queue depths, active work, the registered contributors' datums and the 429 counters.

    ``extra`` replaces the registered contributors (tests); None means all of them.
    """
    from careerbench_runner.jobs.admission import AdmissionGate

    metrics: list[Metric] = []
    depths = broker_queue_depths(broker_client)
    gate = AdmissionGate()
    gated = queues.gated_queues()
    for queue, depth in depths.items():
        dims = {"Environment": environment, "Queue": queue}
        metrics.append(Metric("QueueDepth", depth, dims))
        if queue in gated:
            metrics.append(Metric("ActiveWork", gate.current_active_count(queue), dims))
    for contribute in contributors() if extra is None else extra:
        metrics.extend(contribute(environment))
    metrics.extend(rate_limit_metrics(environment, rate_limits or RateLimitGuard.shared()))
    return metrics


def rate_limit_metrics(environment: str, guard: RateLimitGuard) -> list[Metric]:
    """Drain the 429 counters into per-model datums plus one environment total.

    The total is always published, zero included, so the alarm's metric has a
    continuous line and a recovery is a datapoint rather than missing data.
    """
    metrics: list[Metric] = []
    total_hits = 0
    total_wait = 0.0
    for (provider, model), counts in sorted(guard.drain_counters().items()):
        dims = {"Environment": environment, "Provider": provider, "Model": model}
        metrics.append(Metric("RateLimitHits", counts.hits, dims))
        metrics.append(Metric("RateLimitWaitSeconds", counts.wait_seconds, dims, unit="Seconds"))
        total_hits += counts.hits
        total_wait += counts.wait_seconds
    dims = {"Environment": environment}
    metrics.append(Metric("RateLimitHits", total_hits, dims))
    metrics.append(Metric("RateLimitWaitSeconds", total_wait, dims, unit="Seconds"))
    return metrics


def publish_cloudwatch(metrics: list[Metric], namespace: str, client: Any = None) -> int:
    if client is None:
        import boto3

        client = boto3.client("cloudwatch", region_name=settings.METRICS_AWS_REGION or None)
    data = [
        {
            "MetricName": m.name,
            "Value": float(m.value),
            "Unit": m.unit,
            "Dimensions": [{"Name": k, "Value": v} for k, v in sorted(m.dimensions.items())],
        }
        for m in metrics
    ]
    # PutMetricData accepts at most 1000 datums per call; we are far below that.
    client.put_metric_data(Namespace=namespace, MetricData=data)
    return len(data)


@shared_task(name="metrics.publish")
def publish_metrics() -> int:
    if not settings.METRICS_CLOUDWATCH_ENABLED:
        return 0
    metrics = collect_metrics(settings.ENVIRONMENT_NAME)
    published = publish_cloudwatch(metrics, settings.METRICS_NAMESPACE)
    logger.debug("Published %d metrics to CloudWatch/%s", published, settings.METRICS_NAMESPACE)
    return published
