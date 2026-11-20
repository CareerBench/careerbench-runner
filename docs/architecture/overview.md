# System overview

CareerBench Runner is a Django service with Celery workers. The API accepts work and
answers polls; workers run conversations and judge them; Redis carries the queues;
Postgres holds everything. Nothing else coordinates: workers never call each other,
and every hand-off (job finished, start the eval run) is a task on another queue.

```
 client / agent ──HTTP──▶ api (Django Ninja, async) ──▶ Postgres
                              │ enqueue
                              ▼
                            Redis ──▶ worker      ──▶ the advisor (through its target interface)
                                  ──▶ worker-eval ──▶ judge LLMs (one call per pair, or a provider batch)
                                                  ──▶ tool servers (MCP: llm steps through Anthropic's connector, tool steps directly)
                              beat: judge-batch poller, metrics
```

Locally these are compose services; in a hosted deployment the same processes run
as services behind a load balancer, with managed Postgres and Redis in place of
`db` and `redis`. An interface that provisions its advisor adds its own worker for
that; how a given organisation deploys it is that organisation's documentation,
not the product's.

The same picture drawn out, with the clients, the target interfaces, the content
and the database entities:

```excalidraw
platform-architecture
```

## Queues and workers

| Queue | Tasks | Worker service |
|---|---|---|
| `gen` | `jobs.run_transcript` for interfaces that declare no queue of their own | `worker` |
| `eval` | `evals.start_eval_run`, `evals.run_pair`, `evals.run_judge_row`, `evals.poll_batches` | `worker-eval` |
| `default` | housekeeping (`metrics.publish`) | `worker` |
| beat | `evals.poll_batches`, `metrics.publish` | `beat`, exactly one |

An interface may declare its own generation queue (an agent-driven advisor that
needs a bigger worker, say) and a deployment may add queues through
`EXTRA_QUEUES`; each gets a worker service of its own. Generation is routed at
dispatch time: the job's target interface names its queue (`jobs/queues.py`).
Everything else is routed by task name in `CELERY_TASK_ROUTES`. A worker consumes
the queues in its `CELERY_QUEUES` environment variable
(`docker/run_celery_worker.sh`). Scale a queue locally with
`docker compose up --scale worker-eval=2`; `just workers` shows who consumes what.

**Admission control.** Each queue has a cap on pending and in-progress work
(`MAX_CONCURRENT_<QUEUE>`, falling back to `MAX_CONCURRENT_CELERY_TASKS`). A
saturated queue makes new submissions return 429 naming the queue; other queues
keep accepting (`jobs/admission.py`). A batch-mode eval run's rows count only
when a worker judges them (a judge on a provider without a batch client); the
rest wait on a provider batch and take no worker. Parallelism inside a worker is
`CELERY_WORKER_CONCURRENCY`.

**Surviving worker loss.** `jobs.run_transcript` and `evals.run_pair` acknowledge
late, so a worker that dies mid-task (out of memory, deploy) has its message
redelivered. A judge pair simply re-runs; a transcript that had already started is
closed as `worker_lost`, since it already wrote to the advisor and the database.
Work that is left in progress with nothing left to redeliver it (a task hard-killed
at `CELERY_TASK_TIME_LIMIT`, a broker that lost its messages) is failed as `stuck`
by `jobs.sweep_stuck`, which beat runs every other day at 03:00 UTC
(`jobs/sweeper.py`). It only touches rows in progress for longer than the hard limit
plus an hour, never pending ones or batch-mode eval rows.

## Request path: submit a job

1. `POST /api/generate-synthetic-data` (Django Ninja, async view).
2. `JobSubmissionService` resolves the target (the default interface's target when
   none is given), checks it is ready, lets the interface validate the goals and options, and
   asks the admission gate for the target's queue.
3. `JobBuilder` writes the `SyntheticJob` and its `Transcript` rows in one
   transaction (personas × goals × multiplier).
4. `JobDispatcher` enqueues one `run_transcript` per transcript on the interface's queue.
5. The response is 202 with `synthetic_job_id` and `transcripts_total`;
   `GET /api/retrieve-synthetic-data` polls it, `include_messages=true` inlines
   message history.

## Worker path: one conversation

`jobs.run_transcript` loads the transcript and runs
`ConversationRunner(transcript).run()` under `asyncio.run`. The runner owns the
loop and persistence; the learner is a `PersonaAgent`; the advisor is the
`TargetSession` the target's interface creates. On success or failure
`JobStatusReconciler` updates the parent job (completed, failed, partial) and
emits the `job_terminal` signal for whoever listens. Full detail:
[One conversation, end to end](conversation.md).

Every session writes the same `Message` rows (`learner`, `advisor`) and
`TranscriptMetadata`, so message counts, persona history, eval rendering and the
Explorer are the same for every interface. Sessions that know their own cost (an
agent SDK that reports it) put it on the turn; others get the token-price
estimate. Tool calls and other advisor-side events become `TranscriptEvent` rows.

## Target provisioning

`POST /api/targets` hands the payload to the interface's `create_target` hook. A
static interface creates the row `ready`. An interface that provisions creates it
`provisioning`, records what was asked for in a model of its own and queues the
work on a queue of its own; when the runtime answers it marks the target `ready`
(or `failed` with the error) and stores what came up, which `GET /api/targets/{id}`
returns as `details`. `DELETE` calls the interface's `request_teardown` hook. The
reference `echo` interface provisions nothing. [Targets](../concepts/targets.md).

## Extending CareerBench Runner

The core is meant to be extended by installing apps, not by editing it: target
interfaces register in the registry, apps hang work off the `job_terminal` and
`eval_run_terminal` signals (an optimisation loop that judges every finished job,
say), register deterministic checks for the Explorer's panel
(`explorer.queries.register_deterministic_contributor`), attach admin inlines
(`core.admin.add_inlines`) and metrics (`core.metrics.register_contributor`), and
append their settings, API routers, queues, beat entries and docs folders to the
lists the settings expose. [Code structure](code-structure.md) names them.

## Surfaces

| Surface | Path | Auth |
|---|---|---|
| REST API and Swagger | `/api/`, `/api/docs` | `Authorization: Api-Key <key>` |
| Eval Explorer | `/` | staff login; launching also needs a model permission ([Who can launch](../features/explorer.md#who-can-launch)) |
| This documentation | `/docs/` | staff login, or `DOCS_PUBLIC` |
| Admin | `/admin/` | staff login |
| Health | `/healthz` | none; answered before host validation so load-balancer checks pass |

## Design choices worth knowing

- **Async at the edges.** Ninja views and the runner use the async ORM and httpx;
  Celery tasks bridge with `asyncio.run`.
- **One advisor-side identity per conversation.** Persona scripts are reused;
  whatever the session opens on the advisor's side (a user, a chat) is fresh each
  time and recorded in the transcript's `session_ref`.
- **Persona LLM cost is separate.** Only advisor tokens count toward a transcript's
  token and cost fields.
- **One image, many roles.** The `Dockerfile` builds a non-root image that serves
  the API or runs a worker or beat depending on the command; these docs are baked
  in and the bench content is a runtime input.
- **Configuration is declared once** in `conf.py` and mapped onto
  Django settings ([configuration reference](../operations/configuration.md)).
