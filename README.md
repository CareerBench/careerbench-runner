# CareerBench

> **Pre-release: embargoed.** This repository is shared in confidence ahead of its public release. Until the embargo lifts (target: December 7, 2026), access is restricted and all rights are reserved. Please do not redistribute it. The open-source license in this repository takes effect when the embargo is lifted.

**CareerBench** is a standardized quality-evaluation system for AI career coaching — a bench
focused on career navigation. It is a structured collection of evals that measures how well an
AI tool handles real-world career-navigation tasks, grounded in coaching pedagogy and in
expert-defined standards for what "good" looks like.

It scores a tool against realistic scenarios and user personas, applies rubric-based grading
(LLM judges validated against external human graders), and returns a quality signal — pass
rates and scores — that tells us whether the tool clears the bar. It is the descendant of
CareerBench v.0, which has already been built and tested.

## Mission

The people leaning hardest on these tools are often those furthest from opportunity. Defining
and enforcing a quality standard for AI career coaching directly extends the mission to
democratize access to career information and advice for underrepresented people, while ensuring
the guidance millions receive is actually worth trusting.

## How it works

- **Realistic scenarios & personas** — evaluates tools against real-world career-navigation
  tasks and representative user personas.
- **Rubric-based grading** — applies expert-defined rubrics for what "good" looks like, using
  LLM judges validated against external human graders.
- **Quality signal** — returns pass rates and scores that indicate whether a tool clears the
  quality bar.

## This repository: CareerBench Runner

CareerBench Runner is a software package for running the benchmark. The **careerbench-content** repo is a sibling repository that contains user personas, goals and evals. During development, this repo is called `eval-persona-goal-content`, but its name at launch will be either `careerbench` or `careerbench-content`. 
**CareerBench Runner**, this codebase, runs the bench against an advisor. A persona (a scripted
learner played by an LLM) talks to an **advisor target** for a few turns towards a goal;
every conversation is judged against the evals by a panel of LLM judges, one call per pair or
through the providers' Batch API. Run the same bench against two versions of an advisor and
`GET /api/compare` says whether the change made coaching better, with the n behind every rate.

Advisors are plugins: a target interface is one Django app implementing one session class and
a few optional hooks. CareerBench Runner ships a reference interface, `echo`, so a fresh checkout runs
end to end; `openrouter`, which benches any model OpenRouter serves with a system prompt; and
`anthropic`, which benches a Claude model directly on the Anthropic API. Your advisor is one app of your own
([Writing a target interface](./docs/architecture/target-contract.md)).

**Documentation** lives in [`docs/`](./docs/index.md) and is served by the app at `/docs/`.
Start with [What CareerBench Runner is](./docs/index.md),
[Running it locally](./docs/operations/running-locally.md) and
[Code structure](./docs/architecture/code-structure.md).

## Quick start

You need Docker (Docker Desktop, or Docker Engine with the Compose plugin). No API keys are
needed to start the Runner or to browse the bench; keys are only needed to run jobs (see
[Keys](#keys) below).

**1. Put the bench content next to this folder.** The Runner reads it from a sibling folder
named `eval-persona-goal-content`:

```text
some-folder/
├── careerbench-runner/           this repository
└── eval-persona-goal-content/    the bench content
```

```bash
git clone https://github.com/CareerVillage/eval-persona-goal-content.git ../eval-persona-goal-content
```

If your copy of the content has another name or lives elsewhere, set
`CAREERBENCH_CONTENT_DIR` in `.env` to its path instead (relative to this folder, or
absolute), for example `CAREERBENCH_CONTENT_DIR=../careerbench-content`. The content folder
must be a git checkout, because the Runner records which commit it loaded.

**2. Start the Runner** from this folder. The first build takes a few minutes:

```bash
docker compose up -d --build
```

([`just`](https://github.com/casey/just) users: `just build && just up -d` does the same. Every
`just` command is a one-line `docker compose` command; see the [`justfile`](./justfile).)

**3. Open http://127.0.0.1:1080/** and go to **Settings**. Click **Load content** to load the
personas, goals and evals. No account or password is needed while the Runner only listens on
this machine (see `LOCAL_NO_LOGIN` in `.env.example`).

You can now browse the bench under **Bench content**. To run it, add a provider key on
**Settings**, then create a target and start a job from **New job**.
[Your first job](./docs/operations/first-job.md) walks through it, and through the same steps
with Swagger or curl. `just admin`, `just load-content` and `just apikey-create` do the same
from a terminal.

To stop the Runner, run `docker compose down` from this folder. Your data is kept for next
time; `docker compose down -v` deletes it too.

**Already ran the Runner from another folder named `careerbench-runner`?** Docker Compose
names a stack after its folder, so a second copy would share the first one's database. Give
the new copy its own name with `-p` on every command (for example
`docker compose -p careerbench-checkpoint up -d --build`), and stop the other stack first or
change the ports in `.env` (`CAREERBENCH_PORT` and friends), because both use port 1080.

[`bench-content-sample`](https://github.com/CareerBench/bench-content-sample) is a small
stand-in for the bench content: two personas and two goals, enough to try a job, and no evals.
Any repository in the bench content layout (published `personas/`, `goals/` and `evals/`, see
[Bench content and evals](./docs/concepts/evals-and-content.md)) can stand in for the bench
content.

### Keys

Save keys on the **Settings** page, or put them in `.env` (copy `.env.example`); a key saved on
Settings wins over `.env`.

| Key | Needed for |
|---|---|
| none | Starting the Runner, loading content and browsing personas, goals and evals |
| `ANTHROPIC_API_KEY` | Running jobs: the persona (by default), the applicability gate, the judges and the `anthropic` target |
| `OPENAI_API_KEY` | Evals whose judges include OpenAI models. Each eval's page in the Explorer lists its judges under **Judged by**. Without the key, those evals' judge calls fail |
| `OPENROUTER_API_KEY` | The `openrouter` target, and judges from any other vendor |

**Judges from other vendors.** An eval's judge can be any `vendor/model`. `anthropic/…` and
`openai/…` are called directly; every other vendor, for example `google/gemini-2.5-pro`, goes
through [OpenRouter](https://openrouter.ai/models) and needs only `OPENROUTER_API_KEY`. No code
change is needed.

Two single-key setups:

- **Anthropic only:** `ANTHROPIC_API_KEY` runs the persona (the default provider), an
  `anthropic` target and the judges, so it covers generation and evaluation.
- **OpenRouter only, synthetic data:** set `PERSONA_LLM_PROVIDER=openrouter` with an
  OpenRouter model id in `PERSONA_ROLEPLAYING_LLM` and use an `openrouter` target. Judging
  still needs `ANTHROPIC_API_KEY`, so leave Auto-evaluate off.

See [Targets](./docs/concepts/targets.md). Every job makes paid calls (the persona always, the
advisor unless it is `echo`, the judges when auto-evaluating); the Explorer shows which
before a job starts.

| Surface | URL |
|---|---|
| API and Swagger | http://127.0.0.1:1080/api/docs |
| Eval Explorer (targets, new jobs, results) | http://127.0.0.1:1080/ |
| Documentation | http://127.0.0.1:1080/docs/ |
| Admin | http://127.0.0.1:1080/admin/ |

Tests: `just test`. Configuration: [`docs/operations/configuration.md`](./docs/operations/configuration.md),
generated from `src/careerbench_runner/conf.py`.

## Layout

| Path | What |
|---|---|
| `src/careerbench_runner/` | CareerBench Runner: settings and `conf.py`, `core` (platform), `content`, `targets` (+ the `echo`, `openrouter` and `anthropic` interfaces), `conversation`, `jobs`, `evals`, `compare`, `explorer`, `docs`, `llm` |
| `docs/` | Documentation pages and Excalidraw diagrams, served at `/docs/` |
| `docker/`, `Dockerfile`, `docker-compose.yml` | One image for the api, the workers and beat; the compose stack |
| `../eval-persona-goal-content/` | The bench content, a sibling checkout next to this one (not part of this repository) |

## Stack

Python 3.14+, Django 5, Django Ninja, Celery with Redis, Postgres, uvicorn.

## License

CareerBench Runner is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE). The names are covered separately in [TRADEMARKS.md](TRADEMARKS.md).

The bench (personas, goals, and evals) is a separate repository and is not covered by this license.

