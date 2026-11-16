"""The compare page decides a conversation's verdict by majority vote, like the run's pass rate."""
from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase

from careerbench_runner.evals.reporting import BucketCounts, add_pair
from careerbench_runner.explorer.queries import _reduce_results_status
from careerbench_runner.jobs.enums import EvalResultStatus

VOTE = {
    "pass": dict(applicable=True, passed=True, error=False),
    "fail": dict(applicable=True, passed=False, error=False),
    "error": dict(applicable=True, passed=None, error=True),
    "na": dict(applicable=False, passed=None, error=False),
}


# A vote the judge has not answered yet: the row keeps its defaults until the verdict lands.
WAITING = {
    "pending": EvalResultStatus.PENDING,
    "in_progress": EvalResultStatus.IN_PROGRESS,
}


def rows(*votes: str) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(status=WAITING[vote], applicable=True, passed=None, error=False)
        if vote in WAITING
        else SimpleNamespace(status=EvalResultStatus.COMPLETED, **VOTE[vote])
        for vote in votes
    ]


def run_page_verdict(*votes: str) -> str:
    buckets = BucketCounts()
    add_pair(buckets, {
        "vote_rows": len(votes),
        "vote_pending": sum(vote in WAITING for vote in votes),
        "vote_completed": sum(vote not in WAITING for vote in votes),
        "vote_pass": votes.count("pass"),
        "vote_fail": votes.count("fail"),
        "vote_not_applicable": votes.count("na"),
    })
    if buckets.tasks_pending:
        return "pending"
    for field, verdict in (("not_applicable", "na"), ("errors", "error"), ("passed", "pass"), ("failed", "fail")):
        if getattr(buckets, field):
            return verdict
    raise AssertionError("add_pair counted nothing")


class CompareVerdictTests(SimpleTestCase):
    CASES = {
        ("pass", "pass", "fail"): "pass",
        ("pass", "fail", "fail"): "fail",
        ("pass", "pass", "pass"): "pass",
        ("fail", "fail", "error"): "fail",
        ("pass", "pass", "error"): "pass",
        ("pass", "fail"): "fail",
        ("error", "error", "error"): "error",
        ("na",): "na",
        ("pass",): "pass",
        ("fail",): "fail",
        ("error",): "error",
        # Not done is not a fail: a pair waits while any of its votes does, as the run page counts it.
        ("pending",): "pending",
        ("in_progress",): "pending",
        ("pass", "pass", "pending"): "pending",
        ("fail", "fail", "in_progress"): "pending",
        ("na", "pending"): "pending",
    }

    def test_a_split_panel_is_decided_by_majority(self) -> None:
        for votes, expected in self.CASES.items():
            with self.subTest(votes=votes):
                self.assertEqual(_reduce_results_status(rows(*votes)), expected)

    def test_the_compare_page_agrees_with_the_run_page(self) -> None:
        for votes in self.CASES:
            with self.subTest(votes=votes):
                self.assertEqual(_reduce_results_status(rows(*votes)), run_page_verdict(*votes))
