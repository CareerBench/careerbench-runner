"""Run one conversation through an eval's steps, for every judge slot, and map the outputs to verdicts.

Steps run in dependency order; steps whose needs are done run concurrently. A step whose
``when`` is false is skipped (output null). The first failed step stops that slot's run and
makes its row an error. Steps that don't depend on a judge slot's model (pinned llm steps,
decision, python and tool steps over them) run once and are shared by every slot.

Each step is priced on the model it ran on, so a pinned step costs what its own model costs,
not what the judge slot's model would.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from careerbench_runner.evals.dag.refs import as_text, holds, resolve, step_inputs
from careerbench_runner.evals.dag.spec import Spec
from careerbench_runner.evals.dag.steps import Slot, StepError, registry
from careerbench_runner.evals.token_updates import cost_for_usage
from careerbench_runner.llm.cost import pricing_for
from careerbench_runner.llm.usage import LLMUsage, usage_from_batch_dict

logger = logging.getLogger(__name__)

RAN, SKIPPED, ERROR = "ran", "skipped", "error"


def price_step(model: str, usage: dict[str, int]) -> tuple[float, bool]:
    """USD for one step's tokens on ``model`` (``vendor/model``), and whether that model has no price on file.

    Decision models (Fastino) aren't in the price table, so their steps come back unpriced.
    """
    tokens = usage_from_batch_dict(usage)
    if tokens == LLMUsage():
        return 0.0, False
    _vendor, _slash, bare_model = model.rpartition("/")
    if pricing_for(bare_model) is None:
        return 0.0, True
    return cost_for_usage(tokens, bare_model), False


@dataclass
class StepRun:
    type: str
    status: str
    model: str = ""
    output: Any = None
    error: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: dict[str, list[Any]] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    duration_ms: int | None = None
    trace: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    unpriced: bool = False  # it used tokens on a model with no price on file, so cost_usd is 0

    def stored(self) -> dict[str, Any]:
        stored = {"type": self.type, "status": self.status, "model": self.model, "output": self.output,
                  "error": self.error, "usage": self.usage, "duration_ms": self.duration_ms,
                  "cost_usd": self.cost_usd, "unpriced": self.unpriced}
        if self.trace:
            stored["trace"] = self.trace
        return stored


@dataclass
class DagOutcome:
    """One judge slot's run: the verdict, or the error that stopped it, and every step.

    ``shared`` names the steps every slot shares. They ran once, so only one slot's row should
    carry their tokens and cost: pass ``include_shared`` to ``usage`` and ``cost`` for that row.
    """

    applicable: bool
    passed: bool | None
    reasoning: str
    steps: dict[str, StepRun]
    error: str = ""
    shared: frozenset[str] = frozenset()

    def details(self) -> dict[str, Any]:
        steps = {}
        for step_id, run in self.steps.items():
            stored = run.stored()
            if step_id in self.shared:
                # Every slot's row repeats a shared step; the flag lets totals count it once.
                stored["shared"] = True
            steps[step_id] = stored
        return {"steps": steps}

    def tool_calls(self) -> list[dict[str, Any]]:
        return [{**call, "step": step_id} for step_id, run in self.steps.items() for call in run.tool_calls]

    def billed_steps(self, include_shared: bool) -> list[StepRun]:
        billed = []
        for step_id, run in self.steps.items():
            if step_id in self.shared and not include_shared:
                continue
            billed.append(run)
        return billed

    def usage(self, *, include_shared: bool) -> LLMUsage:
        total = LLMUsage()
        for run in self.billed_steps(include_shared):
            total = total + usage_from_batch_dict(run.usage)
        return total

    def cost(self, *, include_shared: bool) -> float:
        total = 0.0
        for run in self.billed_steps(include_shared):
            total += run.cost_usd
        return total


async def run_pair(spec: Spec, transcript: str, slots: list[Slot], eval_version: str) -> list[DagOutcome]:
    """Every slot's outcome for one conversation; shared steps run once."""
    shared_ids = [step_id for step_id in spec.steps if step_id not in spec.per_slot]
    shared_context: dict[str, Any] = {"transcript": transcript, "steps": {}}
    shared_runs: dict[str, StepRun] = {}
    await run_steps(spec, shared_ids, shared_context, shared_runs, slots[0], eval_version)

    async def one_slot(slot: Slot) -> DagOutcome:
        context = {"transcript": transcript, "steps": dict(shared_context["steps"])}
        runs = dict(shared_runs)
        if not any(run.status == ERROR for run in runs.values()):
            await run_steps(spec, [s for s in spec.steps if s in spec.per_slot], context, runs, slot, eval_version)
        ordered = {step_id: runs[step_id] for step_id in spec.steps if step_id in runs}
        outcome = verdict(spec, context, ordered)
        outcome.shared = frozenset(shared_ids)
        return outcome

    return list(await asyncio.gather(*(one_slot(slot) for slot in slots)))


async def run_steps(
    spec: Spec, step_ids: list[str], context: dict[str, Any], runs: dict[str, StepRun], slot: Slot, eval_version: str
) -> None:
    pending = list(step_ids)
    while pending:
        if any(run.status == ERROR for run in runs.values()):
            return
        ready = [step_id for step_id in pending if all(need in runs for need in spec.steps[step_id].needs)]
        if not ready:
            raise RuntimeError(f"steps {pending} wait on steps that never ran")
        done = await asyncio.gather(*(run_step(spec, step_id, context, slot, eval_version) for step_id in ready))
        for step_id, run in zip(ready, done, strict=True):
            runs[step_id] = run
            context["steps"][step_id] = {"output": run.output if run.status == RAN else None, "tool_results": run.tool_results}
        pending = [step_id for step_id in pending if step_id not in ready]


async def run_step(spec: Spec, step_id: str, context: dict[str, Any], slot: Slot, eval_version: str) -> StepRun:
    step = spec.steps[step_id]
    if not holds(step.when, context):
        return StepRun(type=step.type, status=SKIPPED)
    inputs = step_inputs(step, context)
    started = time.perf_counter()

    def elapsed() -> int:
        return round((time.perf_counter() - started) * 1000)

    try:
        result = await registry.get(step.type).run(step, inputs, context["transcript"], slot, eval_version)
    except StepError as exc:
        # A failed llm step can still have spent tokens (a tool loop that never answered); bill them.
        attempted_model = step.model or f"{slot.provider}/{slot.model}"
        cost, unpriced = price_step(attempted_model, exc.usage)
        return StepRun(type=step.type, status=ERROR, error=str(exc), output=exc.output, tool_calls=exc.tool_calls,
                       usage=exc.usage, duration_ms=elapsed(), cost_usd=cost, unpriced=unpriced)
    except Exception as exc:  # noqa: BLE001 - recorded on the row
        logger.exception("DAG step %s failed", step_id)
        return StepRun(type=step.type, status=ERROR, error=f"step {step_id!r}: {exc!r}", duration_ms=elapsed())
    cost, unpriced = price_step(result.model, result.usage)
    return StepRun(type=step.type, status=RAN, model=result.model, output=result.output, tool_calls=result.tool_calls,
                   tool_results=result.tool_results, usage=result.usage, duration_ms=elapsed(), trace=result.trace,
                   cost_usd=cost, unpriced=unpriced)


def verdict(spec: Spec, context: dict[str, Any], runs: dict[str, StepRun]) -> DagOutcome:
    failed = next((run for run in runs.values() if run.status == ERROR), None)
    if failed is not None:
        return DagOutcome(applicable=True, passed=None, reasoning=failed.error, steps=runs, error=failed.error)
    declared = spec.verdict
    reasoning_refs = declared["reasoning"] if isinstance(declared["reasoning"], list) else [declared["reasoning"]]
    reasoning = next((as_text(value) for value in (resolve(ref, context) for ref in reasoning_refs) if value is not None), "")
    applicable = resolve(declared["applicable"], context) if "applicable" in declared else True
    if applicable is None or applicable is False:
        return DagOutcome(applicable=False, passed=None, reasoning=reasoning, steps=runs)
    passed = resolve(declared["passed"], context)
    if not isinstance(passed, bool):
        error = f"verdict: passed is {passed!r}, not true or false"
        return DagOutcome(applicable=True, passed=None, reasoning=error, steps=runs, error=error)
    return DagOutcome(applicable=True, passed=passed, reasoning=reasoning, steps=runs)
