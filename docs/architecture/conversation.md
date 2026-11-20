# One conversation, end to end

A transcript is one conversation between a persona and an advisor target. It is
executed by `ConversationRunner` (`careerbench_runner/conversation/runner.py`) inside the
Celery task `jobs.run_transcript`.

## The loop

```
open the target session
repeat:
    stop if the stored message count reached MAX_MESSAGES_PER_TRANSCRIPT   → max_messages
    persona LLM → next learner message (+ "satisfied" flag)
    stop if nothing to say and not satisfied                              → empty_response
    stop if satisfied with nothing left to say                            → persona_satisfied
    target session → advisor turn (re-sending on soft errors)
    persist the pair (+ metadata, + tool events)
    stop if satisfied                                                     → persona_satisfied
    sleep 1 s
finalize; close the session
```

| `completion_reason` | When |
|---|---|
| `persona_satisfied` | The persona LLM emitted the end token (default `<\|CHAT_END\|>`), stripped before storage |
| `max_messages` | Stored non-error messages reached `MAX_MESSAGES_PER_TRANSCRIPT` |
| `empty_response` | The persona LLM returned nothing |
| `api_error` | The advisor failed (`AdvisorError`) or the persona LLM provider failed |
| a session's own reason | `SessionConnectError(reason)` from `open`, for example `mcp_unreachable` |
| `error` | Anything else |
| `worker_lost` | Set by the task, not the runner: the message was redelivered after the worker died mid-conversation |
| `stuck` | Set by the `jobs.sweep_stuck` beat task: still in progress long after any task could be running it (hard kill, lost broker message) |

## The three parties

**`PersonaAgent`** (`conversation/persona.py`) plays the learner. Each turn it
renders the persona prompt with `PersonaPromptBuilder` (`conversation/prompts.py`)
and asks the persona LLM for the next line:

```
persona system prompt
  {persona script}          ← Persona.user_persona
  {completion criteria}     ← GoalDefinition.body
  {end token}
[conversation so far]       ← continuation turns only, "**You:**" / "**Advisor:**" (the advisor's label)
first-turn or continuation instructions
```

The instructions carry the learner-realism rules, three blocks (How You Behave,
How You Type, How You Leave): casual one-paragraph messages of varying length, no
summarising sign-off, leaving mid-task allowed. The goal section and the
interface's addendum are separate. `PROMPT_RULESET_VERSION` is stamped on the
job's `persona_llm` snapshot as `prompt_ruleset`, so a score traces to the rules
that produced it.

### Prompt caching during generation

With `GENERATION_PROMPT_CACHE` on (the default), each persona turn marks a
cacheable prefix for the provider without changing the prompt text. The base
(persona, goal, addendum) and each history message are separate content blocks;
the breakpoint sits on the last history block (or on the base on the first turn).
The realism-rules instructions stay after the history, so they are not cached.
Anthropic looks back about 20 blocks from the breakpoint and finds the previous
turn's entry. Claude through OpenRouter (`anthropic/...`) gets the same content
parts; other OpenRouter models rely on automatic provider caching.

Anthropic and OpenRouter (`anthropic/...`) advisor sessions put a cache
breakpoint on the latest user message so the system prompt plus prior turns are
read from cache on later turns. Hosted and echo advisors are unchanged.

Cache reads land in `persona_cached_tokens` / `cached_tokens`. Cache writes count
in the prompt-token columns and in `Transcript.cache_write_tokens` by side and
TTL (`{"persona": {"5m": n, "1h": n}, "advisor": {"5m": n, "1h": n}}`), matching
the eval-result convention.

Provider, model, temperature and reasoning effort come from the same
`persona_llm` snapshot. A submission may set them per job (`persona_llm` on
`POST /api/generate-synthetic-data`); otherwise they come from
`PERSONA_LLM_PROVIDER`, `PERSONA_ROLEPLAYING_LLM`, `PERSONA_TEMPERATURE` and the
Anthropic thinking settings at job creation. Either way
the snapshot is stored on the job, so re-running an old one uses the persona it
was created with.

The provider is `anthropic` or `openrouter`. With `openrouter` the model is an
OpenRouter id (`anthropic/claude-sonnet-4.6`), checked against OpenRouter's
`/models` list when the job is submitted, so a typo or a missing
`OPENROUTER_API_KEY` is a 400 and not a failed job.

The effort is `low`, `medium`, `high`, or `none` for no reasoning. Omitted, it is
`ANTHROPIC_THINKING_EFFORT` when `ANTHROPIC_THINKING_TYPE` is `adaptive` or
`enabled`, and `none` otherwise; the snapshot always stores the resolved value,
so a job records how its persona ran and a settings change never alters a job
already created. On Anthropic it is adaptive thinking at that effort, on
OpenRouter reasoning at that effort, both under the same 16,000-token ceiling,
so a Claude persona behaves the same through either. A snapshot from before the
field existed has no effort, and its persona follows the settings when it runs. A reply cut off at that ceiling
(`stop_reason` `max_tokens`, `finish_reason` `length`) is retried like an empty
one and fails the transcript with `api_error` if it is still cut off on the last
attempt; a truncated learner message is never stored.

**`TargetSession`** (`targets/protocol.py`) plays the advisor. The target's interface
constructs it; the runner only knows `open`, `send`, `close` and the `AdvisorTurn`
each `send_learner_message` returns. What a session does with a turn is its business:

- The reference `EchoSession` records a session id and answers each message with
  the learner's own words.
- A real interface's session opens whatever the advisor needs (a user and a chat,
  an agent session with tools attached), streams or requests each reply, and may
  raise `AdvisorSoftError` for a retriable advisor-side failure so the runner
  stores the failed turn and re-sends with the interface's backoff schedule.

**`ConversationRunner`** owns state and persistence: marks the transcript
in progress, loads history, calls the two agents, persists every turn, finalizes.

## Soft errors and retries

When a session raises `AdvisorSoftError`, the runner stores the failed pair with
`Message.is_error=True`, waits the session's backoff, and re-sends the same persona
text, up to the session's `max_attempts`. Error rows are excluded from the persona's
history and from the message budget; eval formatting skips them so judges never
score an apology, and the Explorer labels them `error · retried`. HTTP-level
retries (429s, gateway errors) happen inside the interface's own client and
never reach the runner.

## Persistence per turn

- `Message` rows `learner` and `advisor` with a monotonic `sequence_number`. Ids
  come from the advisor when it has them (its own message ids) and are synthesised
  otherwise.
- `TranscriptMetadata` for the advisor message: TTFT, duration, chunk count, token
  detail.
- `TranscriptEvent` rows for the advisor's tool calls, tool results, thinking and
  system events, linked to the advisor message.
- The transcript's token counters accumulate advisor usage. Identifiers the
  session wants kept (advisor-side user and chat ids, an agent session id) it writes
  itself to `Transcript.session_ref`.

## Finalize

`message_count`, `avg_ttft_ms`, and `total_cost` (the session's reported cost when
it gave one, otherwise `CostCalculator` over the token counters) are written and the
transcript is marked `completed`. Whatever the outcome, `JobStatusReconciler` then
updates the parent job: still running while any transcript is pending or in
progress, else `completed`, `failed`, or `partial`; the `job_terminal` signal fires.

## Customizing behaviour

| Goal | Mechanism |
|---|---|
| Change how the learner speaks | Edit the persona in the content repo |
| Steer the conversation | Choose `goal_ids`; the goal body is the completion criteria |
| Cap conversation length | `MAX_MESSAGES_PER_TRANSCRIPT` |
| Change the advisor | Point the job at another target, or add an interface ([Writing a target interface](target-contract.md)) |
| Retry stuck or failed conversations | `POST /api/resume-synthetic-job` wipes incomplete transcripts and re-dispatches |

Data model: [Data model](data-model.md).
