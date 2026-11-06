"""Seeded persona × goal sampling and the max-turns cap on a job's conversations."""
from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from careerbench_runner.jobs.models import SyntheticJob
from careerbench_runner.jobs.services import choose_pairs

PERSONAS = ["p1", "p2", "p3", "p4"]
GOALS = ["g1", "g2", "g3", "g4", "g5"]


def submission(sample_size: int | None = None, seed: int | None = None, max_turns: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(sample_size=sample_size, seed=seed, max_turns=max_turns)


class ChoosePairsTests(SimpleTestCase):
    def test_without_a_sample_every_pair_runs_and_no_spec_is_stored(self) -> None:
        pairs, spec = choose_pairs(PERSONAS, GOALS, submission())
        self.assertEqual(len(pairs), 20)
        self.assertEqual(pairs[0], ("p1", "g1"))
        self.assertIsNone(spec)

    def test_the_same_seed_picks_the_same_pairs(self) -> None:
        first, first_spec = choose_pairs(PERSONAS, GOALS, submission(sample_size=6, seed=20261103))
        second, _second_spec = choose_pairs(PERSONAS, GOALS, submission(sample_size=6, seed=20261103))
        self.assertEqual(first, second)
        self.assertEqual(first_spec, {"sample_size": 6, "seed": 20261103, "pairs_available": 20})

    def test_a_different_seed_picks_different_pairs(self) -> None:
        first, _first_spec = choose_pairs(PERSONAS, GOALS, submission(sample_size=6, seed=1))
        second, _second_spec = choose_pairs(PERSONAS, GOALS, submission(sample_size=6, seed=2))
        self.assertNotEqual(first, second)

    def test_a_missing_seed_is_drawn_and_recorded(self) -> None:
        pairs, spec = choose_pairs(PERSONAS, GOALS, submission(sample_size=3))
        self.assertEqual(len(pairs), 3)
        self.assertIsInstance(spec["seed"], int)
        replay, _replay_spec = choose_pairs(PERSONAS, GOALS, submission(sample_size=3, seed=spec["seed"]))
        self.assertEqual(replay, pairs)

    def test_a_sample_larger_than_the_pairs_is_rejected(self) -> None:
        with self.assertRaisesMessage(ValueError, "larger than the 20 persona × goal pairs"):
            choose_pairs(PERSONAS, GOALS, submission(sample_size=21, seed=1))

    def test_max_turns_is_recorded_without_sampling(self) -> None:
        pairs, spec = choose_pairs(PERSONAS, GOALS, submission(max_turns=4))
        self.assertEqual(len(pairs), 20)
        self.assertEqual(spec, {"max_turns": 4})


class MaxMessagesTests(SimpleTestCase):
    def test_max_turns_caps_both_sides_of_the_conversation(self) -> None:
        job = SyntheticJob(generation_spec={"max_turns": 4})
        self.assertEqual(job.max_messages, 8)

    @override_settings(MAX_MESSAGES_PER_TRANSCRIPT=12)
    def test_without_max_turns_the_deployment_default_applies(self) -> None:
        self.assertEqual(SyntheticJob(generation_spec=None).max_messages, 12)
        self.assertEqual(SyntheticJob(generation_spec={"sample_size": 3}).max_messages, 12)
