# Evals declared as steps

A judge prompt that reads the conversation, looks things up, and then counts, compares and
applies thresholds does all of it in one model call, arithmetic included, and the arithmetic
is where its verdicts drift between runs. An eval can instead be declared as a small graph of
**steps** in `eval.yml`, each step of the kind that suits it. The rubric's logic stays in the
content repo, in the eval's folder; the runner only knows the step types.

## Step types

| `type` | Runs | Use it for |
|---|---|---|
| `llm` | A prompt answered as JSON in the step's output schema by an Anthropic model, which may call the step's MCP tools through the connector | Judgment: does the eval apply, what did the advisor suggest, re-checking uncertain answers |
| `decision` | Typed questions to a decision model (Fastino by default): yes/no, one of a set of options, or a level; every answer comes back with a confidence | Classification among known options, such as which entry of a reference list a suggestion is |
| `python` | A pure function stored in the eval folder, standard library only, called in a worker thread with a timeout | Arithmetic and rules: shares, thresholds, rank rules |
| `tool` | One MCP tool, called by the runner itself with arguments taken from earlier steps, once or once per item of a list; no model | Lookups whose arguments are already known: an occupation search for each title, the reference list for a set of codes |

A decision model can't write text, count or call tools, and a python step can't read the
conversation, so keep reading and judgment in `llm` steps and move every number into a
`python` step. When an earlier step has already worked out exactly what to look up, a `tool`
step makes the call without a model choosing whether and how to.

## The format

The content repo's `evals/README.md` documents `eval.yml` and the step files in full; in
short:

```yaml
id: <uuid>
name: ...
status: published
judge_config: {type: single, model: anthropic/claude-opus-5-5, effort: medium}
steps:
  applicability: {type: llm, model: anthropic/claude-opus-5-5, prompt: prompts/applicability.md,
                  tools: [{server: occupation_reference, allow: [find_occupation]}],
                  output: output_schemas/applicability.json}
  related:       {type: tool, needs: [applicability], when: {ref: steps.applicability.output.applicable, eq: true},
                  server: occupation_reference, tool: related_occupations,
                  arguments: {code: steps.applicability.output.code, limit: 10}}
  suggestions:   {type: llm, needs: [applicability], when: {ref: steps.applicability.output.applicable, eq: true},
                  prompt: prompts/suggestions.md, output: output_schemas/suggestions.json}
  lookups:       {type: tool, needs: [suggestions], server: occupation_reference, tool: find_occupation,
                  for_each: {in: steps.suggestions.output.titles, as: title},
                  arguments: {query: "{{title.query}}"}}
  reference:     {type: python, needs: [related], function: functions/reference.py:reference,
                  input: {results: steps.related.tool_results.related_occupations}, ...}
  match:         {type: decision, needs: [suggestions, reference], decision: decisions/match.json, ...}
  score:         {type: python, needs: [match, reference], function: functions/score.py:score, ...}
verdict:
  applicable: steps.score.output.gradable
  passed: steps.score.output.passed
  reasoning: [steps.score.output.rule, steps.applicability.output.reasoning]
```

- **References** are dotted paths: `transcript`, `steps.<id>.output.<path>`, and
  `steps.<id>.tool_results.<tool>`, everything that tool returned when that llm or tool step
  called it, parsed, one entry per call. A later step gets reference data exactly as the
  server sent it, without a model copying it.
- **Tool steps** name a `server`, one `tool` and its `arguments`. Each argument is a
  reference, a literal, or (with `for_each`) a template like `"{{title.query}}"` filled from
  the current item; a template that is only `{{...}}` keeps the value's type. `for_each:
  {in: <reference to a list>, as: <name>}` makes one call per item, in order, all over one
  session; an empty or null list makes no call. The output is the parsed result (JSON when
  the tool returned JSON, else its text), or with `for_each` a list of `{item, result}`, so a
  later step can tell which result answers which item; `tool_results.<tool>` is the results
  alone, one per call. A call whose result is an error fails the step.
- **Conditions** (`when`): `{ref, eq | ne | lt | le | gt | ge | in: value}` or `all` / `any`.
  A false condition skips the step and its output is null; a condition on a null value is
  false (only `eq: null` holds), so steps conditioned on a skipped step are skipped too.
- **The verdict** maps references to `applicable`, `passed` and `reasoning`. A null or false
  `applicable` makes the result not applicable; `reasoning` may list references, and the first
  non-null one is used.

## How the runner runs one

1. **Loading.** `load_content` reads `eval.yml` and inlines every file it names (prompts,
   decision files, function sources, output schemas) into `EvalDefinition.dag`, after checking
   the step graph: known needs, no cycles, references to ancestors only, tool results from an
   llm step allowed to call that tool or a tool step that calls it, a tool step's `for_each`
   name used only in its own templates. The eval's `content_hash` is its folder's git tree
   hash, so every file is pinned.
2. **Submission.** A named eval that can't run here rejects the run, and a run of all evals
   leaves it out: a tool server (of an llm or a tool step) not bound in `JUDGE_TOOL_SERVERS`, a decision step whose
   provider is unknown or not configured (`FASTINO_API_KEY` for Fastino), a python step while `DAG_PYTHON_STEPS_ENABLED` is off, or llm steps that
   run on the judge slots' models while a judge isn't Anthropic.
3. **Each pair.** `judge_config` still defines the judge slots, one result row each. Steps
   that don't depend on a slot's model (an llm step with a pinned `model`, and decision,
   python and tool steps that only depend on such steps) run once and are shared by every slot; an llm
   step without `model` runs on each slot's model, and so does everything after it. Within a
   slot, steps whose needs are done run concurrently.
4. **Recording.** Each row stores its verdict, `details.steps` (every step's type, status,
   model, output, error and token usage), its tool calls tagged with their step, and the token
   totals and cost, with prompt-cache reads and writes counted apart so each is priced at its
   own rate. A step shared by every slot is one call, so its tokens and cost count on
   the first slot's row only. The first failed step stops the slot and makes its row an error that names the
   step.

These evals always run synchronously, also inside a batch run: their steps can't be batched.

## Decision providers

Decision steps call a decision-model interface (`BaseDecisionClient` in
`llm/decision_base.py`: answer typed questions about a state, each answer with its
confidence), never a provider directly. A step that names a `model` as `vendor/model` runs on
that vendor's client; one that names none runs on `DECISION_MODEL` at
`DAG_DECISION_PROVIDER`. `llm/decision_factory.py` maps a provider name to its client and
rejects names it doesn't know. Fastino is the one implementation today; another provider is a
new subclass plus a line in the factory.

## Python steps are trusted code

Python steps run in the runner's process, with its environment. Anyone who can merge to the
content repo can run code here, so review them like code. `DAG_PYTHON_STEPS_ENABLED=0` turns
them off for a deployment that runs content it doesn't control; such evals are then rejected
with the reason. `DAG_PYTHON_TIMEOUT_S` bounds a step's run, and its row becomes an error,
but the function's thread can't be stopped, so keep functions pure and fast. The content
repo's CI runs each function's golden cases.

## In the Explorer

- **The Dynamic catalogue** (Criteria, then Dynamic, in the sidebar; `/bench/dynamic-evals/`)
  lists these evals apart from the judge-prompt ones, each card counting its steps by type.
- **The eval's page** draws the steps as a graph, left to right by dependency and tinted by
  type (LLM call, decision model, Python function, tool call), then a card per step: its
  model, whether it runs once per conversation or per judge, what it needs, its condition,
  its inputs, its prompt, decision questions, function source or tool call and arguments,
  and the fields it returns.
- **A result** (click a verdict on a conversation) shows, per judge, the same graph coloured
  by what happened to each step: ran, skipped, failed, or never ran because an earlier one
  failed. Each step's card has its model, time and tokens, its output, a decision step's
  answers with their confidence (uncertain ones flagged), its error and its tool calls.
- **The step grid** (`/runs/<run>/evals/<eval>/steps/`) shows the eval across a run: one row
  per conversation and judge, one square per step, the verdict at the end, and per step how
  many ran, were skipped or failed and how long they took. A square opens that result at
  that step. The run's Criteria detail tab marks these evals with a `steps` badge; the step grid is
  linked from their definition and results.

## Authoring

`manage.py run_eval_dag <slug> --transcript <uuid> [--until <step>] [--model <vendor/model>]`
runs an eval on one stored conversation and prints every step's output, tool calls and
tokens, then the verdict. It writes nothing. Load the content after each change, then run it
on a few conversations.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `DAG_DECISION_PROVIDER` | `fastino` | Decision-model provider of decision steps that don't name a model |
| `DECISION_MODEL` | `fastino/glide` | Model of decision steps that don't name one, sent to that provider |
| `FASTINO_API_KEY` | (empty) | Required for decision steps on Fastino |
| `FASTINO_BASE_URL` | `https://api.fastino.ai` | |
| `DECISION_TIMEOUT_S` | `60` | Per decision request |
| `DAG_PYTHON_STEPS_ENABLED` | `1` | `0` rejects evals with a python step |
| `DAG_PYTHON_TIMEOUT_S` | `30` | Per python step |
| `DAG_TOOL_TIMEOUT_S` | `30` | Per call of a tool step (a `for_each` step gets this times its number of calls, attempts, and retry backoff) |
| `DAG_TOOL_MAX_ATTEMPTS` | `3` | Attempts per tool-step MCP call on transport/protocol failures; soft `is_error` results are not retried. `1` disables retries |
| `DAG_TOOL_RETRY_BACKOFF_S` | `1` | Initial backoff seconds before a tool-step MCP retry; doubles each attempt |
| `DAG_TOOL_RETRY_BACKOFF_MAX_S` | `30` | Cap on that backoff |
| `DAG_TOOL_CALL_PACE_S` | `0.5` | Seconds between the calls of a `for_each` tool step that reach the server; `0` disables |
| `DAG_TOOL_CACHE_TTL_S` | `86400` | Seconds a tool step's result is reused for the same call, for tools the server's binding lists in `cache_tools` ([Tool servers](tool-servers.md)); `0` disables |
| `DAG_MAX_STEPS` | `20` | Most steps an `eval.yml` may declare |
