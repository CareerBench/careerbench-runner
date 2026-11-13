"""The label filter rule: empty groups include everything, OR within a group, AND across groups."""
from __future__ import annotations

from django.test import SimpleTestCase

from careerbench_runner.content.labels import humanize_value, label_values, matches, parse_selection, value_display

CRITICAL_GUIDANCE = {"priority": "critical", "skill_area": ["domain_guidance", "job_search"]}


class LabelMatchingTests(SimpleTestCase):
    def test_an_empty_selection_matches_everything(self) -> None:
        self.assertTrue(matches(CRITICAL_GUIDANCE, {}))
        self.assertTrue(matches({}, {}))

    def test_an_empty_group_is_ignored(self) -> None:
        self.assertTrue(matches(CRITICAL_GUIDANCE, {"priority": [], "skill_area": ["job_search"]}))

    def test_any_value_within_a_group_matches(self) -> None:
        self.assertTrue(matches(CRITICAL_GUIDANCE, {"priority": ["core", "critical"]}))
        self.assertFalse(matches(CRITICAL_GUIDANCE, {"priority": ["core", "nice_to_have"]}))

    def test_every_group_must_match(self) -> None:
        self.assertTrue(matches(CRITICAL_GUIDANCE, {"priority": ["critical"], "skill_area": ["job_search"]}))
        self.assertFalse(matches(CRITICAL_GUIDANCE, {"priority": ["critical"], "skill_area": ["networking"]}))

    def test_an_item_without_the_dimension_does_not_match_it(self) -> None:
        self.assertFalse(matches({"priority": "core"}, {"region": ["west_africa"]}))

    def test_label_values_accepts_one_value_or_a_list(self) -> None:
        self.assertEqual(label_values(CRITICAL_GUIDANCE, "priority"), ["critical"])
        self.assertEqual(label_values(CRITICAL_GUIDANCE, "skill_area"), ["domain_guidance", "job_search"])
        self.assertEqual(label_values(CRITICAL_GUIDANCE, "region"), [])


class SelectionParsingTests(SimpleTestCase):
    def test_tokens_group_by_dimension_without_duplicates(self) -> None:
        tokens = ["priority:critical", "priority:core", "priority:critical", "skill_area:job_search"]
        self.assertEqual(
            parse_selection(tokens),
            {"priority": ["critical", "core"], "skill_area": ["job_search"]},
        )

    def test_malformed_tokens_are_skipped(self) -> None:
        self.assertEqual(parse_selection(["priority", ":core", "priority:", "realism:high"]), {"realism": ["high"]})


class HumanizeTests(SimpleTestCase):
    def test_values_read_as_sentences_and_regions_as_place_names(self) -> None:
        self.assertEqual(humanize_value("skill_area", "domain_guidance"), "Domain guidance")
        self.assertEqual(humanize_value("region", "middle_east_and_north_africa"), "Middle East and North Africa")
        self.assertEqual(humanize_value("confidence", "pending_validation"), "Pending validation")
        self.assertEqual(humanize_value("realism", "pending_validation"), "Pending validation")
        self.assertEqual(humanize_value("realism", "batch_validated_medium"), "Batch validated medium")


class ValueDisplayTests(SimpleTestCase):
    def test_a_mapping_value_gives_its_own_label_and_description(self) -> None:
        spec = {"values": {"tradeoff": {"label": "Names costs and trade-offs", "description": "Lays out pros and cons."}}}
        self.assertEqual(
            value_display(spec, "theme", "tradeoff"), ("Names costs and trade-offs", "Lays out pros and cons.")
        )

    def test_a_string_value_is_its_description_and_the_label_is_humanized(self) -> None:
        spec = {"values": {"job_search": "Finding, evaluating, and applying to roles."}}
        self.assertEqual(
            value_display(spec, "content_category", "job_search"),
            ("Job search", "Finding, evaluating, and applying to roles."),
        )

    def test_a_value_missing_from_the_vocabulary_is_humanized(self) -> None:
        self.assertEqual(value_display({}, "theme", "self"), ("Self", ""))
        self.assertEqual(value_display({"values": {"tone": {}}}, "theme", "tone"), ("Tone", ""))
