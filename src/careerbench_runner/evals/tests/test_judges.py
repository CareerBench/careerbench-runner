"""Expanding judge configs into judge calls, and turning a pair's votes into one verdict."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from careerbench_runner.evals.judges import (
    JUDGE_SOURCE_CONFIGURED,
    JUDGE_SOURCE_OVERRIDE,
    describe_slots,
    judge_from_model,
    resolve_eval_judges,
    slots_for,
    slots_from_judge_config,
)
from careerbench_runner.evals.reporting import BucketCounts, add_pair

OPUS = "anthropic/claude-opus-4-6"


class JudgeFromModelTests(SimpleTestCase):
    def test_direct_providers_are_split_from_the_model_name(self) -> None:
        self.assertEqual(
            judge_from_model(OPUS, None),
            {"provider": "anthropic", "model_identifier": "claude-opus-4-6"},
        )

    @override_settings(VERTEXAI_JUDGES_ENABLED=True)
    def test_vertexai_is_called_directly(self) -> None:
        self.assertEqual(
            judge_from_model("vertexai/gemini-2.5-pro", None),
            {"provider": "vertexai", "model_identifier": "gemini-2.5-pro"},
        )

    @override_settings(VERTEXAI_JUDGES_ENABLED=False)
    def test_vertexai_is_rejected_while_disabled(self) -> None:
        with self.assertRaisesMessage(ValueError, "disabled"):
            judge_from_model("vertexai/gemini-2.5-pro", None)

    def test_other_vendors_go_through_openrouter(self) -> None:
        self.assertEqual(
            judge_from_model("google/gemini-2.5-pro", "medium"),
            {"provider": "openrouter", "model_identifier": "google/gemini-2.5-pro", "effort": "medium"},
        )

    def test_effort_maps_to_the_nearest_level_the_clients_accept(self) -> None:
        self.assertEqual(judge_from_model(OPUS, "xhigh")["effort"], "high")
        self.assertEqual(judge_from_model(OPUS, "minimal")["effort"], "low")


class SlotsFromJudgeConfigTests(SimpleTestCase):
    def test_single_is_one_slot(self) -> None:
        slots = slots_from_judge_config({"type": "single", "model": OPUS})
        self.assertEqual(slots, [{"provider": "anthropic", "model_identifier": "claude-opus-4-6", "vote_index": 0}])

    def test_majority_vote_repeats_one_model_with_numbered_votes(self) -> None:
        slots = slots_from_judge_config({"type": "majority_vote", "model": OPUS, "votes": 3, "effort": "high"})
        vote_indexes = [slot["vote_index"] for slot in slots]
        self.assertEqual(vote_indexes, [0, 1, 2])
        self.assertTrue(all(slot["effort"] == "high" for slot in slots))
        self.assertEqual(describe_slots(slots, {"type": "majority_vote"}), "Majority vote of 3 · claude-opus-4-6 (high)")

    def test_panel_is_one_slot_per_member(self) -> None:
        config = {
            "type": "panel",
            "judges": [{"model": OPUS}, {"model": "openai/gpt-5"}, {"model": "google/gemini-2.5-pro"}],
        }
        slots = slots_from_judge_config(config)
        providers = [slot["provider"] for slot in slots]
        self.assertEqual(providers, ["anthropic", "openai", "openrouter"])
        self.assertEqual(describe_slots(slots, config), "Panel of 3")

    def test_an_unknown_type_is_rejected(self) -> None:
        with self.assertRaisesMessage(ValueError, "Unknown judge_config type"):
            slots_from_judge_config({"type": "tournament", "model": OPUS})


class ResolveEvalJudgesTests(SimpleTestCase):
    def setUp(self) -> None:
        self.configured = SimpleNamespace(content_id=uuid.uuid4(), judge_config={"type": "single", "model": OPUS})
        self.unconfigured = SimpleNamespace(content_id=uuid.uuid4(), judge_config=None)

    def test_configured_runs_use_each_evals_own_judge(self) -> None:
        resolved = resolve_eval_judges([self.configured, self.unconfigured], JUDGE_SOURCE_CONFIGURED)
        self.assertEqual(list(resolved), [str(self.configured.content_id)])

    def test_override_runs_ignore_eval_judge_configs(self) -> None:
        self.assertEqual(resolve_eval_judges([self.configured], JUDGE_SOURCE_OVERRIDE), {})

    def test_evals_without_their_own_judge_fall_back_to_the_run_panel(self) -> None:
        panel = [
            {"provider": "anthropic", "model_identifier": "claude-opus-4-6"},
            {"provider": "anthropic", "model_identifier": "claude-opus-4-6"},
        ]
        run = SimpleNamespace(eval_judges={}, judges=panel)
        slots = slots_for(run, self.unconfigured)
        self.assertEqual([slot["vote_index"] for slot in slots], [0, 1])


def votes(rows: int, passed: int = 0, failed: int = 0, not_applicable: int = 0, pending: int = 0) -> dict:
    return {
        "vote_rows": rows,
        "vote_pending": pending,
        "vote_completed": rows - pending,
        "vote_pass": passed,
        "vote_fail": failed,
        "vote_not_applicable": not_applicable,
    }


class MajorityVerdictTests(SimpleTestCase):
    def verdict(self, pair_votes: dict) -> BucketCounts:
        buckets = BucketCounts()
        add_pair(buckets, pair_votes)
        return buckets

    def test_more_passes_than_fails_is_a_pass(self) -> None:
        buckets = self.verdict(votes(3, passed=2, failed=1))
        self.assertEqual((buckets.passed, buckets.failed), (1, 0))

    def test_a_tie_is_a_fail(self) -> None:
        buckets = self.verdict(votes(2, passed=1, failed=1))
        self.assertEqual((buckets.passed, buckets.failed), (0, 1))

    def test_a_pair_waiting_on_any_vote_is_pending(self) -> None:
        buckets = self.verdict(votes(3, passed=2, pending=1))
        self.assertEqual((buckets.tasks_pending, buckets.passed), (1, 0))

    def test_every_row_not_applicable_is_not_applicable(self) -> None:
        buckets = self.verdict(votes(1, not_applicable=1))
        self.assertEqual((buckets.not_applicable, buckets.judged), (1, 0))

    def test_no_valid_vote_is_an_error(self) -> None:
        buckets = self.verdict(votes(3))
        self.assertEqual((buckets.errors, buckets.judged), (1, 0))
