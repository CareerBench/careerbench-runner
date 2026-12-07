# CareerBench Runner

This repository is in very active development, so its features, pages and commands may
change.

**CareerBench** is an open benchmark for the quality of AI career coaching: realistic personas
and goals, and rubric-based quality criteria graded by LLM judges validated against expert human graders.
50 organizations contributed to it. The bench itself (every persona, goal and quality
criterion, with how far each has been validated) lives in the sibling repository
[CareerBench](https://github.com/CareerBench/CareerBench). Its README
explains what CareerBench is, who made it, and how the content was made and validated.

In web addresses and in file and folder names, a quality criterion is called an **eval**.

## This repository: CareerBench Runner

**CareerBench Runner** is a software package for running the bench against an AI career coaching agent (an AI coach, for short). A
persona (a scripted learner played by an LLM) talks to the AI coach, set up as a **target**, for a few turns
towards a goal; every conversation is judged against the quality criteria by a panel of LLM judges, one
call per pair or through the providers' Batch API. Run the same bench against two versions of
an AI coach and `GET /api/compare` says whether the change made coaching better, with the n
behind every rate. Its **Explorer** is a web UI for browsing the bench, starting jobs and
exploring the results.

The Runner reports a pass rate for each criterion. CareerBench doesn't have an overall score yet;
the scoring approach is planned for the first quarter of 2027 (see the content README).

AI coaches are plugins: a target interface is one Django app implementing one session class and
a few optional hooks. CareerBench Runner ships a reference interface, `echo`, so a fresh checkout runs
end to end; `openrouter`, which benches any model OpenRouter serves with a system prompt; and
`anthropic`, which benches a Claude model directly on the Anthropic API. Your AI coach is one app of your own
([Writing a target interface](./docs/architecture/target-contract.md)).

The bench content lives in its own repository, and the Runner reads it from there. Load
content copies the personas,
goals and criteria (published and proposed) into the Runner's database, records the content
commit it loaded, and takes the label filters from the content's label schemas.

**Documentation** lives in [`docs/`](./docs/index.md) and is served by the app at `/docs/`.
Start with [What CareerBench Runner is](./docs/index.md),
[Running it locally](./docs/operations/running-locally.md) and
[Code structure](./docs/architecture/code-structure.md).

## Quick start

You need Docker (Docker Desktop, or Docker Engine with the Compose plugin). No API keys are
needed to start the Runner or to browse the bench; keys are only needed to run jobs (see
[Keys](#keys) below).

Set it up in seven steps:

1. **Clone the Runner and the bench content into the same folder:**

   ```text
   some-folder/
   ├── careerbench-runner/     this repository
   └── CareerBench/            the bench content
   ```

   ```bash
   git clone https://github.com/CareerBench/CareerBench.git
   git clone https://github.com/CareerBench/careerbench-runner.git
   ```

   The Runner looks for the content in a sibling folder named `CareerBench`. The content
   folder must be a git checkout, because the Runner records which commit it loaded. If your
   checkout has another name or location, set `CAREERBENCH_CONTENT_DIR` in `.env` to its
   path (relative to the Runner's folder, or absolute) and run `docker compose up -d`.

2. **Start the Runner.** The first build takes a few minutes:

   ```bash
   cd careerbench-runner
   docker compose up -d --build
   ```

   ([`just`](https://github.com/casey/just) users: `just build && just up -d` does the same.
   Every `just` command is a one-line `docker compose` command; see the
   [`justfile`](./justfile).)

3. **Load the bench content.** Open http://127.0.0.1:1080/settings/ and click **Load content**.
   This copies the personas, goals and criteria into the Runner's database; until you do it,
   the **Bench content** pages are empty. No account or password is needed while the Runner
   only listens on this machine (see `LOCAL_NO_LOGIN` in `.env.example`).
4. **Open http://127.0.0.1:1080/** and browse the bench under **Bench content**. You don't
   need an API key to browse.
5. **To run the bench, add an API key** on **Settings** (see [Keys](#keys) for which one).
6. **Create a target** in the Explorer. A target is the AI coach you want to test. The `echo`
   target needs no key and is the cheapest way to try the whole pipeline.
7. **Start a job** from **New job**.

For a first test, use a low-cost model, two personas and two goals. That makes four
conversations. [Your first job](./docs/operations/first-job.md) walks through it, and through
the same steps with Swagger or curl. `just admin`, `just load-content` and `just apikey-create`
do the same from a terminal.

To stop the Runner, run `docker compose down` from this folder. Your data is kept for next
time; `docker compose down -v` deletes it too.

**Already ran the Runner from another folder named `careerbench-runner`?** Docker Compose
names a stack after its folder, so a second copy would share the first one's database. Give
the new copy its own name with `-p` on every command (for example
`docker compose -p careerbench-checkpoint up -d --build`), and stop the other stack first or
change the ports in `.env` (`CAREERBENCH_PORT` and friends), because both use port 1080.

[`bench-content-sample`](https://github.com/CareerBench/bench-content-sample) is a small
stand-in for the bench content: two personas and two goals, enough to try a job, and no criteria.
Any repository in the bench content layout (published `personas/`, `goals/` and `evals/`, see
[Bench content and evals](./docs/concepts/evals-and-content.md)) can stand in for the bench
content.

### Keys

Save keys on the **Settings** page, or put them in `.env` (copy `.env.example`, which lists every
setting; `.env` is optional). A key saved on Settings wins over `.env`.

| Key | Needed for |
|---|---|
| none | Starting the Runner, loading content and browsing personas, goals and criteria |
| `ANTHROPIC_API_KEY` | Running jobs: the persona (by default), the applicability gate, the judges and the `anthropic` target |
| `OPENAI_API_KEY` | Criteria whose LLM judges include OpenAI models. Each criterion's page in the Explorer lists its judges under **Judged by**. Without the key, those judge calls fail |
| `OPENROUTER_API_KEY` | The `openrouter` target, and judges from any other vendor |
| `VERTEXAI_PROJECT_ID` | `vertexai/…` judges (Gemini on Vertex AI), which are off until `VERTEXAI_JUDGES_ENABLED=1`. Credentials come from `GCP_APP_CREDS_JSON` or Application Default Credentials |
| `JUDGE_TOOL_SERVERS` | Criteria whose steps call MCP tools: the URL and token (or OAuth refresh token) of each tool server they name. The Runner binds `career_pathways` by default with O@W's publishable CareerBench key; set this only to use your own key or add servers. Without a binding those criteria are left out of a run ([Tool servers](./docs/dynamic-evals/tool-servers.md)) |

**Judges from other vendors.** A criterion's LLM judge can be any `vendor/model`. `anthropic/…` and
`openai/…` are called directly; every other vendor, for example `google/gemini-2.5-pro`, goes
through [OpenRouter](https://openrouter.ai/models) and needs only `OPENROUTER_API_KEY`. No code
change is needed.

`vertexai/…` (for example `vertexai/gemini-2.5-pro`) calls Gemini on Vertex AI directly, as an
optional additional judge next to an Anthropic one. It is **off by default**: while
`VERTEXAI_JUDGES_ENABLED` is `0`, a `vertexai` judge is rejected in a request's `judges`, in
`JUDGE_PANEL` and in an eval's `judge_config`, and no job can call Vertex AI. Set it to `1`, plus
`VERTEXAI_PROJECT_ID`, to use it. Batch judging also needs `VERTEXAI_BATCH_URI`; without it,
`vertexai` judges run synchronously.

Two single-key setups:

- **Anthropic only:** `ANTHROPIC_API_KEY` runs the persona (the default provider), an
  `anthropic` target and the judges, so it covers generation and judging.
- **OpenRouter only, synthetic data:** set `PERSONA_LLM_PROVIDER=openrouter` with an
  OpenRouter model id in `PERSONA_ROLEPLAYING_LLM` and use an `openrouter` target. Judging
  still needs `ANTHROPIC_API_KEY`, so leave Auto-evaluate off.

See [Targets](./docs/concepts/targets.md). Every job makes paid calls (the persona always, the
AI coach unless it is `echo`, the judges when auto-evaluating); the Explorer shows which
before a job starts.

| Surface | URL |
|---|---|
| API and Swagger | http://127.0.0.1:1080/api/docs |
| Explorer (targets, new jobs, results) | http://127.0.0.1:1080/ |
| Settings (load content, provider keys) | http://127.0.0.1:1080/settings/ |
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
| `../CareerBench/` | The bench content, a sibling checkout next to this one (not part of this repository) |

## Stack

Python 3.14+, Django 5, Django Ninja, Celery with Redis, Postgres, uvicorn.

## Roadmap

CareerBench v1.0, including this Runner, is released on December 7, 2026, and new versions
will follow throughout 2027.

## How to get involved

- **Ask a question, share an idea or show what you built:** start a
  [discussion](https://github.com/orgs/CareerBench/discussions). Maintainers turn
  discussions into issues once they're actionable.
- **Report a bug:** open an issue with the [bug report form](https://github.com/CareerBench/careerbench-runner/issues/new/choose).
  Problems with the bench content (an eval, persona or goal) go to the
  [content repository](https://github.com/CareerBench/CareerBench/issues/new/choose).
- **Send a pull request:** small PRs (typos, docs, bug fixes linked to an issue) are welcome.
  Larger changes, for example a new target interface, need an issue that a maintainer has
  labeled `accepted` or `help wanted` first. Every commit needs a `Signed-off-by:` line
  (`git commit -s`). Read [CONTRIBUTING.md](./CONTRIBUTING.md) before you start.
- **Report a security problem:** use
  [private vulnerability reporting](https://github.com/CareerBench/careerbench-runner/security/advisories/new),
  not a public issue.

## Citation

If you use CareerBench Runner in your research, please cite it. GitHub's **Cite this
repository** button gives APA and BibTeX from [CITATION.cff](CITATION.cff). You can also use
this entry:

```bibtex
@software{careerbench_runner,
  author  = {{CareerBench Contributors}},
  title   = {{CareerBench Runner}},
  year    = {2026},
  version = {1.0.0},
  url     = {https://github.com/CareerBench/careerbench-runner},
  note    = {Licensed under Apache-2.0}
}
```

Also report the Runner version or commit you ran, and the commit of the bench content it
loaded (the Runner records it when you load content). The bench content has its own
[citation](https://github.com/CareerBench/CareerBench#citation).

## License

CareerBench Runner is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE). The names are covered separately in [TRADEMARKS.md](TRADEMARKS.md).

The bench (personas, goals, and quality criteria) is a separate repository,
[CareerBench](https://github.com/CareerBench/CareerBench). It is not
covered by this license; its content is licensed under CC BY 4.0.
