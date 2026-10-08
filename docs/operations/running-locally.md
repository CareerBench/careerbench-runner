# Running locally

## Prerequisites

- Docker and Docker Compose
- [`just`](https://github.com/casey/just), the command runner every recipe below uses (`just --list` shows them all)
- Provider keys: `ANTHROPIC_API_KEY` (persona LLM, applicability gate, judges), plus `OPENAI_API_KEY` only if the judge panel includes the optional additional OpenAI judge. For synthetic data only, `OPENROUTER_API_KEY` alone runs the persona (`PERSONA_LLM_PROVIDER=openrouter`) and an `openrouter` advisor ([Targets](../concepts/targets.md))
- The bench content, a checkout of the content repository next to the code (see [First-time setup](#first-time-setup))
- An advisor to talk to, or none: the reference `echo` interface runs the whole pipeline against an advisor that repeats the learner

## Folder structure

```
CareerBench/
├── .env                          your copy of .env.example: provider keys, database, judges. Never committed.
├── justfile                      the day-to-day commands
├── docker-compose.yml            the stack: db, redis, api, worker, worker-eval, beat
├── docker-compose.override.yml   development mounts and ports (api on 1080, Postgres on 5433)
├── Dockerfile                    the image every service runs; the checkout is bind-mounted in development
├── docker/                       entrypoint.sh · run_django.sh · run_celery_worker.sh · run_celery_beat.sh
├── manage.py                     Django's entry point; puts src/ on the path
├── src/careerbench_runner/       CareerBench Runner: settings, conf.py, urls, api, celery and the apps
│                                 (core, content, targets, conversation, jobs, evals, compare, explorer, docs, llm)
└── docs/                         this documentation; nav.yaml, Markdown pages, diagrams/*.excalidraw
```

What the containers see:

| On your machine | In the containers | Why |
|---|---|---|
| `src/` | `/src/app/src` | Code changes reload without a rebuild |
| `../eval-persona-goal-content/` | `/eval-persona-goal-content` (read-only) | The bench, a sibling checkout; `just load-content` reads it |
| `docs/` | `/src/app/docs` (read-only) | Served at `/docs/` as you edit |
| `reports/` | `/src/app/reports` | Where `just eval-report` writes |

## First-time setup

```bash
git clone https://github.com/CareerBench/bench-content-sample.git ../eval-persona-goal-content   # the bench content, a sibling checkout
cp .env.example .env               # then set the provider keys
just build
just up
just migrate
just admin <email> <password>      # staff login for the Explorer, the docs and /admin/
just apikey-create dev             # Authorization: Api-Key <key>
just load-content                  # personas, goals, evals from the bench checkout
```

| Surface | URL |
|---|---|
| API and Swagger | http://127.0.0.1:1080/api/docs |
| Eval Explorer | http://127.0.0.1:1080/ (staff login) |
| Documentation | http://127.0.0.1:1080/docs/ (staff login) |
| Admin | http://127.0.0.1:1080/admin/ |

The host port is 1080 (`CAREERBENCH_PORT` changes it); the container listens on
8090. Save the API key `apikey-create` prints, it is shown once.

## Commands

| Command | What it does |
|---|---|
| `just up` / `just down` / `just logs [service]` | Start the stack / stop everything / follow logs |
| `just migrate` / `just makemigrations [app]` | Django migrations |
| `just load-content` | Personas, goals and evals from the bench checkout |
| `just load-fixtures` | Demo eval runs for the Explorer, no advisor or LLM calls ([below](#test-data-without-an-advisor)) |
| `just admin <email> <password>` | A staff user (the email is the login) |
| `just apikey-create <name>` | An API key |
| `just test [label ...]` | The test suite, inside the api container |
| `just eval-report --run <eval-run-id>` | A Markdown report of one or more eval runs, written to `reports/` |
| `just workers` | Which queues each worker consumes |
| `just shell` / `just bash [service]` | Django shell / a shell in a container |
| `just config-reference` | Regenerate the configuration reference from `conf.py` |

## Test data without an advisor

Generating real transcripts needs an advisor (the reference `echo` interface counts,
and costs only persona and judge calls). To explore the UI with nothing at all,
load the bundled fixture instead. It seeds two eval runs over a 2×2
persona-by-goal grid (fictional demo content, canned conversations and scores)
with no advisor or LLM calls:

```bash
just load-fixtures
```

Then open the Explorer at http://127.0.0.1:1080/. The fixture is self-contained:
its personas, goals and evals are separate `demo_*` items, so it sits next to
whatever `just load-content` loads and never overwrites it. See
[Eval Explorer](../features/explorer.md) for what the UI shows.

## Building the image

The same `Dockerfile` serves development (bind-mounted) and a hosted deployment:

```bash
docker build -t careerbench-runner:local .
```

Run it with `DJANGO_SETTINGS_MODULE=careerbench_runner.settings.production` and the
same environment variables as `.env`, with `DJANGO_SECRET_KEY` set to a real secret
(the placeholders in `.env.example` are refused). Put it behind a proxy that sets
`X-Forwarded-Proto: https`. Mount or copy the bench content where `load_content`
can read it.

## Troubleshooting

| Symptom | Things to check |
|---|---|
| 429 on submit | The body names the saturated `queue`; wait for in-flight tasks or raise `MAX_CONCURRENT_<QUEUE>` (or the global `MAX_CONCURRENT_CELERY_TASKS`) in `.env` |
| Chats stuck `pending` | Is a worker consuming that queue? `just workers`, `just logs worker`. Is Redis reachable? |
| Advisor errors | The target's `url` reachable from the worker (not the container's `127.0.0.1`); the interface's own notes |
| Persona LLM errors | `PERSONA_LLM_PROVIDER`, the matching API key, `PERSONA_ROLEPLAYING_LLM` |
| Provider 429s | Normal in bursts, shared across workers; sustained ones are a sizing problem ([Upstream rate limits](rate-limits.md)) |
| Batch-mode eval run never ends | `beat` running? `just logs beat`; the run's `batches` in `GET /api/retrieve-eval-run` show the provider's status |
| Postgres from your machine | `localhost:5433`, user and database `careerbench` |
