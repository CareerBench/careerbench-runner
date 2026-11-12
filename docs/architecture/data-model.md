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
| `Persona`, `GoalDefinition`, `EvalDefinition` | `content` | The bench content, upserted from the content repository by `content_id`; each row keeps `content_hash` (git tree hash) and `source_commit`. Goals also carry `external_refs`, advisor-side ids from the goal refs map, keyed the way the interface that reads them documents. Evals also carry `judge_config`, the gate's own `applicability_judge_config`, `validation_stats`, the `tools` each prompt may call (`judge_tools`, `applicability_tools`) and their `output_schema` when the judge returns a structured output |
| `Target` | `targets` | An advisor: `interface` (a registered `TargetInterface` key), `status`, `url`. A static target is only this row; an interface that provisions keeps its runtime in a model of its own, one-to-one with this row, and returns it as the target's `details` |
| `SyntheticJob` | `jobs` | One generation request: name, status, the target, `target_options` (per-job knobs the interface validated), the persona LLM snapshot, aggregated metrics |
| `Transcript` | `jobs` | One conversation: persona, goal, status and completion reason, `session_ref` (what the session recorded: advisor-side user, chat or agent session ids), token and cost totals, and the `persona_tree` / `goal_tree` hashes of the content loaded when the job was submitted. The persona and goal text itself is read when the conversation runs, so a `load-content` between submission and run makes the conversation use the new text under the old hashes (don't reload content while a job has queued or running conversations) |
| `Message` | `jobs` | Learner (`learner`) and advisor (`advisor`) turns in sequence |
| `TranscriptEvent` | `jobs` | What the advisor did between turns, when the interface reports it: tool use, tool results, thinking; never mixed into `Message` |
| `TranscriptMetadata` | `jobs` | Per advisor message timing: `ttft_ms`, `total_duration_ms`, `content_chunks`, token detail |
| `EvalRun` | `jobs` | One judging pass over a job: the judge panel snapshot, the applicability model, the judges of each eval and gate that brings its own (`eval_judges`, `eval_gates`), `judge_mode` (`sync` or `batch`), status, and the URL of each tool server its evals call (`tool_servers`, never a token) |
| `JudgeBatch` | `jobs` | One provider batch of a batch-mode run: provider, model, stage (`applicability` or `judge`), attempt, the provider's batch id, request counts |
| `EvalResult` | `jobs` | One transcript × eval × judge: applicability verdict, `passed`, reasoning, error flag, and the `eval_tree` hash judged with. The MCP tool calls behind it (`applicability_tool_calls`, `tool_calls`) and, when the eval has an `output.schema.json`, `details`: everything the judge returned, its working as well as the verdict |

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
`prompt_tokens`, `completion_tokens`, and `avg_ttft_ms` as the mean of
per-transcript means. They reflect the **advisor's** usage as reported by the
target, never the persona LLM's. `total_cost` is recorded on transcripts and eval
results but shown only in the Django admin, not in the Explorer or the API. On a
transcript it is the advisor's cost only: what OpenRouter reported for an
`openrouter` target, the token price for an `anthropic` one, nothing for `echo`.
The persona's calls are not counted anywhere; your provider's console has them.

## Retention

Nothing is pruned automatically. Provisioned targets expire by TTL and are torn
down; their rows remain as provenance. Use the admin or SQL to delete.
