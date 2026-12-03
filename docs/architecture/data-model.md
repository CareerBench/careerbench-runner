# Data model

Everything lives in one Postgres database. The domain models (content, targets,
jobs, transcripts, eval results) carry a public UUID plus `created_at` and
`updated_at`, and the models are the schema's description. `User` and the
API-key tables follow Django's own shapes, and an interface may use its target
row as the primary key (`OpenRouterAdvisor`, `AnthropicAdvisor`). Apps gain later migrations as the
schema changes.

## Entities

```
User, ToolServerToken (core)       Target ──< SyntheticJob ──< Transcript ──< Message
                                        ▲             │              │      ├──< TranscriptEvent
Persona ─────────────────────────────── │ ──────────── │ ──────────> │      └──< TranscriptMetadata
GoalDefinition ───────────────────────  │ ──────────── │ ──────────> │
EvalDefinition ──< EvalResult >── EvalRun ──────────────┘              │
                        │                                              │
                        └──────────────────────────────────────────────┘
JudgeBatch ──> EvalRun (batch-mode runs)
```

| Model | App | Holds |
|---|---|---|
| `User` | `core` | The project's own user model (Django `AbstractUser`); staff users see the Explorer, the docs and the admin, and launch from the Explorer only with the matching `add_` permission (superusers always) |
| `ToolServerToken` | `core` | The current OAuth access and refresh token of a tool server bound with `oauth` in `JUDGE_TOOL_SERVERS`, and the hash of the refresh token configured in the environment. Refreshes lock the row, because such servers spend a refresh token on use. Secrets: not in the admin |
| `Persona`, `GoalDefinition`, `EvalDefinition` | `content` | The bench content, upserted from the content repository by `content_id`; each row keeps `content_hash` (git tree hash) and `source_commit`. Goals also carry `external_refs`, advisor-side ids from the goal refs map, keyed the way the interface that reads them documents. Evals also carry `judge_config`, `validation_stats` and the gate's own `applicability_judge_config`; an eval declared as steps stores its `eval.yml`, with every file it names inlined, as `dag` |
| `Target` | `targets` | An advisor: `interface` (a registered `TargetInterface` key), `status`, `url`. A static target is only this row; an interface that provisions keeps its runtime in a model of its own, one-to-one with this row, and returns it as the target's `details` |
| `SyntheticJob` | `jobs` | One generation request: name, status, the target, `target_options` (per-job knobs the interface validated), the persona LLM snapshot, aggregated metrics |
| `Transcript` | `jobs` | One conversation: persona, goal, status and completion reason, `session_ref` (what the session recorded: advisor-side user, chat or agent session ids), token and cost totals, and the `persona_tree` / `goal_tree` hashes of the content loaded when the job was submitted. The persona and goal text itself is read when the conversation runs, so a `load-content` between submission and run makes the conversation use the new text under the old hashes (don't reload content while a job has queued or running conversations) |
| `Message` | `jobs` | Learner (`learner`) and advisor (`advisor`) turns in sequence |
| `TranscriptEvent` | `jobs` | What the advisor did between turns, when the interface reports it: tool use, tool results, thinking; never mixed into `Message` |
| `TranscriptMetadata` | `jobs` | Per advisor message timing: `ttft_ms`, `total_duration_ms`, `content_chunks`, token detail |
| `EvalRun` | `jobs` | One judging pass over a job: the judge panel snapshot, the applicability model, the judges of each eval and gate that brings its own (`eval_judges`, `gate_slots`), `judge_mode` (`sync` or `batch`), status, and the URL of each tool server its evals call (`tool_servers`, never a token) |
| `JudgeBatch` | `jobs` | One provider batch of a batch-mode run: provider, model, stage (`applicability` or `judge`), attempt, the provider's batch id, request counts |
| `EvalResult` | `jobs` | One transcript × eval × judge: applicability verdict, `passed`, reasoning, error flag, and the `eval_tree` hash judged with. For an eval declared as steps, `details` (each step's status, output, error and usage) and `tool_calls` (its steps' MCP tool calls) |

## Statuses

**Job and eval run:** `pending`, `in_progress`, `completed`, `failed`, `partial`.
`partial` means at least one sub-item completed and at least one failed.

**Transcript and eval result:** `pending`, `in_progress`, `completed`, `failed`.
A transcript also records a `completion_reason` (`persona_satisfied`, `max_messages`,
`worker_lost`, an advisor error reason, ...).

**Target:** `provisioning`, `ready`, `failed`, `torn_down`.
**Judge batch:** `open`, `ended`, `canceled`, `failed`.

## Metrics semantics

Aggregated job metrics sum **completed** transcripts only: `message_count`,
advisor `prompt_tokens` / `completion_tokens`, persona `persona_*_tokens`, and
`avg_ttft_ms` as the mean of per-transcript means. Unprefixed token fields are
the **advisor's** usage as reported by the target. `persona_prompt_tokens`,
`persona_completion_tokens`, `persona_cached_tokens`, and
`persona_reasoning_tokens` are the learner (persona) LLM. `total_cost` (advisor)
and `persona_total_cost` are recorded on transcripts. Prompt-cache writes count
in the prompt-token columns and in `cache_write_tokens` by side and TTL
(`{"persona": {"5m": n, "1h": n}, "advisor": {"5m": n, "1h": n}}`). The Explorer
shows costs as a split (learner vs AI coach) on dataset cards and conversation
pages; the public API still omits costs (token counts only). Advisor cost is
only what the target reported (OpenRouter's figure, Anthropic token price,
nothing for `echo`); many advisors return none. Either cost is null when it was
never recorded (an advisor that reported nothing, or a learner that ran before
per-turn learner tracking); the Explorer shows those as "unknown" rather than $0.

## Retention

Nothing is pruned automatically. Provisioned targets expire by TTL and are torn
down; their rows remain as provenance. Use the admin or SQL to delete.
