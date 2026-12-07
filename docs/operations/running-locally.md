# Running locally

## Prerequisites

- Docker and Docker Compose
- [`just`](https://github.com/casey/just), the command runner every recipe below uses (`just --list` shows them all)
- Provider keys: `ANTHROPIC_API_KEY` (persona LLM, applicability gate, judges, and an `anthropic` advisor), plus `OPENAI_API_KEY` only if the judge panel includes the optional additional OpenAI judge, and `VERTEXAI_JUDGES_ENABLED=1` plus `VERTEXAI_PROJECT_ID` (with `GCP_APP_CREDS_JSON` or Application Default Credentials) only for an optional Vertex AI (Gemini) judge, which is off by default. For synthetic data only, `OPENROUTER_API_KEY` alone runs the persona (`PERSONA_LLM_PROVIDER=openrouter`) and an `openrouter` advisor ([Targets](../concepts/targets.md))
- The bench content, a checkout of the content repository next to the code (see [First-time setup](#first-time-setup))
- An advisor to talk to, or none: the reference `echo` interface runs the whole pipeline against an advisor that repeats the learner

## Folder structure

```
CareerBench/
├── .env                          optional copy of .env.example: provider keys, database, judges. Never committed.
├── justfile                      the day-to-day commands
├── docker-compose.yml            the stack: db, redis, api (port 1080), worker, worker-eval, beat
├── docker-compose.override.yml   development mounts and ports (Postgres on 5433, Redis on 6381); all ports on 127.0.0.1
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
| `src/` | `/src/app/src` | Code changes need no rebuild. Only `api` reloads by itself; the workers and beat keep the old code until `docker compose restart worker worker-eval beat` |
| `../CareerBench/` | `/eval-persona-goal-content` (read-only) | The bench, a sibling checkout; Load content on the Settings page (or `just load-content`) reads it |
| `docs/` | `/src/app/docs` (read-only) | Served at `/docs/` as you edit |
| `reports/` | `/src/app/reports` | Where `just eval-report` writes |

The content checkout doesn't have to be called `CareerBench`: set
`CAREERBENCH_CONTENT_DIR` in `.env` to its path (relative to this folder, or absolute) and
run `just up -d`. The path inside the containers stays `/eval-persona-goal-content`.

## First-time setup

```bash
git clone https://github.com/CareerBench/CareerBench.git ../CareerBench   # the bench content, a sibling checkout
just build
just up -d                         # -d: in the background; the api applies migrations as it starts
```

To try the Runner on a small stand-in for the bench instead (two personas and two goals, no
criteria), clone `https://github.com/CareerBench/bench-content-sample.git` next to this folder,
set `CAREERBENCH_CONTENT_DIR=../bench-content-sample` in `.env`, and run `just up -d`.

Then open http://127.0.0.1:1080/. There is no account to create: while the ports are on
127.0.0.1 (the default) and you browse to `localhost` or `127.0.0.1`, every browser on
this machine is signed in as a built-in admin, `admin@localhost`, which has no password
(no-login mode; `LOCAL_NO_LOGIN=0` in `.env` turns it off). Anywhere else, such as
through a tunnel or with the ports open to your network, a fresh install asks you to create
an admin account instead (the email is the login for the Explorer, the docs and /admin/).
On **Settings**:

1. Paste a provider key: Anthropic covers the persona, the judges and `anthropic` targets.
   A saved key takes precedence over `.env` and reaches the workers without a restart.
   Saved keys are stored in Postgres and never shown again, only their last four characters.
2. Click **Load content** to load the personas, goals and evals from the bench checkout.
3. Optionally create a runner API key; only Swagger and scripts need one.

Everything there also works from a terminal: keys in `.env` (copy `.env.example`), then
`just admin <email> <password>`, `just load-content` and `just apikey-create <name>`.

| Surface | URL |
|---|---|
| Eval Explorer | http://127.0.0.1:1080/ (no login on this machine, a staff login elsewhere) |
| Settings (keys, content, runner API keys) | http://127.0.0.1:1080/settings/ (no login on this machine, an admin login elsewhere) |
| Create a target | http://127.0.0.1:1080/targets/ |
| Generate a synthetic dataset | http://127.0.0.1:1080/jobs/new/ |
| Evaluate a dataset | http://127.0.0.1:1080/evaluations/new/ |
| API and Swagger | http://127.0.0.1:1080/api/docs |
| Documentation | http://127.0.0.1:1080/docs/ (staff login) |
| Admin | http://127.0.0.1:1080/admin/ |

The host port is 1080 (`CAREERBENCH_PORT` changes it); the container listens on
8090. A new runner API key is shown once, plus an `export RUNNER_API_KEY='...'` line
to paste into the terminal you run curl from; save the key if you want it later.
[Your first job](first-job.md) goes from here to a finished job.

## Commands

| Command | What it does |
|---|---|
| `just up` / `just down` / `just logs [service]` | Start the stack / stop everything / follow logs |
| `just migrate` / `just makemigrations [app]` | Django migrations |
| `just load-content` | Personas, goals and evals from the bench checkout |
| `just load-fixtures` | Demo eval runs for the Explorer, no advisor or LLM calls ([below](#test-data-without-an-advisor)) |
| `just admin <email> <password>` | A staff user (the email is the login) |
| `just apikey-create <name>` | An API key for Swagger and scripts, with an `export RUNNER_API_KEY=...` line |
| `just test [label ...]` | The test suite, inside the api container |
| `just eval-report --run <eval-run-id>` | A Markdown report of one or more eval runs, written to `reports/` |
| `just workers` | Which queues each worker consumes |
| `just shell` / `just bash [service]` | Django shell / a shell in a container |
| `just config-reference` | Regenerate the configuration reference from `conf.py` |

## Day to day

| What changed | What to do |
|---|---|
| Bench content (personas, goals, evals) | Commit it in the content repo, then Load content on Settings (or `just load-content`), when no job has queued or running conversations ([Editing content](../concepts/evals-and-content.md#editing-content)) |
| `.env` | `just up -d`: compose recreates the containers whose environment changed. `docker compose restart` does **not** re-read `.env` |
| Code under `src/` | `api` reloads by itself; `docker compose restart worker worker-eval beat` for the rest. Conversations already running finish on the old code |
| A model, prompt or effort for the advisor | Create a new target (Explorer, Targets). Targets can't be edited, so earlier runs keep saying what they scored |
| Dependencies or the `Dockerfile` | `just build && just up -d` |

**What survives `just down`.** Postgres keeps everything (its data is a named volume).
Redis, the task queue, does not: conversations still queued are lost. After `just up -d`,
open any job that was running and use **Resume failed conversations**.

**A restart in the middle of a job.** Conversations a worker was running stay
`in_progress`. Celery redelivers them about an hour later and they are closed as
`failed` with `worker_lost`. You don't have to wait: Resume restarts every pending,
in-progress and failed conversation right away (and bills them again).

## Network exposure

The stack publishes its ports on `127.0.0.1` only: the API on 1080, Postgres on 5433
and Redis on 6381 answer this machine and nothing else on your network. That matters
because the development stack is not built to be exposed: `DEBUG` is on, Postgres uses
the well-known `careerbench` password, Redis has none, and the Explorer needs no login
(no-login mode).

To reach it from another device, set `CAREERBENCH_BIND_HOST=0.0.0.0` in `.env`, add the
address you'll browse to (such as `192.168.1.20`) to `DJANGO_ALLOWED_HOSTS`, and run
`just up -d`. Do that only on a network you trust, after changing `DJANGO_SECRET_KEY`;
Postgres and Redis open up too. No-login mode switches itself off, so the Explorer asks you
to create an admin account: give it a strong password. A tunnel (ngrok, Tailscale Serve)
gets the login page too, because it arrives under its own host name rather than
`localhost`. Behind a tunnel or
HTTPS proxy (ngrok, Tailscale Serve, editor port forwarding), also add its origin,
`https://` included, to `DJANGO_CSRF_TRUSTED_ORIGINS`, or the Explorer's forms get a 403. Containers on the
same compose network are unaffected either way, and so are calls from the workers out
to an advisor on your machine (`host.docker.internal`). On Linux, another container
that reaches the runner through `host.docker.internal` needs the `0.0.0.0` setting or a
shared Docker network.

## Keeping costs down

The Explorer's review step names every party that will bill a job before it starts.
A transcript's `total_cost` covers the advisor only (the token price for
`anthropic`, OpenRouter's figure for `openrouter`, nothing for `echo`);
`persona_total_cost` and the `persona_*` token fields cover the learner LLM.
The Explorer shows recorded spend on dataset cards and conversations; the API
exposes token counts only. Judges are on each `EvalResult`. Your providers'
consoles remain the source of truth for the full account bill.

The persona runs with adaptive thinking at high effort by default, which makes it the
largest line on most bills. The levers:

| Lever | Effect |
|---|---|
| `ANTHROPIC_THINKING_TYPE=disabled` (or a lower `ANTHROPIC_THINKING_EFFORT`) | Persona thinking off (or shorter) for new jobs |
| `MAX_MESSAGES_PER_TRANSCRIPT` | Caps each conversation; it counts both sides, so the default 40 is twenty learner turns |
| A target's `effort` and `max_tokens` | The advisor's thinking and reply length (`anthropic`), reply length (`openrouter`) |
| `PERSONA_MAX_RETRIES`, `ANTHROPIC_ADVISOR_MAX_RETRIES`, `OPENROUTER_MAX_RETRIES` | Every retry is billed; lower caps fail sooner instead of paying again |
| Job size and Auto-evaluate | Conversations = personas × goals × multiplier; Auto-evaluate adds conversations × evals judge calls |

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
whatever `just load-content` loads and never overwrites it. Once real content is
loaded, the bench pages and the job and evaluation pickers hide the `demo_*`
items, though the demo runs still open. See
[Eval Explorer](../features/explorer.md) for what the UI shows.

## Building the image

The same `Dockerfile` serves development (bind-mounted) and a hosted deployment:

```bash
docker build -t careerbench-runner:local .
```

Run it with `DJANGO_SETTINGS_MODULE=careerbench_runner.settings.production` and the
same environment variables as `.env`, with `DJANGO_SECRET_KEY` set to a real secret
(the placeholders in `.env.example` are refused), `DJANGO_ALLOWED_HOSTS` set to your
domain and `DJANGO_CSRF_TRUSTED_ORIGINS` to `https://` plus that domain. Put it behind a
proxy that sets `X-Forwarded-Proto: https`. Mount or copy the bench content where `load_content`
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
| Postgres from your machine | `127.0.0.1:5433`, user and database `careerbench` |
| 401 or "Could not check the model" when creating a target | The interface's key is missing or wrong (Settings shows each key's last four characters and whether it comes from the page or `.env`), or `.env` changed without `just up -d`. For `openrouter`, `OPENROUTER_BASE_URL` must be OpenRouter, not Anthropic: use an `anthropic` target for Claude directly |
| "does not serve a model called" | The model id is in the other provider's form: Anthropic takes `claude-sonnet-4-6`, OpenRouter `anthropic/claude-sonnet-4.6` |
| `rev-parse` errors from `load-content` | The item's folder is not committed in the content repo; `git add` it and commit ([Editing content](../concepts/evals-and-content.md#editing-content)) |
| "can't run here: tool server ... isn't bound" from `load-content`, or an eval left out of a run | The eval calls MCP tools; bind the server it names in `JUDGE_TOOL_SERVERS` and `just up -d` ([Tool servers](../dynamic-evals/tool-servers.md)). `career_pathways` is already bound by default, so this means another server |
| Tool-calling results erroring with "refresh refused ... bind a new refresh token" | An OAuth-bound server rejected the stored refresh token (revoked, expired, or spent by something else). Get a new refresh token from the server's owner, put it in `JUDGE_TOOL_SERVERS` and `just up -d`; the runner starts over from it |
| MCP / tool steps failing under load (`MCPError(-32603)` and similar) | Set `EVAL_DISPATCH_SEQUENTIAL=1` and `just up -d` so sync-mode pairs run one after another; leave it off for normal throughput. Concurrent eval runs can still overlap |
| `{"detail": "Unauthorized"}` from curl | `RUNNER_API_KEY` is empty in this terminal (`echo $RUNNER_API_KEY`; `export` lasts one window), or the key was revoked in the admin |
| A code change has no effect on conversations | The workers still run the old code: `docker compose restart worker worker-eval beat` |
| Another device can't reach the stack | Ports are bound to `127.0.0.1` by default ([Network exposure](#network-exposure)) |
| 400 Bad Request on every page | The address in the browser isn't in `DJANGO_ALLOWED_HOSTS` |
| 403 "CSRF verification failed" on a form | You reached the stack through a tunnel or HTTPS proxy; add its origin to `DJANGO_CSRF_TRUSTED_ORIGINS` |
