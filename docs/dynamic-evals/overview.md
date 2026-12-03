# Dynamic evals

A classic eval judges from two things: the transcript and the rubric in its `judge.md`, in
one model call that returns `passed` and `reasoning`. A **dynamic eval** is declared as a
small graph of **steps** in an `eval.yml` instead. It is the shape to use when a rubric needs
more than one call can do reliably:

- **Outside data.** The verdict depends on data fetched while judging, such as a directory of
  related occupations to check the advisor's suggestions against. An `llm` step calls tools on
  an MCP server, and later steps read what the tools returned.
- **Arithmetic and rules.** Shares, thresholds and rank rules done by a model drift between
  runs. A `python` step does them the same way every time.
- **Classification among known options.** Which entry of a reference list a suggestion is.
  A `decision` step asks a decision model and gets each answer with a confidence, so an `llm`
  step can re-check only the uncertain ones.
- **A record of the working.** Every step's output is stored with the result, so a reviewer
  can see which step a verdict turned on.

A dynamic eval is still just content: the steps, their prompts, decision files, functions and
output schemas live in the eval's folder in the content repo. The runner knows only the step
types; a new rubric never needs runner code.

## The building blocks

| Where | Piece | What it is |
|---|---|---|
| Content repo | `eval.yml` | The steps, how they connect, each step's model and files, and the verdict |
| Content repo | `prompts/`, `decisions/`, `functions/`, `output_schemas/`, `tests/` | Each step's prompt, decision questions or Python function, the JSON Schema of its output, golden cases |
| Content repo | `evals/_schemas/content/tool_servers.yml` | The servers a step may name and the tools each offers; no URLs or secrets |
| Deployment | `JUDGE_TOOL_SERVERS` | Binds each server name to a URL and a static token or an OAuth refresh token |
| Deployment | `DAG_DECISION_PROVIDER` and its key (`FASTINO_API_KEY` for Fastino), `DAG_PYTHON_STEPS_ENABLED` | What decision and python steps need |
| Runner | `evals/dag/` | Reads and checks the spec, runs the steps, maps their outputs to the verdict |
| Runner | `llm/decision_base.py`, `llm/decision_factory.py` | The decision-model interface decision steps call, and the factory that picks its provider (Fastino today) |
| Runner | `evals/tool_servers.py`, `evals/tool_auth.py` | Resolves bindings and keeps tokens live (OAuth tokens refreshed under a lock, the rotated refresh token in `ToolServerToken`) |
| Runner | `EvalResult`, `EvalRun` | `details.steps` and `tool_calls` per result; each tool server's URL per run |

## What is pinned, and what isn't

The eval's content hash pins every file in its folder; the run records each tool server's
URL. The server's data is not pinned, so the same transcript can score differently once that
data changes. And `llm` and `decision` steps are models: two runs can read the same
conversation differently. Compare runs against the same server, and read the stored steps and
tool calls when a result moves.

## Next

- [Evals declared as steps](dags.md): the `eval.yml` format, how the runner runs one, the
  Explorer views and the authoring command.
- [Tool servers](tool-servers.md): declaring tools, binding servers (static and OAuth), how
  an `llm` step reaches them, what is checked and recorded.
