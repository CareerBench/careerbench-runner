"""View models for evals declared as steps (``EvalDefinition.dag``): the step graph, each step's
definition, each step's result for one judge slot, and a run's step grid.

The graph is laid out here, in layers left to right by dependency depth (the way Airflow's
graph view reads), and drawn by ``_dag_graph.html`` as plain SVG. Statuses use the Explorer's
pass / fail / N/A colours: a step that ran, one that was skipped, one that failed, and one
that never ran because an earlier step failed.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.dag.spec import SpecError, ordered_steps, parse_spec
from careerbench_runner.evals.token_updates import cost_for_usage
from careerbench_runner.evals.tool_servers import describe_tools
from careerbench_runner.explorer.pricing_display import format_precise_usd
from careerbench_runner.jobs.models import EvalRun
from careerbench_runner.llm.cost import pricing_for
from careerbench_runner.llm.usage import usage_from_batch_dict

STEP_TYPE_LABELS = {"llm": "LLM call", "decision": "Decision model", "python": "Python function", "tool": "Tool call"}
# "Completed" for ran: the step executed; criterion PASS/FAIL is a separate verdict badge.
STATUS_LABELS = {"ran": "Completed", "skipped": "Skipped", "error": "Failed", "not_run": "Not run"}
CONDITION_OPS = {"eq": "=", "ne": "≠", "lt": "<", "le": "≤", "gt": ">", "ge": "≥", "in": "in"}

NODE_W, NODE_H, COL_GAP, ROW_GAP, PAD = 168, 60, 52, 20, 8
# Text inset inside a node: left of the label, right of the status dot (or trailing margin).
NODE_TEXT_LEFT, NODE_TEXT_RIGHT = 20, 20
# Approximate glyph widths for the fonts on .cb-dag-node (DM Mono / Figtree).
ID_CHAR_W, KIND_CHAR_W, MODEL_CHAR_W = 7.9, 6.6, 6.4


# ── graph ────────────────────────────────────────────────────────────────────


def fit_label(text: str, max_chars: int) -> str:
    """Cut a label to ``max_chars`` with an ellipsis when it would overflow the node."""
    if max_chars < 1:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1] + "…"


def judge_slot_count(judge_config: dict[str, Any] | None) -> int:
    """How many judge slots this eval's config (or the deployment panel) produces."""
    from careerbench_runner.evals.judges import number_votes, slots_from_judge_config

    if judge_config:
        return len(slots_from_judge_config(judge_config))
    return len(number_votes(settings.JUDGE_PANEL))


def default_llm_model(judge_config: dict[str, Any] | None) -> str:
    """What an llm step without a pinned model runs on: the one judge, or 'each judge's model'."""
    from careerbench_runner.evals.judges import number_votes, slots_from_judge_config

    slots = slots_from_judge_config(judge_config) if judge_config else number_votes(settings.JUDGE_PANEL)
    if len(slots) != 1:
        return "each judge's model"
    slot = slots[0]
    if slot["provider"] == "openrouter":
        return slot["model_identifier"]
    return f"{slot['provider']}/{slot['model_identifier']}"


def step_model_label(step: dict[str, Any], judge_config: dict[str, Any] | None = None) -> str:
    if step.get("type") == "python":
        return "python"
    if step.get("type") == "tool":
        return f"{step.get('server')}/{step.get('tool')}"
    if step.get("type") == "decision":
        return step.get("model") or settings.DECISION_MODEL
    return step.get("model") or default_llm_model(judge_config)


def node_width_for(steps: dict[str, Any], judge_config: dict[str, Any] | None = None) -> int:
    """Wide enough for the longest step id / type / model label in this graph (at least ``NODE_W``)."""
    widest = NODE_W
    for step_id, step in steps.items():
        type_label = STEP_TYPE_LABELS.get(step.get("type", ""), "")
        model = step_model_label(step, judge_config).split("/", 1)[-1]
        for text, char_w in ((step_id, ID_CHAR_W), (type_label, KIND_CHAR_W), (model, MODEL_CHAR_W)):
            needed = NODE_TEXT_LEFT + int(len(text) * char_w + 0.999) + NODE_TEXT_RIGHT
            widest = max(widest, needed)
    return widest


@dataclass
class DagNode:
    id: str
    type: str
    type_label: str
    x: int
    y: int
    model: str
    width: int = NODE_W
    status: str = ""  # "" on a definition; ran | skipped | error | not_run on a result
    href: str = ""

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, "")

    def _max_chars(self, char_w: float) -> int:
        usable = self.width - NODE_TEXT_LEFT - NODE_TEXT_RIGHT
        return max(1, int(usable / char_w))

    @property
    def id_short(self) -> str:
        """The step id, cut to fit the node; the full id stays on the title tooltip."""
        return fit_label(self.id, self._max_chars(ID_CHAR_W))

    @property
    def model_short(self) -> str:
        """The model without its vendor, cut to fit the node."""
        name = self.model.split("/", 1)[-1]
        return fit_label(name, self._max_chars(MODEL_CHAR_W))

    @property
    def text_x(self) -> int:
        return self.x + NODE_TEXT_LEFT

    @property
    def dot_x(self) -> int:
        return self.x + self.width - 16

    @property
    def line1(self) -> int:
        return self.y + 22

    @property
    def line2(self) -> int:
        return self.y + 37

    @property
    def line3(self) -> int:
        return self.y + 51


@dataclass
class DagEdge:
    path: str
    muted: bool = False


@dataclass
class DagGraph:
    nodes: list[DagNode]
    edges: list[DagEdge]
    width: float
    height: float
    node_w: int = NODE_W
    node_h: int = NODE_H

    @property
    def min_width(self) -> int:
        """Below this the graph scrolls instead of shrinking, so its text stays readable."""
        return round(self.width * 0.8)


def layout(spec: dict[str, Any], statuses: dict[str, str] | None = None,
           href: Callable[[str], str] = lambda step_id: f"#step-{step_id}",
           judge_config: dict[str, Any] | None = None) -> DagGraph:
    """Layers by dependency depth, ordered within a layer by their parents' positions."""
    steps = dict(ordered_steps(spec))
    depth: dict[str, int] = {}

    def depth_of(step_id: str, seen: frozenset = frozenset()) -> int:
        if step_id not in depth:
            needs = [n for n in steps[step_id].get("needs") or [] if n in steps and n not in seen]
            depth[step_id] = 1 + max((depth_of(n, seen | {step_id}) for n in needs), default=-1)
        return depth[step_id]

    for step_id in steps:
        depth_of(step_id)
    columns: list[list[str]] = [[] for _ in range(max(depth.values(), default=0) + 1)]
    for step_id in steps:  # declaration order first
        columns[depth[step_id]].append(step_id)
    row_of: dict[str, float] = {}
    for index, column in enumerate(columns):
        if index:
            def barycenter(step_id: str) -> float:
                parents = [row_of[n] for n in steps[step_id].get("needs") or [] if n in row_of]
                return sum(parents) / len(parents) if parents else 0.0
            column.sort(key=barycenter)
        for row, step_id in enumerate(column):
            row_of[step_id] = row - (len(column) - 1) / 2
    node_w = node_width_for(steps, judge_config)
    tallest = max(len(column) for column in columns)
    height = PAD * 2 + tallest * NODE_H + (tallest - 1) * ROW_GAP
    width = PAD * 2 + len(columns) * node_w + (len(columns) - 1) * COL_GAP
    middle = height / 2

    position: dict[str, tuple[float, float]] = {}
    nodes = []
    for index, column in enumerate(columns):
        x = PAD + index * (node_w + COL_GAP)
        for step_id in column:
            y = round(middle + row_of[step_id] * (NODE_H + ROW_GAP) - NODE_H / 2)
            position[step_id] = (x, y)
            step = steps[step_id]
            nodes.append(DagNode(
                id=step_id, type=step.get("type", ""), type_label=STEP_TYPE_LABELS.get(step.get("type", ""), ""),
                x=x, y=y, model=step_model_label(step, judge_config), width=node_w,
                status=(statuses or {}).get(step_id, "not_run") if statuses is not None else "", href=href(step_id),
            ))
    edges = []
    for step_id, step in steps.items():
        x2, y2 = position[step_id]
        for need in step.get("needs") or []:
            if need not in position:
                continue
            x1, y1 = position[need]
            sx, sy, ex, ey = x1 + node_w, y1 + NODE_H / 2, x2, y2 + NODE_H / 2
            bend = (ex - sx) / 2
            muted = statuses is not None and (statuses or {}).get(step_id, "not_run") != "ran"
            edges.append(DagEdge(path=f"M{sx:.0f},{sy:.0f} C{sx + bend:.0f},{sy:.0f} {ex - bend:.0f},{ey:.0f} {ex:.0f},{ey:.0f}", muted=muted))
    return DagGraph(nodes=nodes, edges=edges, width=round(width), height=round(height), node_w=node_w)


# ── definitions ──────────────────────────────────────────────────────────────


@dataclass
class SchemaField:
    name: str
    type: str
    required: bool
    description: str


@dataclass
class QuestionView:
    id: str
    type: str
    instructions: str
    options: list[tuple[str, str]] = field(default_factory=list)
    options_from: str = ""
    for_each: str = ""


@dataclass
class DecisionView:
    state: str
    threshold: float | None
    questions: list[QuestionView]


@dataclass
class StepDefinition:
    id: str
    type: str
    type_label: str
    model: str
    runs: str
    needs: list[str]
    when: str
    inputs: list[tuple[str, str]]
    tools: str
    output_fields: list[SchemaField]
    prompt: Any = None  # bench_queries.RenderedPrompt on the eval page, plain text in the modal
    prompt_text: str = ""
    decision: DecisionView | None = None
    function_file: str = ""
    function_name: str = ""
    function_source: str = ""
    server: str = ""
    tool: str = ""
    for_each: str = ""
    arguments: list[tuple[str, str]] = field(default_factory=list)


def argument_text(value: Any) -> str:
    """A tool argument as written: a reference or template as is, a literal as JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def condition_text(condition: Any) -> str:
    """``{ref, op: value}`` / ``all`` / ``any`` as one readable line."""
    if not isinstance(condition, dict):
        return ""
    for key, joiner in (("all", " and "), ("any", " or ")):
        if key in condition:
            parts = [condition_text(inner) for inner in condition[key]]
            return joiner.join(f"({part})" if (" and " in part or " or " in part) else part for part in parts)
    op, value = next(((k, v) for k, v in condition.items() if k != "ref"), ("eq", None))
    return f"{condition.get('ref', '')} {CONDITION_OPS.get(op, op)} {json.dumps(value)}"


def schema_type(spec: dict[str, Any]) -> str:
    if "anyOf" in spec:
        kinds = [schema_type(option) for option in spec["anyOf"]]
        return " or ".join(kinds)
    kind = spec.get("type")
    if kind == "array":
        return f"list of {schema_type(spec.get('items') or {})}"
    if spec.get("enum"):
        return " | ".join(json.dumps(value) for value in spec["enum"])
    return str(kind or "any")


def schema_fields(schema: dict[str, Any]) -> list[SchemaField]:
    required = list(schema.get("required") or [])
    properties = schema.get("properties") or {}
    names = list(dict.fromkeys([*required, *properties]))
    return [SchemaField(name=name, type=schema_type(properties.get(name) or {}), required=name in required,
                        description=str((properties.get(name) or {}).get("description") or "")) for name in names]


def question_view(qid: str, question: dict[str, Any], for_each: str = "") -> QuestionView:
    view = QuestionView(id=qid, type=question.get("type", ""), instructions=question.get("instructions", ""), for_each=for_each)
    criteria = question.get("criteria")
    if isinstance(criteria, dict) and "from" in criteria:
        view.options_from = f"one option per item of {criteria['from']} (key {criteria.get('key')}, label {criteria.get('label')})"
    elif isinstance(criteria, dict):
        view.options = list(criteria.items())
    elif isinstance(criteria, list):
        view.options = [(str(level), label) for level, label in enumerate(criteria)]
    view.options += list((question.get("extra_criteria") or {}).items())
    return view


def decision_view(decision: dict[str, Any]) -> DecisionView:
    questions = []
    for qid, question in (decision.get("questions") or {}).items():
        if qid == "for_each":
            questions.append(question_view(question["id"], question["question"],
                                           for_each=f"one question per item of {question['in']} (as {question['as']})"))
        else:
            questions.append(question_view(qid, question))
    return DecisionView(state=(decision.get("state") or {}).get("ref", "transcript"),
                        threshold=decision.get("confidence_threshold"), questions=questions)


def runs_label(step_id: str, spec: dict[str, Any], judge_config: dict[str, Any] | None = None) -> str:
    """How often the step runs. Empty when there's only one judge: slot language adds nothing then."""
    from careerbench_runner.evals.dag.spec import SpecError, parse_spec

    if judge_slot_count(judge_config) <= 1:
        return ""
    try:
        per_slot = parse_spec(spec).per_slot
    except SpecError:
        return ""
    return "Once per judge slot" if step_id in per_slot else "Once per conversation, shared by every judge slot"


def step_definitions(spec: dict[str, Any], render_prompt: Callable[[str, str], Any] | None = None,
                     judge_config: dict[str, Any] | None = None) -> list[StepDefinition]:
    """Every step's definition in declaration order; ``render_prompt`` renders prompts as markdown (eval page)."""
    views = []
    for step_id, step in ordered_steps(spec):
        kind = step.get("type", "")
        function = step.get("function") or {}
        view = StepDefinition(
            id=step_id, type=kind, type_label=STEP_TYPE_LABELS.get(kind, kind),
            model=step_model_label(step, judge_config),
            runs=runs_label(step_id, spec, judge_config), needs=list(step.get("needs") or []),
            when=condition_text(step.get("when")),
            inputs=list((step.get("input") or {}).items()), tools=describe_tools(step.get("tools")),
            output_fields=schema_fields(step.get("output_schema") or {}),
            prompt_text=step.get("prompt") or "",
            function_file=function.get("file", ""), function_name=function.get("name", ""), function_source=function.get("source", ""),
        )
        if kind == "llm" and render_prompt is not None:
            view.prompt = render_prompt(view.prompt_text, f"step-{step_id}-")
        if kind == "decision":
            view.decision = decision_view(step.get("decision") or {})
        if kind == "tool":
            view.server = step.get("server") or ""
            view.tool = step.get("tool") or ""
            for_each = step.get("for_each") or {}
            if for_each:
                view.for_each = f"one call per item of {for_each.get('in')} (as {for_each.get('as')})"
            for name, value in (step.get("arguments") or {}).items():
                view.arguments.append((name, argument_text(value)))
        views.append(view)
    return views


# ── one slot's result ────────────────────────────────────────────────────────


@dataclass
class AnswerView:
    id: str
    instructions: str
    answer: str
    confidence_pct: int
    uncertain: bool
    alternatives: list[tuple[str, int]]


@dataclass
class StepOutcome:
    id: str
    type: str
    type_label: str
    status: str
    model: str
    duration: str
    tokens: str
    error: str
    fields: list[Any]
    answers: list[AnswerView]
    tool_calls: list[dict[str, Any]]
    output_text: str = ""

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)


def step_statuses(spec: dict[str, Any], details: dict[str, Any]) -> dict[str, str]:
    stored = (details or {}).get("steps") or {}
    return {step_id: (stored.get(step_id) or {}).get("status") or "not_run" for step_id, _step in ordered_steps(spec)}


def duration_text(ms: Any) -> str:
    if not isinstance(ms, (int, float)):
        return ""
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{int(ms)} ms"


INPUT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens")


def input_tokens(usage: dict[str, Any]) -> int:
    """Every prompt token of a step: uncached input, cache reads and cache writes (kept apart in its usage)."""
    return sum(int(usage.get(key) or 0) for key in INPUT_KEYS)


def step_cost(run: dict[str, Any]) -> float | None:
    """USD for one stored llm step on the model it ran on, as ``write_dag_outcome`` charged it.

    None for other step types (decision models have no token price) and for an unpriced model.
    """
    usage = run.get("usage") or {}
    if run.get("type") != "llm" or not usage:
        return None
    _vendor, _slash, model = (run.get("model") or "").rpartition("/")
    if pricing_for(model) is None:
        return None
    return cost_for_usage(usage_from_batch_dict(usage), model)


def tokens_text(run: dict[str, Any]) -> str:
    usage = run.get("usage") or {}
    total_in, total_out = input_tokens(usage), int(usage.get("output_tokens") or 0)
    if not (total_in or total_out):
        return ""
    cached = int(usage.get("cache_read_input_tokens") or 0)
    from_cache = f" ({cached:,} from cache)" if cached else ""
    text = f"{total_in:,} in{from_cache} · {total_out:,} out"
    cost = step_cost(run)
    if cost is None:
        return text
    return f"{text} · {format_precise_usd(cost)}"


def answer_views(output: dict[str, Any], trace: dict[str, Any]) -> list[AnswerView]:
    questions = (trace or {}).get("questions") or {}
    uncertain = set((output or {}).get("uncertain") or [])
    views = []
    for qid, answer in ((output or {}).get("answers") or {}).items():
        question = questions.get(qid) or {}
        criteria = question.get("criteria")
        labels = criteria if isinstance(criteria, dict) else {str(i): label for i, label in enumerate(criteria or [])}
        value = answer.get("value")
        if answer.get("type") == "noul":
            shown = "yes" if value else "no"
        else:
            shown = labels.get(str(value), str(value))
            if str(value) != shown:
                shown = f"{shown} ({value})"
        probabilities = sorted((answer.get("probabilities") or {}).items(), key=lambda kv: -kv[1])
        alternatives = [(labels.get(key, key), round(p * 100)) for key, p in probabilities if key != str(value)][:2]
        views.append(AnswerView(id=qid, instructions=question.get("instructions", ""), answer=shown,
                                confidence_pct=round(float(answer.get("confidence") or 0) * 100),
                                uncertain=qid in uncertain, alternatives=alternatives))
    return views


def step_outcomes(spec: dict[str, Any], details: dict[str, Any], tool_calls: list[dict[str, Any]],
                  detail_fields: Callable[..., list[Any]]) -> list[StepOutcome]:
    stored = (details or {}).get("steps") or {}
    outcomes = []
    for step_id, step in ordered_steps(spec):
        run = stored.get(step_id) or {}
        status = run.get("status") or "not_run"
        output = run.get("output")
        fields, answers, output_text = [], [], ""
        if step.get("type") == "decision" and isinstance(output, dict) and status == "ran":
            answers = answer_views(output, run.get("trace") or {})
        elif isinstance(output, dict):
            fields = detail_fields(output, step.get("output_schema"))
        elif status == "ran" and step.get("type") != "tool":
            # A tool step's calls below already show each result, so only other steps print theirs.
            output_text = json.dumps(output, ensure_ascii=False, indent=1)
        calls = []
        for call in tool_calls or []:
            if call.get("step") == step_id:
                calls.append({**call, "input_text": json.dumps(call.get("input") or {}, ensure_ascii=False, indent=1)})
        outcomes.append(StepOutcome(
            id=step_id, type=step.get("type", ""), type_label=STEP_TYPE_LABELS.get(step.get("type", ""), ""),
            status=status, model=run.get("model") or step_model_label(step), duration=duration_text(run.get("duration_ms")),
            tokens=tokens_text(run), error=run.get("error") or "", fields=fields, answers=answers,
            tool_calls=calls, output_text=output_text,
        ))
    return outcomes


# ── a run's step grid ────────────────────────────────────────────────────────


@dataclass
class GridCell:
    step: str
    status: str

    @property
    def label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)


@dataclass
class GridRow:
    transcript_uuid: uuid.UUID
    persona: str
    goal: str
    judge: str
    verdict: str  # pass | fail | na | error
    cells: list[GridCell]


@dataclass
class GridColumn:
    id: str
    type: str
    type_label: str
    ran: int = 0
    skipped: int = 0
    errors: int = 0
    not_run: int = 0
    total_ms: int = 0
    timed: int = 0
    tokens: int = 0
    cost_usd: float = 0.0

    @property
    def avg_duration(self) -> str:
        return duration_text(self.total_ms / self.timed) if self.timed else ""

    @property
    def cost_label(self) -> str:
        if self.cost_usd <= 0:
            return ""
        return format_precise_usd(self.cost_usd)


@dataclass
class StepGrid:
    content_id: uuid.UUID
    slug: str
    name: str
    graph: DagGraph
    columns: list[GridColumn]
    rows: list[GridRow]


def build_step_grid(run: EvalRun, eval_id: uuid.UUID, verdict_status: Callable[[Any], str]) -> StepGrid:
    definition = EvalDefinition.objects.get(content_id=eval_id)
    if not definition.dag:
        raise EvalDefinition.DoesNotExist(f"{definition.slug} is not declared as steps")
    spec = definition.dag
    steps = dict(ordered_steps(spec))
    columns = {step_id: GridColumn(id=step_id, type=step.get("type", ""), type_label=STEP_TYPE_LABELS.get(step.get("type", ""), ""))
               for step_id, step in steps.items()}
    try:
        per_slot = parse_spec(spec).per_slot
    except SpecError:
        per_slot = frozenset(steps)
    # A step that doesn't depend on the judge slot ran once per conversation but is stored on
    # every slot's row, so its tokens and cost count only on the first row of each conversation.
    counted_shared: set[tuple[int, str]] = set()
    rows = []
    results = (run.results.filter(eval_definition=definition).exclude(status__in=["pending"])
               .select_related("transcript", "transcript__persona", "transcript__goal")
               .order_by("transcript__persona__slug", "transcript__goal__slug", "transcript__uuid", "vote_index"))
    for res in results:
        stored = (res.details or {}).get("steps") or {}
        cells = []
        for step_id in steps:
            run_info = stored.get(step_id) or {}
            status = run_info.get("status") or "not_run"
            column = columns[step_id]
            counter = {"ran": "ran", "skipped": "skipped", "error": "errors"}.get(status, "not_run")
            setattr(column, counter, getattr(column, counter) + 1)
            if isinstance(run_info.get("duration_ms"), (int, float)):
                column.total_ms += run_info["duration_ms"]
                column.timed += 1
            cells.append(GridCell(step=step_id, status=status))
            shared_key = (res.transcript_id, step_id)
            if step_id not in per_slot:
                if shared_key in counted_shared:
                    continue
                counted_shared.add(shared_key)
            usage = run_info.get("usage") or {}
            column.tokens += input_tokens(usage) + int(usage.get("output_tokens") or 0)
            column.cost_usd += step_cost(run_info) or 0.0
        tx = res.transcript
        rows.append(GridRow(
            transcript_uuid=tx.uuid, persona=(tx.persona.slug or str(tx.persona.uuid)[:8]) if tx.persona else "—",
            goal=(tx.goal.name or tx.goal.slug) if tx.goal else "(no goal)",
            judge=f"{res.judge_provider}/{res.judge_model}".strip("/") or "—", verdict=verdict_status(res), cells=cells,
        ))
    return StepGrid(content_id=definition.content_id, slug=definition.slug, name=definition.name or definition.slug,
                    graph=layout(spec), columns=list(columns.values()), rows=rows)
