# Targets

A target is the advisor a synthetic learner talks to. Every job points at one.
How CareerBench Runner talks to it comes from the target's **interface**: which session
class plays the advisor, which queue its conversations run on, which goals and
per-job options it accepts, and whether it starts runtimes of its own.

Three layers, three names:

| | What it is | Where |
|---|---|---|
| **Target** | A row: an advisor endpoint with a name, an interface, a URL and a status | `targets/models.py` |
| **Target interface** | The code contract for a family of advisors, registered by a Django app | `targets/registry.py`, `targets/interfaces/` (`echo`, `openrouter`, `anthropic`) |
| **Target session** | The live connection one conversation holds with the advisor: open, send, close | `targets/protocol.py` |

## Interfaces

An interface is a Django app that registers a `TargetInterface`. Three ship with
CareerBench Runner:

| Interface | Advisor | Notes |
|---|---|---|
| `echo` | A reference advisor that repeats the learner's message back | The default in a plain checkout: jobs that name no target use the `echo` target it creates on first use. It contacts nothing, so the whole pipeline (personas, judges, Explorer, compare) can be exercised without an advisor. Jobs may pass `target_options={"prefix": "..."}`. |
| `openrouter` | A plain LLM, any model OpenRouter serves, with a system prompt | One target per advisor configuration, ready at once (see below). Needs `OPENROUTER_API_KEY`. Jobs take no `target_options`. |
| `anthropic` | A plain Claude model on the Anthropic API, with a system prompt | One target per advisor configuration, ready at once (see below). Needs `ANTHROPIC_API_KEY`, the key the persona and judges already use. Jobs take no `target_options`. |

The interface ships with the runner, but a target is one advisor configuration you
choose: a model, a prompt, a reply ceiling. Create one target per configuration you
want to compare, on the Explorer's **Create a target** page (`/targets/`) or with
`POST /api/targets`. Targets can't be edited, so every run says exactly which
advisor it scored; to change something, create another target.

A real advisor is one app of your own: a session class that opens a conversation,
sends the learner's messages and returns the advisor's turns, plus whichever hooks
your advisor needs (how targets are created and torn down, which goals it can run,
what per-job options it takes, what the persona should know about its UI). If that
app sets `is_default`, leave `echo` out of `INSTALLED_APPS`; the system checks allow
one default at a time. [Writing a target interface](../architecture/target-contract.md).

`GET /api/targets/interfaces` lists the interfaces a deployment can run, each
with a description of what it talks to and what its options are.

### OpenRouter targets

```json
{ "name": "sonnet-default-prompt", "interface": "openrouter",
  "options": { "model": "anthropic/claude-sonnet-5", "temperature": 0.7 } }
```

`model` is required, in OpenRouter's `vendor/model` form (`anthropic/claude-sonnet-4.6`,
not Anthropic's native `claude-sonnet-4-6`), and must be in OpenRouter's model list
(`GET /models` under `OPENROUTER_BASE_URL`), so a typo is a **400** at creation, not a
failed job. `OPENROUTER_BASE_URL` must be OpenRouter itself or a proxy that serves
OpenRouter's API. Pointing it at Anthropic or another provider does not work (the model
check and the chat calls speak OpenRouter's dialect); to use Claude directly, create an
`anthropic` target instead. `system_prompt`, `temperature`
and `max_tokens` are optional; unset knobs are left to the provider. A target
created without `system_prompt` stores the shipped neutral career-advisor prompt
in full, and `details` shows the model, the prompt and the knobs, so a run says
exactly which advisor it scored. To change any of them, create a new target. The
session keeps the chat history itself, retries 429s, 5xx and timeouts
(`OPENROUTER_MAX_RETRIES`, sharing 429 cool-downs across workers like the persona
and judge clients), and reports OpenRouter's own cost for each reply as the
transcript's cost (on a bring-your-own-key account, OpenRouter's fee plus the
provider's bill, `cost_details.upstream_inference_cost`).

With `PERSONA_LLM_PROVIDER=openrouter` as well (see
[One conversation](../architecture/conversation.md)), one `OPENROUTER_API_KEY` runs generation
end to end, persona and advisor. The judges still need `ANTHROPIC_API_KEY`: for
synthetic data only, submit jobs with `auto_evaluate: false` when the content
repository has evals (with none loaded, auto-eval has nothing to run).

### Anthropic targets

```json
{ "name": "sonnet-low-effort", "interface": "anthropic",
  "options": { "model": "claude-sonnet-4-6", "effort": "low", "max_tokens": 1024 } }
```

| Option | Notes |
|---|---|
| `model` | Required. Anthropic's native model id (`claude-sonnet-4-6`, `claude-opus-4-6`), not OpenRouter's `anthropic/...` form. Checked with one `GET /v1/models/{model}` at creation, so a typo is a **400** ("Anthropic does not serve a model called ...") |
| `effort` | **Required, no default**: `none`, `low`, `medium` or `high`. `none` turns thinking off and is the cheapest; the others use adaptive thinking at that effort, and higher effort means more output tokens per reply. Thinking changes both the cost and the replies, so every target states it. Leaving it out is a **400** listing the allowed values |
| `max_tokens` | Optional, default 1024: the ceiling on each reply. With thinking on, the request adds a separate allowance for the thinking itself |
| `system_prompt` | Optional. Omitted: the same shipped neutral career-advisor prompt as `openrouter`, stored in full |

There is no `temperature`: recent Claude models no longer take it, so sending one is a
**400** that points you to `effort`. `details` shows the model, prompt, `max_tokens` and
effort. The session keeps the chat history itself and sends the system prompt
separately, as the Messages API expects; it drops thinking blocks from the reply and
retries 429s, 5xx and timeouts (`ANTHROPIC_ADVISOR_MAX_RETRIES`), sharing 429 cool-downs
with the persona and judges, which call the same Anthropic account. Each reply's cost is
priced from its token counts with the runner's pricing table, so the transcript's cost is
real rather than zero. A model missing from the pricing table is costed at zero; add it to
`llm/pricing.py`.

With the default `PERSONA_LLM_PROVIDER=anthropic`, one `ANTHROPIC_API_KEY` runs the persona,
the advisor and the judges.

## Static and provisioned targets

A **static** target is an endpoint somebody else runs: you give a URL and it is
`ready` at once. Nothing is spawned or stopped, and the row is all there is.

A **provisioned** target is a runtime CareerBench Runner starts for you. That is the
interface's business, not the core's: `POST /api/targets` passes `options` in
the interface's own shape to its `create_target` hook, which creates the row as
`provisioning`, starts whatever it starts (a container, a cloud task) and marks
the target `ready`, or `failed` with an error, when it answers. An interface that
provisions typically pins what it started (a content commit, an image build) and
returns it as the target's `details`, so a run can say exactly what it evaluated;
it may also give runtimes a TTL and reap them, and cap how many exist at once.
The reference `echo` interface provisions nothing.

## A target per dataset

An interface that provisions can also start a target for one dataset alone
(its `create_job_target` hook). The Explorer's dataset form then offers
"New *label*" next to the ready targets. Starting the dataset creates the target,
named after the dataset, and builds the job at once; the conversations wait until
the target is `ready`, and fail with `target_failed` if it never is. When the
dataset ends, completed, failed or partial, the target is torn down. Resuming a
partial dataset starts a new one like it. These targets are marked `job_scoped`
in the API and are left out of the Explorer's target lists.

## Lifecycle

```
POST /api/targets ──► provisioning ──► ready ──► torn_down
                            │            ▲          ▲
                            └──► failed  │          │
                                         DELETE / TTL reaper
```

- `ready` is the only state a job accepts, except a dataset's own target, which
  is accepted while `provisioning`.
- `DELETE /api/targets/{id}` refuses (409) while transcripts are pending or running,
  unless `force`. The row becomes `torn_down` immediately; the interface's
  `request_teardown` hook removes whatever it started.

## What a target records

A static target records its endpoint and nothing else. Whatever an interface
knows beyond the row comes back as `details` on `GET /api/targets/{id}` (null
when there is nothing to add): for a provisioned runtime, typically what was asked
for and what came up (the exact content commit, the image build, the provider's
handle for teardown, the TTL, the error if it failed). Comparisons can then say
exactly what was evaluated.

## Related

- The contract an interface implements: [Writing a target interface](../architecture/target-contract.md).
- How a conversation uses the session: [One conversation, end to end](../architecture/conversation.md).
