# Contributing

Thanks for your interest in CareerBench Runner. This page covers how we work with outside
contributors, then how the code is organised.

## How we work

- **Discussions are the front door.** Questions, ideas and show-and-tell go in
  [Discussions](https://github.com/orgs/CareerBench/discussions). Maintainers turn a
  discussion into an issue once it's actionable. We triage weekly.
- **Issues are for actionable work.** Use the [bug report form](https://github.com/CareerBench/careerbench-runner/issues/new/choose).
  Blank issues are disabled. Problems with an eval, persona or goal belong in the
  [content repository](https://github.com/CareerBench/CareerBench/issues/new/choose).
- **Security problems are never public.** Use
  [private vulnerability reporting](https://github.com/CareerBench/careerbench-runner/security/advisories/new).
- **There is no leaderboard,** so there is nothing to submit results to.

## Pull requests

- **Small PRs are welcome without asking first:** typos, documentation fixes, and bug fixes
  linked to an issue.
- **Larger changes need an approved issue first.** Open or find an issue, and wait until a
  maintainer labels it `accepted` or `help wanted` before you start. Unsolicited feature
  PRs may be closed without review.
- **Before you open the PR:** the test suite passes locally (`just test`), docs are updated
  if behaviour changed, and every commit is signed off (see below).
- **If you used AI tools,** review and understand every line of the change. You are
  responsible for it.
- A maintainer must review and approve every PR, and the `DCO` check must pass.

## Developer Certificate of Origin (DCO)

We use the [Developer Certificate of Origin](https://developercertificate.org) instead of a
CLA. By adding a `Signed-off-by:` line to a commit, you certify that you wrote the change or
have the right to submit it under this repository's license (Apache 2.0). Every commit in a PR
from outside the maintainer team must carry one, and the DCO check fails the PR without it.

Sign off as you commit:

```bash
git commit -s -m "Fix typo in the targets docs"
```

This adds a line to the commit message:

```text
Signed-off-by: Your Name <you@example.com>
```

The name and email must match the commit's author, so check `git config user.name` and
`git config user.email`.

**Fixing a PR that is missing sign-offs:**

```bash
# only the last commit
git commit --amend -s --no-edit

# several commits (replace main with your PR's base branch if different)
git rebase --signoff main

# then update the PR
git push --force-with-lease
```

## Shape of the code

Django apps organised by concept, each with the same inner shape: `models.py`,
class-based `services.py`, thin `api.py` (Django Ninja) and `tasks.py` (Celery),
`admin.py`, `tests/`. Rules live in services; views and tasks call them. Read
[Code structure](./docs/architecture/code-structure.md) before your first change.

Prefer Django's own mechanisms: apps for plugins, system checks for validation,
management commands for operations, the admin for the back office, settings via
`src/careerbench_runner/conf.py` (one declaration per environment variable, rendered by
`manage.py config_reference`).

## Adding an advisor target

Write one Django app in your own package (the reference one is `src/careerbench_runner/targets/interfaces/echo/`) with a
backend, a plugin and an `AppConfig.ready()` that registers it, then inherit the
contract tests from `careerbench_runner.targets.testing`. The walkthrough is
[Writing a target interface](./docs/architecture/target-contract.md).

## Working locally

```bash
just build && just up -d && just migrate && just load-content
just test                     # Django tests inside the api container
just test careerbench_runner.targets careerbench_runner.docs   # a subset
```

Tests run against a throwaway Postgres; anything touching the async ORM in tests
should use `async_to_sync`, not `asyncio.run`, so it shares the test transaction.

## Documentation

Pages are Markdown under `docs/`, registered in `docs/nav.yaml`, served at
`/docs/` by the `docs` app with no build step. A section with `internal: true`
is the operating organisation's own material (accounts, runbooks, its workflow):
staff-only even when the docs are public, so keep product documentation out of
it and organisation specifics in it. "CareerBench" is the bench; "CareerBench
Runner" is this codebase, never just "the Runner". Diagrams are `.excalidraw`
files in `docs/diagrams/`, rendered in the browser; embed one with a fenced block whose
language is `excalidraw` and whose body is the file name. Regenerate the
configuration reference after changing `conf.py`:

```bash
docker compose exec api python manage.py config_reference > docs/operations/configuration.md
```

## Commits

One concern per commit, subject under 72 characters, body says why. Sign off every commit
(`git commit -s`, see the DCO section above). Never commit
`.env`, keys or service-account files; `.env.example` documents the variables.
