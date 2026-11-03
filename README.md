# CareerBench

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

Two things carry the name. The **bench** is content: personas, goals and evals, kept in
a sibling repository checked out as `eval-persona-goal-content`.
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

```bash
git clone https://github.com/CareerBench/bench-content-sample.git ../eval-persona-goal-content   # the bench content, a sibling checkout
cp .env.example .env            # one key is enough: ANTHROPIC_API_KEY, or OPENROUTER_API_KEY with PERSONA_LLM_PROVIDER=openrouter (see below)
just build && just up -d
just migrate
just admin <email> <password>   # superuser (the email is the login) for the Explorer, the docs and /admin/
just load-content               # personas, goals and evals from the bench checkout
just apikey-create dev          # optional, for Swagger and scripts; prints an `export RUNNER_API_KEY='...'` line
```

Then open http://127.0.0.1:1080/targets/new/, log in, create a target and start a job from
**New job**. [Your first job](./docs/operations/first-job.md) walks through it, and through the
same steps with Swagger or curl.

[`bench-content-sample`](https://github.com/CareerBench/bench-content-sample) holds two
personas and two goals, enough to run jobs; it has no evals yet, so eval runs need content
of your own. Any repository in the bench content layout (published `personas/`, `goals/` and
`evals/`, see [Bench content and evals](./docs/concepts/evals-and-content.md)) can stand in
for the bench content; check it out as `../eval-persona-goal-content`.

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

