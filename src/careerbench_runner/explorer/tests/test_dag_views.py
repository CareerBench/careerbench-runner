"""Evals declared as steps in the Explorer: the graph, step definitions, step results and the step grid."""
from __future__ import annotations

import uuid

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.core.models import User
from careerbench_runner.explorer import dag_queries
from careerbench_runner.explorer.queries import detail_fields
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.targets.models import Target

OBJECT = {"type": "object"}
ONE_MILLION = 1_000_000
# Declared in this order; jsonb would hand the keys back sorted differently, so "order" keeps it.
SPEC = {
    "order": ["gate", "extract", "reference", "match", "score"],
    "steps": {
        "score": {"type": "python", "needs": ["match", "reference"], "function": {"file": "functions/score.py", "name": "score", "source": "def score(input):\n    return {}\n"},
                  "output_schema": {"type": "object", "required": ["passed", "rule"], "properties": {"rule": {"type": "string", "description": "The rule that decided."}}}},
        "match": {"type": "decision", "needs": ["extract", "reference"], "when": {"ref": "steps.extract.output.items", "ne": []},
                  "input": {"items": "steps.extract.output.items"},
                  "decision": {"state": {"ref": "transcript"}, "confidence_threshold": 0.8, "questions": {"for_each": {
                      "in": "input.items", "as": "i", "id": "item_{{i.id}}", "question": {"type": "choice", "instructions": "Which is {{i.text}}?",
                      "criteria": {"from": "input.reference.options", "as": "o", "key": "{{o.code}}", "label": "{{o.title}}"},
                      "extra_criteria": {"other": "Not on the list"}}}}},
                  "output_schema": OBJECT},
        "gate": {"type": "llm", "model": "anthropic/claude-opus-5-5", "prompt": "# Gate\n\nDoes it apply?\n\n{{transcript}}", "output_schema": OBJECT,
                 "tools": [{"server": "ref", "allow": ["lookup"]}]},
        "reference": {"type": "python", "needs": ["gate"], "function": {"file": "functions/reference.py", "name": "reference", "source": "def reference(input):\n    return {}\n"},
                      "output_schema": OBJECT},
        "extract": {"type": "llm", "needs": ["gate"], "when": {"ref": "steps.gate.output.applicable", "eq": True},
                    "prompt": "List the items.\n\n{{transcript}}", "output_schema": OBJECT},
    },
    "verdict": {"applicable": "steps.gate.output.applicable", "passed": "steps.score.output.passed", "reasoning": "steps.score.output.rule"},
}
LOOKUPS = {"type": "tool", "needs": ["extract"], "server": "ref", "tool": "lookup",
           "for_each": {"in": "steps.extract.output.items", "as": "i"},
           "arguments": {"query": "{{i.text}}", "limit": 3}, "output_schema": {"type": "array"}}
TOOL_SPEC = {**SPEC, "order": SPEC["order"] + ["lookups"], "steps": {**SPEC["steps"], "lookups": LOOKUPS}}


def details(statuses: dict[str, str]) -> dict:
    steps = {step_id: {"type": SPEC["steps"][step_id]["type"], "status": status, "model": "", "output": None, "error": "", "usage": {}, "duration_ms": 1200}
             for step_id, status in statuses.items()}
    if statuses.get("match") == "ran":
        steps["match"]["output"] = {"answers": {
            "item_1": {"type": "choice", "value": "2630", "confidence": 0.95, "probabilities": {"2630": 0.95, "other": 0.05}},
            "item_2": {"type": "choice", "value": "other", "confidence": 0.4, "probabilities": {"other": 0.4, "2630": 0.35}}},
            "uncertain": ["item_2"], "min_confidence": 0.4}
        steps["match"]["trace"] = {"questions": {
            "item_1": {"type": "choice", "instructions": "Which is UX design?", "criteria": {"2630": "Designers", "other": "Not on the list"}},
            "item_2": {"type": "choice", "instructions": "Which is Electrician?", "criteria": {"2630": "Designers", "other": "Not on the list"}}}}
        steps["match"]["usage"] = {"input_tokens": 1500, "output_tokens": 0}
    if statuses.get("score") == "ran":
        steps["score"]["output"] = {"passed": True, "rule": "1/2 supported"}
    if statuses.get("score") == "error":
        steps["score"]["error"] = "step 'score': raised ZeroDivisionError()"
    return {"steps": steps}


class LayoutTests(SimpleTestCase):
    def test_layers_follow_dependency_depth_in_declaration_order(self) -> None:
        graph = dag_queries.layout(SPEC)
        column = {node.id: node.x for node in graph.nodes}
        self.assertEqual(column["gate"], dag_queries.PAD)
        self.assertEqual(column["extract"], column["reference"])
        self.assertLess(column["reference"], column["match"])
        self.assertLess(column["match"], column["score"])
        self.assertEqual([node.id for node in graph.nodes][:3], ["gate", "extract", "reference"])
        self.assertEqual(len(graph.edges), 6)

    def test_nodes_widen_for_long_step_ids_so_labels_fit(self) -> None:
        long_spec = {
            "order": ["extract_advisor_recommendations", "score"],
            "steps": {
                "extract_advisor_recommendations": {
                    "type": "llm", "prompt": "x", "output_schema": OBJECT,
                    "model": "anthropic/claude-opus-5-5",
                },
                "score": {"type": "python", "needs": ["extract_advisor_recommendations"],
                          "function": {"file": "f.py", "name": "score", "source": "def score(input):\n    return {}\n"},
                          "output_schema": OBJECT},
            },
            "verdict": {"passed": "steps.score.output.passed", "reasoning": "steps.score.output.rule"},
        }
        graph = dag_queries.layout(long_spec)
        self.assertGreater(graph.node_w, dag_queries.NODE_W)
        node = next(n for n in graph.nodes if n.id == "extract_advisor_recommendations")
        self.assertEqual(node.id_short, "extract_advisor_recommendations")
        self.assertEqual(node.model_short, "claude-opus-5-5")
        self.assertLess(node.dot_x, node.x + graph.node_w)

    def test_statuses_colour_nodes_and_mute_the_edges_into_steps_that_didnt_run(self) -> None:
        statuses = {"gate": "ran", "extract": "skipped", "reference": "ran", "match": "skipped", "score": "ran"}
        graph = dag_queries.layout(SPEC, statuses)
        self.assertEqual({n.id: n.status for n in graph.nodes}, statuses)
        self.assertEqual(sum(edge.muted for edge in graph.edges), 3)  # gate->extract, extract->match, reference->match
        # Execution status is "Completed", not pass/fail — criterion verdict is separate.
        self.assertEqual(dag_queries.STATUS_LABELS["ran"], "Completed")
        ran_node = next(n for n in graph.nodes if n.status == "ran")
        self.assertEqual(ran_node.status_label, "Completed")

    def test_ran_status_css_is_neutral_not_pass_green(self) -> None:
        from pathlib import Path

        css = (Path(dag_queries.__file__).resolve().parent / "static" / "explorer" / "explorer.css").read_text()
        # Completed (ran) uses mid slate; pass green / accent teal stay off execution status.
        self.assertIn('.cb-dag-node[data-status="ran"] .body { stroke: #5F6B6F; }', css)
        self.assertIn('.cb-status-sq[data-status="ran"] { background: #5F6B6F; }', css)
        self.assertNotIn('data-status="ran"] .body { stroke: #2E9A62', css)
        self.assertNotIn('data-status="ran"] { background: #2E9A62', css)
        self.assertNotIn('data-status="ran"] .body { stroke: #2F6F68', css)
        self.assertNotIn('data-status="ran"] { background: #2F6F68', css)

    def test_step_definitions_keep_the_declared_order_and_read_conditions(self) -> None:
        single = {"type": "single", "model": "anthropic/claude-opus-5-5", "effort": "medium"}
        panel = {"type": "majority_vote", "model": "anthropic/claude-opus-5-5", "effort": "medium", "votes": 3}
        steps = dag_queries.step_definitions(SPEC, judge_config=single)
        self.assertEqual([s.id for s in steps], SPEC["order"])
        self.assertEqual(steps[1].when, 'steps.gate.output.applicable = true')
        # A single judge: no "Runs" line, and an unpinned llm step shows that one model.
        self.assertEqual(steps[0].runs, "")
        self.assertEqual(steps[1].runs, "")
        self.assertEqual(steps[1].model, "anthropic/claude-opus-5-5")
        multi = dag_queries.step_definitions(SPEC, judge_config=panel)
        self.assertEqual(multi[0].runs, "Once per conversation, shared by every judge slot")
        self.assertEqual(multi[1].runs, "Once per judge slot")
        self.assertEqual(multi[1].model, "each judge's model")
        match = steps[3].decision.questions[0]
        self.assertEqual((match.id, match.options, match.for_each), ("item_{{i.id}}", [("other", "Not on the list")], "one question per item of input.items (as i)"))
        self.assertEqual(steps[4].output_fields[1].description, "The rule that decided.")

    def test_answers_show_the_options_labels_and_flag_uncertain_ones(self) -> None:
        run = details({"gate": "ran", "extract": "ran", "reference": "ran", "match": "ran", "score": "ran"})["steps"]["match"]
        answers = dag_queries.answer_views(run["output"], run["trace"])
        self.assertEqual([(a.answer, a.confidence_pct, a.uncertain) for a in answers],
                         [("Designers (2630)", 95, False), ("Not on the list (other)", 40, True)])
        self.assertEqual(answers[1].alternatives, [("Designers", 35)])

    def test_a_steps_tokens_count_cache_reads_and_writes_as_input(self) -> None:
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 1000, "cache_write_5m_tokens": 200}
        run = {"type": "decision", "model": "fastino/glide", "usage": usage}
        self.assertEqual(dag_queries.tokens_text(run), "1,210 in (1,000 from cache) · 5 out")

    def test_an_llm_steps_tokens_end_with_its_cost_on_the_model_it_ran_on(self) -> None:
        usage = {"input_tokens": 1_000_000, "output_tokens": 0}
        opus = dag_queries.tokens_text({"type": "llm", "model": "anthropic/claude-opus-4-6", "usage": usage})
        haiku = dag_queries.tokens_text({"type": "llm", "model": "anthropic/claude-haiku-4-5", "usage": usage})
        self.assertEqual(opus, "1,000,000 in · 0 out · $5.00")
        self.assertEqual(haiku, "1,000,000 in · 0 out · $1.00")
        unpriced = dag_queries.tokens_text({"type": "llm", "model": "acme/unknown-model", "usage": usage})
        self.assertEqual(unpriced, "1,000,000 in · 0 out")

    def test_step_outcomes_carry_status_timing_tokens_and_fields(self) -> None:
        outcomes = dag_queries.step_outcomes(SPEC, details({"gate": "ran", "extract": "ran", "reference": "ran", "match": "ran", "score": "ran"}),
                                            [{"step": "gate", "tool": "lookup", "input": {"q": 1}, "result": "r", "is_error": False}], detail_fields)
        by_id = {o.id: o for o in outcomes}
        self.assertEqual(by_id["match"].tokens, "1,500 in · 0 out")
        self.assertEqual(by_id["gate"].duration, "1.2 s")
        self.assertEqual(len(by_id["gate"].tool_calls), 1)
        self.assertEqual([(f.name, f.value) for f in by_id["score"].fields], [("passed", "true"), ("rule", "1/2 supported")])

    def test_a_tool_steps_definition_names_its_call_and_arguments(self) -> None:
        lookups = dag_queries.step_definitions(TOOL_SPEC)[-1]
        self.assertEqual((lookups.type_label, lookups.model, lookups.server, lookups.tool), ("Tool call", "ref/lookup", "ref", "lookup"))
        self.assertEqual(lookups.for_each, "one call per item of steps.extract.output.items (as i)")
        self.assertEqual(lookups.arguments, [("query", "{{i.text}}"), ("limit", "3")])

    def test_a_tool_steps_calls_carry_its_results_and_other_list_outputs_print_as_json(self) -> None:
        run_details = details({"gate": "ran", "extract": "ran", "reference": "ran"})
        run_details["steps"]["lookups"] = {"type": "tool", "status": "ran", "output": [{"item": {"text": "x"}, "result": {"code": "1"}}]}
        run_details["steps"]["reference"]["output"] = ["a", "b"]
        calls = [{"step": "lookups", "server": "ref", "tool": "lookup", "input": {"query": "x"}, "result": '{"code": "1"}', "is_error": False}]
        by_id = {o.id: o for o in dag_queries.step_outcomes(TOOL_SPEC, run_details, calls, detail_fields)}
        self.assertEqual((by_id["lookups"].output_text, len(by_id["lookups"].tool_calls)), ("", 1))
        self.assertEqual(by_id["reference"].output_text, '[\n "a",\n "b"\n]')


@override_settings(LOCAL_NO_LOGIN=False)
class DagPagesTests(TestCase):
    def setUp(self) -> None:
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        persona = Persona.objects.create(user_persona="p", slug="nurse_aide")
        self.txs = [Transcript.objects.create(parent_job=job, persona=persona, status=TranscriptStatus.COMPLETED) for _ in range(2)]
        self.eval = EvalDefinition.objects.create(content_id=uuid.uuid4(), slug="stepped", name="Stepped eval", content_hash="h", dag=SPEC,
                                                  judge_config={"type": "single", "model": "anthropic/claude-opus-5-5", "effort": "medium"})
        self.run = EvalRun.objects.create(name="r", synthetic_job=job)
        all_ran = {"gate": "ran", "extract": "ran", "reference": "ran", "match": "ran", "score": "ran"}
        EvalResult.objects.create(eval_run=self.run, transcript=self.txs[0], eval_definition=self.eval, eval_tree="h",
                                  status=EvalResultStatus.COMPLETED, judge_provider="anthropic", judge_model="claude-opus-5-5",
                                  passed=True, reasoning="1/2 supported", details=details(all_ran),
                                  tool_calls=[{"step": "gate", "server": "ref", "tool": "lookup", "input": {"q": "aide"}, "result": "3600", "is_error": False}])
        EvalResult.objects.create(eval_run=self.run, transcript=self.txs[1], eval_definition=self.eval, eval_tree="h",
                                  status=EvalResultStatus.COMPLETED, judge_provider="anthropic", judge_model="claude-opus-5-5",
                                  error=True, reasoning="DAG step failed", details=details({"gate": "ran", "extract": "ran", "reference": "ran", "match": "ran", "score": "error"}))
        self.client = Client()
        self.client.force_login(User.objects.create_user(email="staff@example.com", password="pw", is_staff=True))

    def get(self, name, *args, query="") -> str:
        response = self.client.get(reverse(f"explorer:{name}", args=args) + query)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_the_eval_page_shows_the_graph_and_every_step_in_order(self) -> None:
        body = self.get("bench_eval", "stepped")
        self.assertEqual(body.count('class="cb-dag-node'), 5)
        positions = [body.index(f'id="step-{step_id}"') for step_id in SPEC["order"]]
        self.assertEqual(positions, sorted(positions))
        for expected in ("How a conversation is scored", "def reference(input):", "Not on the list"):
            self.assertIn(expected, body)
        # Single-judge eval: no "judge slot" runs line.
        self.assertNotIn("Once per judge slot", body)
        self.assertNotIn("each judge's model", body)
        self.assertNotIn("Exactly what the judges read", body)  # no single judge prompt
        # Each step is a closed <details>; the summary shows the id, the body stays in the page.
        self.assertEqual(body.count('<details id="step-'), 5)
        self.assertNotIn('<details id="step-gate" open', body)
        self.assertIn("<summary", body[body.index('<details id="step-gate"'):body.index('<details id="step-extract"')])

    def test_the_eval_page_shows_a_tool_steps_call(self) -> None:
        EvalDefinition.objects.filter(pk=self.eval.pk).update(dag=TOOL_SPEC)
        body = self.get("bench_eval", "stepped")
        self.assertEqual(body.count('class="cb-dag-node'), 6)
        for expected in ("Calls ref &middot; lookup", "one call per item of steps.extract.output.items (as i)", "{{i.text}}", "Tool call"):
            self.assertIn(expected, body)

    def test_the_definition_modal_links_the_step_grid(self) -> None:
        body = self.get("eval_definition", self.run.uuid, self.eval.content_id)
        self.assertIn("Declared as steps", body)
        self.assertIn(reverse("explorer:eval_steps", args=[self.run.uuid, self.eval.content_id]), body)
        self.assertIn('id="def-step-match"', body)

    def test_the_definition_modal_lists_errored_conversations_with_their_reasoning(self) -> None:
        EvalResult.objects.filter(transcript=self.txs[1]).update(
            reasoning="DAG step failed: Tool server 'career_pathways' rejected authentication. Check its API key under Explorer → Settings."
        )
        body = self.get("eval_definition", self.run.uuid, self.eval.content_id)
        self.assertIn("Errors", body)
        self.assertIn(">1</strong>", body)  # errors count in the stats row
        self.assertIn("Problem conversations", body)
        self.assertIn(">ERR</span>", body)
        self.assertIn("career_pathways", body)
        self.assertIn("Explorer → Settings", body)

    def test_the_conversation_card_for_a_dag_eval_reads_as_steps(self) -> None:
        body = self.get("conversation", self.run.uuid, self.txs[0].uuid)
        self.assertIn("Steps", body)
        self.assertIn("Open steps", body)
        self.assertNotIn("Open each judge's working", body)
        self.assertNotIn("Applicability gate", body)
        self.assertIn("gate", body)
        self.assertIn("score", body)

    def test_an_errored_dag_card_shows_reasoning_and_an_error_filter(self) -> None:
        EvalResult.objects.filter(transcript=self.txs[1]).update(
            reasoning="DAG step failed: Tool server 'ref' rejected authentication via Anthropic's MCP connector. Check its API key under Explorer → Settings."
        )
        body = self.get("conversation", self.run.uuid, self.txs[1].uuid)
        self.assertIn('data-status-filter="error"', body)
        self.assertIn("Steps · error", body)
        self.assertIn("Tool server", body)
        self.assertIn("rejected authentication", body)
        self.assertIn("Explorer → Settings", body)
        self.assertIn("Open steps", body)

    def test_the_run_overview_banners_errored_pairs(self) -> None:
        EvalResult.objects.filter(transcript=self.txs[1]).update(
            reasoning="DAG step failed: Tool server 'ref' rejected authentication. Check its API key under Explorer → Settings."
        )
        body = self.get("run_overview", self.run.uuid)
        self.assertIn("pair errored", body)
        self.assertIn("Tool server", body)
        self.assertIn("rejected authentication", body)
        self.assertIn("Check tool servers in Settings", body)
        self.assertIn(">Errors</div>", body)

    def test_the_result_panel_shows_each_steps_result_and_focuses_one(self) -> None:
        body = self.get("eval_result", self.run.uuid, self.txs[0].uuid, self.eval.content_id, query="?step=match")
        for expected in ("Designers (2630)", "uncertain", "1,500 in", "1 tool call", "1/2 supported", 'data-status="ran"'):
            self.assertIn(expected, body)
        match_card = body[body.index('<details id="slot0-claude-opus-5-5-match"'):]
        self.assertIn("data-focus", match_card[:300])
        self.assertNotIn("data-focus", body[body.index('<details id="slot0-claude-opus-5-5-gate"'):][:300])
        # Verdict chip vs step execution: pass/fail lives on the badge; graph legend says Completed.
        self.assertIn("Criterion verdict", body)
        self.assertIn("bg-pass-bg text-pass-fg", body)
        self.assertIn("PASS", body)
        self.assertIn("How the steps ran", body)
        self.assertIn(">Completed</span>", body)
        self.assertNotIn(">Ran</span>", body)

    def test_a_failed_step_is_open_with_its_error(self) -> None:
        body = self.get("eval_result", self.run.uuid, self.txs[1].uuid, self.eval.content_id)
        self.assertIn("raised ZeroDivisionError()", body)
        self.assertIn('data-status="error"', body)
        self.assertIn("Criterion verdict", body)
        self.assertIn("bg-warn-bg text-warn-fg", body)
        self.assertIn("ERR", body)

    def test_na_and_fail_verdicts_keep_badge_colors_while_steps_show_completed(self) -> None:
        na_tx = Transcript.objects.create(
            parent_job=self.run.synthetic_job, persona=self.txs[0].persona, status=TranscriptStatus.COMPLETED
        )
        fail_tx = Transcript.objects.create(
            parent_job=self.run.synthetic_job, persona=self.txs[0].persona, status=TranscriptStatus.COMPLETED
        )
        gate_ran = {"gate": "ran", "extract": "skipped", "reference": "skipped", "match": "skipped", "score": "skipped"}
        EvalResult.objects.create(
            eval_run=self.run, transcript=na_tx, eval_definition=self.eval, eval_tree="h",
            status=EvalResultStatus.COMPLETED, judge_provider="anthropic", judge_model="claude-opus-5-5",
            applicable=False, passed=None, reasoning="Gate said not applicable", details=details(gate_ran),
        )
        EvalResult.objects.create(
            eval_run=self.run, transcript=fail_tx, eval_definition=self.eval, eval_tree="h",
            status=EvalResultStatus.COMPLETED, judge_provider="anthropic", judge_model="claude-opus-5-5",
            applicable=True, passed=False, reasoning="Score failed the rule",
            details=details({"gate": "ran", "extract": "ran", "reference": "ran", "match": "ran", "score": "ran"}),
        )
        na_body = self.get("eval_result", self.run.uuid, na_tx.uuid, self.eval.content_id)
        self.assertIn("Criterion verdict", na_body)
        self.assertIn("N/A", na_body)
        self.assertIn("bg-na-bg text-na-fg", na_body)
        self.assertIn('data-status="ran"', na_body)
        self.assertIn(">Completed</span>", na_body)

        fail_body = self.get("eval_result", self.run.uuid, fail_tx.uuid, self.eval.content_id)
        self.assertIn("FAIL", fail_body)
        self.assertIn("bg-fail-bg text-fail-fg", fail_body)
        self.assertIn(">Completed</span>", fail_body)
        self.assertIn('data-status="ran"', fail_body)

    def test_the_step_grid_has_a_row_per_result_and_a_column_per_step(self) -> None:
        body = self.get("eval_steps", self.run.uuid, self.eval.content_id)
        self.assertEqual(body.count('class="cb-status-sq cursor-pointer"'), 10)
        self.assertIn('data-status="error"', body)
        self.assertIn("?step=score", body)
        self.assertIn("PASS", body)
        self.assertIn("ERR", body)

    def test_the_step_grid_costs_a_shared_step_once_per_conversation(self) -> None:
        # gate is pinned with no needs, so it ran once and is stored on both slots' rows; extract ran per slot.
        transcript = Transcript.objects.create(parent_job=self.run.synthetic_job, persona=self.txs[0].persona,
                                               status=TranscriptStatus.COMPLETED)
        all_ran = {"gate": "ran", "extract": "ran", "reference": "ran", "match": "ran", "score": "ran"}
        for vote_index in (0, 1):
            run_details = details(all_ran)
            run_details["steps"]["gate"].update(model="anthropic/claude-opus-4-6", usage={"input_tokens": ONE_MILLION})
            run_details["steps"]["extract"].update(model="anthropic/claude-haiku-4-5", usage={"input_tokens": ONE_MILLION})
            EvalResult.objects.create(eval_run=self.run, transcript=transcript, eval_definition=self.eval, eval_tree="h",
                                      vote_index=vote_index, status=EvalResultStatus.COMPLETED, passed=True, details=run_details)
        grid = dag_queries.build_step_grid(self.run, self.eval.content_id, lambda result: "pass")
        columns = {column.id: column for column in grid.columns}
        self.assertEqual(columns["gate"].cost_label, "$5.00")
        self.assertEqual(columns["extract"].cost_label, "$2.00")
        self.assertEqual(columns["score"].cost_label, "")

    def test_the_evals_list_marks_evals_declared_as_steps(self) -> None:
        body = self.get("evals", self.run.uuid, query="?tab=llm")
        self.assertIn(">steps</span>", body)

    def test_a_judge_md_eval_has_no_step_grid(self) -> None:
        plain = EvalDefinition.objects.create(content_id=uuid.uuid4(), slug="plain", name="Plain", content_hash="h", judge_body="J {{transcript}}")
        response = self.client.get(reverse("explorer:eval_steps", args=[self.run.uuid, plain.content_id]))
        self.assertEqual(response.status_code, 404)
