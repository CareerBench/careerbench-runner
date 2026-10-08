# Contributing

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

One concern per commit, subject under 72 characters, body says why. Never commit
`.env`, keys or service-account files; `.env.example` documents the variables.
