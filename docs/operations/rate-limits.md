# Upstream rate limits

CareerBench Runner's ceiling is not its own API. It is the rate limits of the LLM
providers behind the persona and the judges. Anthropic and OpenAI both limit
each organization (an Anthropic *workspace*, an OpenAI *project*) per model, in
requests per minute and tokens per minute, refilled continuously. Going over
returns HTTP 429 with a `retry-after` header, and the response headers carry the
current limit, what is left and when it resets (`anthropic-ratelimit-*` and
`x-ratelimit-*` respectively).

OpenRouter sends no rate-limit headers (`provider_limits` only shows that the key
and model answer). Its 429s go through the same shared cool-down, keyed by
provider and model, so an `openrouter` persona and an `openrouter` advisor on the
same model hold together: they draw on one key.

This page is about those 429s: who causes them, what CareerBench Runner does about them
today, and what it could do next.

## Where the calls come from

| Caller | Model | Shape of the load |
|---|---|---|
| Persona turns (`conversation/persona.py`) | `PERSONA_ROLEPLAYING_LLM` | One call per learner turn, about six per transcript, spread over the conversation. Volume follows the number of transcripts in flight. |
| Applicability check (`evals/executor.py`) | `APPLICABILITY_LLM` | One structured call per transcript × eval, at the start of every pair. |
| Judge panel (`evals/services.py`) | Each `JUDGE_PANEL` entry | One structured call per judge per applicable pair, fanned out in parallel inside the pair. Eval worker slots × panel size fire together: **this is the burst that trips limits first.** |
| An agent-driven advisor interface | The agent's model | A session per transcript with many model calls behind one key. An SDK that retries 429s internally makes the turn take longer; CareerBench Runner sees nothing. |
| An advisor reached over HTTP | The advisor's own providers | The advisor calls its providers with its own keys. If those keys belong to the same organization as CareerBench Runner's, both draw from one bucket. |

## What CareerBench Runner does today

### Retry, honouring Retry-After

Every persona, applicability and judge call goes through `llm/` and retries up
to `PERSONA_MAX_RETRIES` times. A 429 sleeps for the provider's `retry-after`
(capped at `PERSONA_MAX_RETRY_AFTER_SECONDS`); other errors use exponential
backoff from `PERSONA_BACKOFF_INITIAL_SECONDS` up to `PERSONA_BACKOFF_MAX_SECONDS`.
The `PERSONA_` prefix is historical: the same settings pace the judges.

### Back off together

A 429 is an account-wide signal, so one worker learning about it should be
enough. `llm.ratelimit.RateLimitGuard` keeps one **shared cool-down per provider
and model** in Redis (the Celery broker):

1. The client that receives a 429 computes its delay as above and records
   `hold until now + delay` under `careerbench:ratelimit:hold:<provider>:<model>`.
   A hold is only ever extended, never shortened by a worker with a shorter
   `retry-after`.
2. Every client waits out the hold, if any, before each attempt. Its own retry
   is just the next attempt, so a 429 costs one sleep, not two.
3. Redis being unreachable disables the coordination and logs one warning per
   process. The call itself is never blocked by the guard.

`PROVIDER_SHARED_COOLDOWN=0` turns the hold off (the counters below still work).
An interface whose client retries 429s on its own (an agent SDK, say) is not covered: those retries happen inside it.

### See it

The guard counts as it goes and beat's `metrics.publish` drains the counters
into CloudWatch every `METRICS_INTERVAL_S`, namespace `CareerBench`:

| Metric | Dimensions | Meaning |
|---|---|---|
| `RateLimitHits` | `Environment`, `Provider`, `Model` | 429s received since the last publish |
| `RateLimitWaitSeconds` | `Environment`, `Provider`, `Model` | Seconds callers spent holding because of them |
| Both | `Environment` only | The total across models; always published, zero included |

The `careerbench-<env>-upstream-rate-limited` alarm fires when the total exceeds
`rate_limit_alarm_threshold` (default 20) per five minutes for fifteen minutes,
and posts to the alerts channel. A few hits per hour with an eval run at full
tilt is normal and the shared cool-down absorbs it. A sustained stream means the
panel or the persona model is over its limit and workers are holding instead of
working. Open the metric with the `Provider` and `Model` dimensions to see which
one, then either:

- lower the load: `max_tasks` and `concurrency` for `worker-eval` in the tfvars
  (the judge burst is slots × panel size), or `CELERY_WORKER_CONCURRENCY` locally;
- raise the limit in the provider console, or move the panel to a model with a
  bigger bucket.

`RateLimitWaitSeconds` divided by slots × 300 s is roughly the share of the eval
worker's capacity lost to holds in that window.

### Knowing your limits

The limits themselves are in the provider consoles (Anthropic: Settings, Limits;
OpenAI: Settings, Limits, per project) and in the headers of every response.
`manage.py provider_limits` sends one one-token request per model CareerBench Runner is
configured with and prints those headers: requests and tokens per minute, limit
and remaining, per provider and model. Locally:

```bash
docker compose exec api python manage.py provider_limits
```

In a deployment, run the same command in a one-off container of the api image.
Compare the numbers with what a run needs: a judge call is a few thousand input
tokens and a few hundred output tokens, and the eval worker fires slots × panel
size of them at a time. If the keys are shared with another product, the headers
show the organization's bucket, not CareerBench Runner's share of it.

### Batch judging counts separately

An eval run submitted with `judge_mode=batch` ([REST API](../features/api.md))
does not touch the synchronous buckets at all: the judge and applicability calls
go to the provider's Batch API, which has its own, much larger limits and half
the price, and beat collects the verdicts when the batch ends. It is the answer
for large runs where the panel burst above would otherwise dominate; the
trade-off is latency, so small runs an agent is waiting on stay synchronous.
Anthropic and OpenAI judges go through their Batch APIs, and so do Vertex AI
judges when `VERTEXAI_JUDGES_ENABLED=1` and `VERTEXAI_BATCH_URI` is set; judges on any other
vendor (through OpenRouter) run synchronously even in a batch run.

## What could come next

Dedicated provider workspaces so nothing else shares the bucket, and a
token-bucket pacer fed by the rate-limit headers. Neither is built;
the shared cool-down, the metric above and batch judging are what a deployment
gets today.
