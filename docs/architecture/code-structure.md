# Code structure

The code is one Django project, the `careerbench_runner` package under `src/`.
Apps are organised by concept, not by layer, and each follows the same internal
shape: `models.py` for the schema, `services.py` for the behaviour as classes,
`api.py` for thin Django Ninja routers, `tasks.py` for thin Celery entry points,
`admin.py`, `tests/`. Business rules live in services; views and tasks call them.

```
src/careerbench_runner/
├── settings/ · conf.py · urls.py · api.py · celery.py · asgi.py   the project: conf, settings, URL and API roots
├── core/               the platform app: the User model, health middleware, API-key auth,
│                       provider keys saved on Settings (provider_keys.py), tool servers' OAuth tokens
│                       (ToolServerToken), metrics (+ contributor
│                       registry), abstract models, admin helpers, commands
├── content/            bench content: Persona, GoalDefinition (+ external_refs), EvalDefinition, the loader
├── targets/            the Target row, the interface registry, its hooks and the session contract
│   ├── interfaces/echo/  the reference interface: an advisor that repeats the learner
│   ├── interfaces/openrouter/  a plain LLM advisor through OpenRouter (model + system prompt per target)
│   └── interfaces/anthropic/   a Claude advisor on the Anthropic API (model, prompt, effort per target;
│                               app label anthropic_advisor, so it never reads like the SDK package)
├── conversation/       ConversationRunner, PersonaAgent, persona prompts (+ the interface's addendum)
├── jobs/               SyntheticJob, Transcript, Message, TranscriptEvent, EvalRun, EvalResult, JudgeBatch;
│                       dispatch, queues, admission gate, the job_terminal signal
├── evals/              judge panel, applicability, eval runs (sync or batch), reporting, the eval_run_terminal signal;
│                       tool servers: bindings (tool_servers.py) and tokens (tool_auth.py); evals declared
│                       as steps (dag/: the spec, the step types, the executor)
├── compare/            GET /api/compare over eval runs, applicability drift
├── explorer/           the Eval Explorer UI (Django templates + HTMX): queries.py builds the view models,
│                       forms.py the target, dataset and evaluate forms, which call the same services as the API,
│                       pools.py the persona/goal/eval pools, bench_queries.py the Evals/Personas/Goals pages,
│                       coverage_queries.py the goal × eval coverage matrix,
│                       model_suggestions.py the provider model lists behind the target model field,
│                       setup_views.py first-run setup and Settings (provider keys, Load content, runner API keys)
├── docs/               the documentation site (Markdown + Excalidraw viewer, several roots)
└── llm/                persona and judge LLM clients, the batch client, retry, shared rate-limit cool-down, pricing
```

An organisation that runs CareerBench Runner against its own advisor adds a second
package of Django apps (its interfaces, its checks, its loop) that imports this one
and never the other way round; its settings star-import these and append to the
extension points below.

## The seams

**Targets are plugins.** `targets/protocol.py` defines what an interface implements
(`TargetSession`, `AdvisorTurn`, the error hierarchy);
`targets/registry.py` holds the `TargetInterface` each interface app's
`AppConfig.ready()` registers. Every place that needs interface-specific behaviour
asks the registry: generation
dispatch for the queue, the admission gate for which transcripts count against a
queue, job submission for goal and option validation, `TargetService` for creating,
describing and tearing down a target, the conversation runner for the session.
Whatever an interface keeps beyond the `Target` row (a provisioned runtime) is its
own model in its own app.
[Writing a target interface](target-contract.md).

**The conversation runner is advisor-agnostic.** `conversation/runner.py` owns the
loop and persistence; `conversation/persona.py` produces the learner's turns; the
advisor's turns come from the session the interface created. No advisor-specific
code lives in `conversation/`.

**Configuration is read once.** `conf.py` declares every environment variable
with its type, default and help, grouped into sections. `settings/base.py` maps
the parsed config onto Django settings, so code uses `django.conf.settings` and
tests use `override_settings` as usual. An extension declares its own sections
the same way and appends its config object to `CAREERBENCH_CONFIGS`;
`manage.py config_reference` renders every layer into the
[configuration reference](../operations/configuration.md).

**Settings are layered, not copied.** `careerbench_runner.settings.base` exposes
extension points as lists and dicts: `INSTALLED_APPS`, `API_ROUTERS`,
`EXTRA_QUEUES`, `CELERY_TASK_ROUTES`, `CELERY_BEAT_SCHEDULE`, `DOCS_ROOTS`,
`CAREERBENCH_CONFIGS`. An extension's settings modules star-import the module of
the same name here and append to those lists.

**Queues per workstream.** `jobs/queues.py` names the core's (`gen`, `eval`,
`default`); an interface may declare its own generation queue and a deployment
adds more through `EXTRA_QUEUES`;
`jobs/admission.py` caps in-flight work per queue with `MAX_CONCURRENT_<QUEUE>`.

## Conventions

- Class-based services with small public surfaces: `TargetService`,
  `JobDispatcher`, `JobStatusReconciler`, `EvalPairExecutor`, `JudgeBatchService`,
  `ConversationRunner`, `PersonaAgent`.
- Enums live with their owner (`jobs.enums`, `targets.enums`).
- Errors subclass `core.errors.CareerBenchError`; advisor errors subclass
  `targets.protocol.AdvisorError` and carry the transcript's completion reason.
- This package imports nothing from an extension; what an interface or a loop
  needs from the core goes through a hook, a signal, a registry or a settings list.
- Celery tasks are three lines around a service call. `jobs.run_transcript` and
  `evals.run_pair` acknowledge late so a worker that dies mid-task redelivers.
- Django's own mechanisms before custom ones: apps for plugins, system checks for
  validation, management commands for operations, admin for the back office.
- One `0001_initial` migration per app; the schema is described by the models.

## Where things run

| Process | Command | Consumes |
|---|---|---|
| api | `docker/run_django.sh` (uvicorn in production) | HTTP |
| worker | `docker/run_celery_worker.sh` with `CELERY_QUEUES=gen,default` | conversations, housekeeping |
| worker-eval | `CELERY_QUEUES=eval` | judge pairs, judge rows, the batch poller |
| beat | `docker/run_celery_beat.sh` | the batch poller's schedule, the metrics publisher |

Locally these are compose services; in a hosted deployment, services of the same
image with the same commands.
