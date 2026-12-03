# API guide

Base path: `/api/`. Auth on all routes: `Authorization: Api-Key <key>`. Keys are full-access or read-only:
read-only keys (`manage.py create_api_key <name> --read-only`, or "Read-only API keys" in the
admin) may call `GET`, `HEAD` and `OPTIONS` only; any other method returns **403**.

Full request/response schemas: **Swagger** at `/api/docs`. In Swagger, paste the key into
**Authorize** as `Api-Key <key>`. From a shell, `just apikey-create <name>` prints an
`export RUNNER_API_KEY='...'` line, and the curl examples send
`-H "Authorization: Api-Key $RUNNER_API_KEY"`. `RUNNER_API_KEY` is only a shell variable:
the runner never reads it, it only sees the header.

The Explorer's Targets, Synthetic data and Evaluations pages do the same things as the target,
job and evaluate-job endpoints, behind the staff login and with no API key ([Your first job](../operations/first-job.md)).

## Personas

### List personas

`GET /api/user-persona`

Query params:

- `random=true`: random order  
- `number_of_personas=N`: limit (use with `random`)  
- `geography=...`: filter  

Personas are inserted via `just load-content` (content repo). There is no create/turn HTTP API.

### List goals

`GET /api/goals` → published goals: `goal_id` (content-repo id for `goal_ids`), `slug`, `name`, `description`, `external_refs`, `content_hash`. `external_refs` holds advisor-side ids copied from an optional goal refs map (the YAML at `GOAL_REFS_PATH`, `goals: {slug: {key: value}}`); an interface that needs one documents its key, and it is `{}` for goals with no entry.

## Targets

A **target** is the advisor endpoint a job talks to. Every job points at exactly one.

`GET /api/targets` (optional `interface=`, `status=` filters) · `GET /api/targets/{target_id}` · `POST /api/targets` → **201** (static) or **202** (provisioning) · `DELETE /api/targets/{target_id}[?force=true]` → **202** / **409**

Static target (an endpoint you run yourself):

```json
{ "name": "advisor-staging", "interface": "my_advisor", "url": "https://staging.advisor.example/api/" }
```

Provisioned target (an interface that starts its own runtime takes `options` in its shape):

```json
{ "name": "variant-a", "interface": "my_advisor",
  "options": { "provisioner": "docker", "content_ref": "feature/tighter-playbooks", "ttl_minutes": 240 } }
```

| Field | Notes |
|-------|--------|
| `interface` | A registered interface key; `GET /api/targets/interfaces` describes each. A plain checkout has `echo`, `openrouter` and `anthropic` ([Targets](../concepts/targets.md) has their options) |
| `url` | Static targets: the advisor's endpoint, `ready` at once. Empty when the interface provisions |
| `options` | Interface-specific; empty for a static target. Interfaces that provision nothing reject what they do not know (**400**); one that provisions may answer **429** when it has reached its own capacity |
| `status` | `provisioning` → `ready` (with `url`) or `failed`. Jobs are only accepted for `ready` targets. `torn_down` after `DELETE` or the interface's TTL |
| `details` | What the interface knows beyond the row (a provisioned runtime's pinned content, image, handle, expiry, error); `null` for static targets |

`DELETE` marks the target `torn_down` immediately and the interface removes what it started asynchronously. It is **409** while the target has pending or running transcripts unless `force=true`, and **400** for the default target.

The default target is created on first use from the default interface's `default_target()` (`echo` in a plain checkout). Jobs that omit `target_id` use it; a deployment whose interfaces set no default answers such jobs with **400**.

## Submit synthetic job

`POST /api/generate-synthetic-data` → **202** or **429** (concurrency) or **400** (validation).

This starts paid work at once: every learner turn calls the persona model, every advisor
reply calls the target's model (except `echo`), and `auto_evaluate`, `true` by default here,
calls the judges when the job finishes. The API cannot ask for confirmation; the Explorer's
Generate a synthetic dataset page shows who will bill you before anything runs.

```json
{
  "job_name": "eval-run-2025-05",
  "persona_ids": ["550e8400-e29b-41d4-a716-446655440000"],
  "goal_ids": ["c069ef1a-f02d-4972-a2fa-bcc223e655b7"],
  "multiplier": 1,
  "target_id": "6f0b2a4e-2d7c-5a1e-9b3f-0c8d1e2f3a40",
  "target_options": { "prefix": "Advisor says:" },
  "persona_llm": {
    "provider": "anthropic",
    "model_identifier": "claude-sonnet-4-6",
    "temperature": 0.7
  },
  "auto_evaluate": true,
  "eval_ids": ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"],
  "judges": [
    {"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "low"}
  ],
  "applicability_model": "claude-haiku-4-5",
  "applicability_provider": "anthropic",
  "judge_mode": "batch"
}
```

That example's `target_options` is `echo`'s, the only shipped interface with per-job
options; the target behind `target_id` must be an `echo` target for it to pass. `openrouter`
and `anthropic` targets take none (their model and prompt are fixed on the target), so leave
the field out for them.

| Field | Notes |
|-------|--------|
| `persona_ids` | Service persona `uuid` **or** content-repo `content_id`. Omit / null / `[]` = **all** loaded personas |
| `goal_ids` | Content-repo goal ids. Omit / null / `[]` = **all** published goals. The interface validates them (one that needs an advisor-side id per goal answers **400** naming the goals that lack it) |
| `multiplier` | Repeat each persona×goal combo N times (≥ 1) |
| `target_id` | Optional. Target uuid from `GET /api/targets`. Omit for the default target. **404** if unknown, **400** if the target is not `ready`. The job runs on the queue its interface declares |
| `target_options` | Optional. Per-job knobs in the target interface's shape, validated by it (**400** otherwise); interfaces with no knobs accept none. `echo` takes `{"prefix": "..."}`. The Explorer labels runs by what the interface says about the options (a pinned model, say) |
| `persona_llm` | Optional. Persona roleplay LLM for this job: `{provider, model_identifier, temperature, effort}`; `effort` is `low`, `medium`, `high` or `none` (no reasoning), omitted = the Anthropic thinking settings, stored resolved; `provider` is `anthropic`, or `openrouter` with an OpenRouter model id (checked against OpenRouter's model list; an unknown id is a 400). Omit = `PERSONA_*` settings. Stored on the job either way |
| `auto_evaluate` | Optional, default `true`: when generation finishes, an eval run starts automatically (plus whatever checks apps hook onto job completion). `false` = manual: run `POST /api/evaluate-job` yourself |
| `eval_ids` | Optional. Content-repo eval ids for that eval run. Omit / null / `[]` = all published evals |
| `judges` | Optional. Panel for that eval run, one model per provider: `{provider, model_identifier, effort?}`. It must include an `anthropic` judge; `openai` and `vertexai` are allowed only as optional additional judges (**400** otherwise). `effort` is Anthropic only (`low`, `medium`, `high`) and turns on adaptive thinking at that effort. Omit / null / `[]` = `JUDGE_PANEL` |
| `applicability_model`, `applicability_provider` | Optional. The run's applicability model; `applicability_provider` must be `anthropic`. An eval's own gate (the `judge_config` in its `applicability.md`) is not limited to it. Omit = `APPLICABILITY_LLM` / `APPLICABILITY_LLM_PROVIDER` |
| `judge_mode` | Optional. `sync` or `batch`; omit = `JUDGE_MODE` |

Those eval fields are stored on the job as `eval_spec` even when `auto_evaluate` is false. A later `POST /api/evaluate-job` that omits them uses the snapshot; fields you do send on evaluate-job win.

Expansion: one chat per `(persona × goal × multiplier)`, all against the job's target. The 202 body and `GET /retrieve-synthetic-data` echo the target as `{ target_id, name, interface, url }`, the stored `target_options`, `auto_evaluate`, and `eval_spec`. Conversation guidance is the goal body.

## Resume incomplete chats

`POST /api/resume-synthetic-job` → **202** / **400** / **404** / **429**

```json
{ "synthetic_job_id": "<uuid>" }
```

Resets chats in `pending` | `in_progress` | `failed` (wipes messages, `session_ref` and metrics), sets them back to `pending`, re-dispatches workers. Completed chats are left alone. Returns `{ synthetic_job_id, status, transcripts_reset, transcripts_total }`. Every reset chat runs, and is billed, again from the start. The Explorer's job page has the same action ("Resume failed conversations") with a cost review first.

## Poll job results

`GET /api/retrieve-synthetic-data?synthetic_job_id=<uuid>&page=1&page_size=50&include_messages=false`

## List jobs

`GET /api/synthetic-jobs?target_id=<uuid>&status=<pending|in_progress|completed|failed|partial>&page=1&page_size=50`

Newest first. Each item carries `target`, `target_options`, and per-status transcript `totals`. `page_size` is capped at 200.

## Transcript detail

`GET /api/transcripts/{transcript_uuid}?include_messages=true&include_events=false` → one transcript with `synthetic_job_id`, `session_ref` (what the session recorded on the advisor's side: user, chat or agent session ids), metrics, ordered `messages` (`learner` / `advisor`), and with `include_events=true` the advisor's `events` (`tool_use`, `tool_result`, `thinking`, `system`; when the interface reports them, each linked to its turn's `advisor` by `message_uuid`). **404** if unknown. Use it to read the conversation behind a failing eval result.

## Evaluate a job

`POST /api/evaluate-job` → **202** / **429** / **400`

Multi-panel LLM-as-judge. See [Bench content and evals](../concepts/evals-and-content.md), and [Dynamic evals](../dynamic-evals/overview.md) for evals declared as steps.

| Field | Notes |
|-------|--------|
| `eval_run_name`, `synthetic_job_id` | Required. Only the job's completed transcripts are judged |
| `eval_ids`, `transcript_uuids` | Subsets; omit for all published evals / all completed transcripts. An eval that can't run on this deployment (a tool server not bound in `JUDGE_TOOL_SERVERS`, a decision step on an unknown or unconfigured decision provider (Fastino without `FASTINO_API_KEY`), a python step while `DAG_PYTHON_STEPS_ENABLED` is off, a non-Anthropic judge for llm steps that run on the judges' models) is **400** when named here and left out when all evals were asked for |
| `judges`, `applicability_model`, `applicability_provider` | The panel (one model per provider, an `anthropic` judge required, `openai` and `vertexai` only as optional additional judges) and the run's applicability model (`anthropic` only; an eval's own `applicability.md` gate can use other judges). Each judge may carry `effort` (`low`/`medium`/`high`, Anthropic only). Omit: the job's `eval_spec` if it stored those fields, else `JUDGE_PANEL` / `APPLICABILITY_LLM` |
| `judge_mode` | `sync` or `batch`. Omit: the job's `eval_spec`, else `JUDGE_MODE`. `sync`: one judge call per pair as it is dispatched, verdicts in minutes at full price. `batch`: the providers' Batch API, one batch per provider and model per stage (applicability first, then the judges of every pair that passed), polled by beat every `JUDGE_BATCH_POLL_S`; up to a day, usually well under an hour, half price, separate rate limits. A provider without a batch client (every vendor reached through OpenRouter) is served synchronously inside the same run, and so are evals declared as steps (their steps can't be batched). Requests the provider fails or expires are resubmitted once; invalid ones become error rows |

`GET /api/retrieve-eval-run?eval_run_id=<uuid>&page=1&page_size=50`

Each result item has `passed` (bool|null), `error` (bool), `applicable`, and for batch-judged rows the
`prompt_tokens` and `completion_tokens` the provider reported. Evals declared as steps add `details`
(`steps`: each step's type, status, model, output, error and usage) and `tool_calls` (each
`{step, server, tool, input, result, is_error}`, the result cut to 4,000 characters). The run carries `judge_mode`, `tool_servers` (the
URL of each tool server its evals called, never a token) and, for batch runs, `batches`: one entry per provider, model,
stage and attempt with the provider's batch id, status (`open`, `ended`, `canceled`, `failed`) and
request counts.

`POST /api/eval-runs/{eval_run_id}/cancel` → **202** / **404** / **409**

Stops a running eval run in either mode: open provider batches are canceled, every pair still
pending or in progress is closed as an error with reasoning `Canceled`, and the run settles
(`partial` or `failed`). Synchronous pairs a worker has already picked up finish on their own.
**409** once the run is terminal.

## List eval runs

`GET /api/eval-runs?synthetic_job_id=<uuid>&status=<...>&page=1&page_size=50`

Newest first, with the same `totals` block as `GET /retrieve-eval-run` (`tasks_total`, `passed`, `failed`, `not_applicable`, `errors`).

## Compare eval runs

`GET /api/compare?eval_run_ids=<a>,<b>[,<c>]&baseline=<a>&goal_ids=<g1>,<g2>&sort=divergent&include_deterministic=false`

Same numbers as the Explorer compare view, as JSON.

| Field | Notes |
|-------|--------|
| `eval_run_ids` | 2 to 3 comma-separated eval run uuids. **400** otherwise, **404** if any is unknown |
| `baseline` | One of `eval_run_ids`; defaults to the first |
| `goal_ids` | Optional comma-separated goal content ids to restrict the scope; unknown ids are ignored and the applied list is echoed back |
| `sort` | `divergent` (default) · `pass_asc` · `pass_desc` · `name` |
| `include_deterministic` | Also return the engineering metrics rows (formatting, URL validity, tool calls, latency) |

Response: `columns` (one per run, baseline first: overall `pass_pct`, `delta_pp`, `better` / `worse` / `flat` eval counts, `judged`, `duration_seconds`, `target`), `rows` (one per eval: `cells` aligned with `columns`, each with `pass_pct`, `delta_pp`, `judged`, `not_applicable`), and `deterministic`.

`judged` is the n behind a `pass_pct`. When a candidate's `judged` moved by more than `COMPARE_APPLICABILITY_DRIFT_THRESHOLD` (default 10 %) relative to the baseline, the cell and the row carry `applicability_drift: true`. A pass-rate delta on a drifting denominator is not a like-for-like comparison; read it with the counts.

## Typical flow

```
1. just load-content
2. GET /user-persona, GET /goals, GET /targets, GET /evals   (ids for the payload)
3. POST /generate-synthetic-data  (persona_ids × goal_ids, optional target_id, optional eval knobs)
4. Poll /retrieve-synthetic-data until terminal
   (optional: POST /resume-synthetic-job if chats stuck/failed)
5. If auto_evaluate was false: POST /evaluate-job (omitted eval fields fall back to the job's eval_spec)
6. Poll /retrieve-eval-run
7. GET /compare?eval_run_ids=<baseline>,<this run>   (deltas per eval)
```

## Errors

| HTTP | Meaning |
|------|---------|
| 401 | Missing or invalid API key |
| 403 | Read-only API key on a write route |
| 400 | Unknown persona/goal, empty selection, nothing to resume, target not ready, an eval that can't run on this deployment, malformed compare params, etc. |
| 404 | Unknown job, eval_run, transcript, or target id |
| 429 | A queue's admission cap is reached (`MAX_CONCURRENT_<QUEUE>`, e.g. `MAX_CONCURRENT_GEN`, `MAX_CONCURRENT_EVAL`); body names the `queue` |
