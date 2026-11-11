"""The eval result panel: one conversation × eval's verdict, the judge's working and its tool calls."""
from __future__ import annotations

import uuid

from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.core.models import User
from careerbench_runner.explorer.queries import detail_fields
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.targets.models import Target

SCHEMA = {
    "type": "object",
    "required": ["user_codes", "items", "supported_share", "applicable", "passed", "reasoning"],
    "properties": {
        "supported_share": {"description": "Step 4: the share."},
        "items": {
            "description": "Steps 2 and 3: the recommendations.",
            "items": {"required": ["stated", "code", "status"], "properties": {"status": {}, "code": {}, "stated": {}}},
        },
        "user_codes": {"description": "Step 1: the user's codes."},
        "applicable": {"type": "boolean"},
        "passed": {},
        "reasoning": {},
    },
}
DETAILS = {
    "user_codes": ["OC-23"],
    "items": [{"stated": "Office coordinator", "code": "5600", "status": "pass"}, {"stated": "Billing", "code": None, "status": "na"}],
    "supported_share": 0.6666,
    "applicable": True,
    "passed": True,
    "reasoning": "2 of 3",
    "extra": {"note": "kept"},
}


class DetailFieldsTests(SimpleTestCase):
    def test_fields_follow_the_schemas_required_order_and_skip_the_verdict(self) -> None:
        # jsonb drops object key order, so properties above are shuffled on purpose.
        fields = detail_fields(DETAILS, SCHEMA)
        self.assertEqual([f.name for f in fields], ["user_codes", "items", "supported_share", "extra"])
        codes, items, share, extra = fields
        self.assertEqual((codes.hint, codes.value), ("Step 1: the user's codes.", "OC-23"))
        self.assertEqual(items.columns, ["stated", "code", "status"])
        self.assertEqual(items.rows, [["Office coordinator", "5600", "pass"], ["Billing", "—", "na"]])
        self.assertEqual(share.value, "0.667")
        self.assertEqual(extra.value, '{"note": "kept"}')

    def test_no_schema_still_shows_everything(self) -> None:
        self.assertEqual([f.name for f in detail_fields({"b": 1, "a": None}, None)], ["b", "a"])


class EvalResultViewTests(TestCase):
    def setUp(self) -> None:
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        self.tx = Transcript.objects.create(parent_job=job, persona=Persona.objects.create(user_persona="p", slug="p"), status=TranscriptStatus.COMPLETED)
        self.eval = EvalDefinition.objects.create(content_id=uuid.uuid4(), slug="grounded", name="Grounded", content_hash="h",
                                                  judge_body="J {{transcript}}", output_schema=SCHEMA)
        self.run = EvalRun.objects.create(name="r", synthetic_job=job)
        EvalResult.objects.create(
            eval_run=self.run, transcript=self.tx, eval_definition=self.eval, eval_tree="h", status=EvalResultStatus.COMPLETED,
            judge_provider="anthropic", judge_model="claude-opus-4-6", passed=True, reasoning="2 of 3", details=DETAILS,
            applicability_reasoning="No applicability gate; always applies.",
            tool_calls=[{"server": "occupation_reference", "tool": "find_occupation", "input": {"query": "receptionist"}, "result": "OC-17", "is_error": False}],
        )
        self.client = Client()
        self.client.force_login(User.objects.create_user(email="staff@example.com", password="pw", is_staff=True))

    def url(self, transcript_uuid=None) -> str:
        return reverse("explorer:eval_result", args=[self.run.uuid, transcript_uuid or self.tx.uuid, self.eval.content_id])

    def test_the_panel_shows_the_verdict_the_working_and_the_calls(self) -> None:
        body = self.client.get(self.url()).content.decode()
        for expected in ("PASS", "anthropic/claude-opus-4-6", "2 of 3", "user_codes", "Office coordinator", "1 tool call", "find_occupation", "&quot;query&quot;: &quot;receptionist&quot;"):
            self.assertIn(expected, body)
        self.assertNotIn("No applicability gate", body)  # the stock line for an eval without a gate

    def test_the_conversation_page_opens_the_panel(self) -> None:
        page = self.client.get(reverse("explorer:conversation", args=[self.run.uuid, self.tx.uuid])).content.decode()
        self.assertIn(self.url(), page)

    def test_an_unknown_pair_is_a_404(self) -> None:
        self.assertEqual(self.client.get(self.url(uuid.uuid4())).status_code, 404)
