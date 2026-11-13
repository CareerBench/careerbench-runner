# Writing a target interface

A **target** is an advisor CareerBench Runner can talk to. A **target interface** is the
code that knows how: a Django app with one session class, one interface
declaration, and a registration when the app loads. Nothing outside the app
changes.

## 1. The session

Subclass `TargetSession` from `careerbench_runner.targets.protocol`. The conversation runner
constructs one per transcript and drives it: `open` once, `send_learner_message`
per learner turn, `close` in a `finally`. A session is the advisor's side of the
exchange: it receives what the learner said and returns what the advisor replied.

```python
# src/careerbench_runner/targets/interfaces/echo/session.py
from careerbench_runner.targets.protocol import TargetSession, AdvisorError, AdvisorTurn


class EchoSession(TargetSession):
    """An advisor that repeats the learner. Useful as a smoke target."""

    async def open(self) -> None:
        # Create whatever the advisor needs. Persist identifiers on
        # self.transcript if you have any (an advisor-side user, an agent session id).
        self.turns = 0

    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        self.turns += 1
        if not learner_message.strip():
            raise AdvisorError("empty message", reason="api_error")
        return AdvisorTurn(
            advisor_text=f"You said: {learner_message}",
            advisor_message_uuid=None,     # runner synthesises ids when absent
            usage_data={"prompt_tokens": 0, "completion_tokens": 0},
            latency_data={"ttft_ms": 1.0, "total_duration_ms": 2.0},
        )

    async def close(self) -> None:
        return None
```

What the runner expects from a `AdvisorTurn`:

| Field | Meaning |
|---|---|
| `advisor_text` | The advisor's reply |
| `learner_message_uuid`, `advisor_message_uuid` | Ids to store the two messages under; synthesised when `None` |
| `usage_data` | Token counts: `prompt_tokens`, `completion_tokens` or `response_tokens`, `cached_tokens` |
| `latency_data` | `ttft_ms`, `total_duration_ms`, optional `token_stats` |
| `events` | `AdvisorEvent`s: tool calls, thinking, system events the advisor produced during the turn |
| `cost_usd` | Report your own cost instead of the token-price estimate |

Errors:

- Raise `AdvisorError(message, reason=...)` to end the conversation; `reason`
  becomes the transcript's `completion_reason` (`api_error` by default).
- Raise `SessionConnectError(reason, message)` from `open` when the advisor is
  unreachable.
- Raise `AdvisorSoftError(message, turn=..., max_attempts=..., backoff=...)` when
  the advisor answered with an error turn worth storing and re-sending; the runner
  persists `turn` as an error message and retries with your backoff schedule.

## 2. The interface

```python
# src/careerbench_runner/targets/interfaces/echo/interface.py
from careerbench_runner.jobs import queues
from careerbench_runner.targets.registry import TargetInterface


class EchoInterface(TargetInterface):
    key = "echo"                    # stored on Target.interface
    label = "Echo (smoke)"
    queue = queues.GEN        # which worker runs these conversations

    def session_class(self):
        from careerbench_runner.targets.interfaces.echo.session import EchoSession
        return EchoSession
```

The class docstring's first paragraph is the interface's description in
`GET /api/targets/interfaces` and the admin, so write it for the person choosing
an interface.

Everything else is a hook with a default. Override what your advisor needs:

| Hook | Default | Override when |
|---|---|---|
| `is_default` + `default_target()` | `False` | Jobs without a `target_id` should use this interface; return the field values of the target to create |
| `create_target(payload)` | a static endpoint: `url` required, `ready` at once, `options` rejected | You start your own runtimes: read `payload.options` (your shape), create the `Target` as `provisioning`, queue the work, keep your own row one-to-one with it |
| `describe(target)` | `None` | You have more to show than the row; the dict is `details` on the target in the API |
| `request_teardown(target, force=)` | flips the status to `torn_down` | You started something that must be stopped |
| `create_job_target(name, previous=)` | none: no target per dataset | Each dataset should get a runtime of its own. Create the row as `create_target` does and queue the work with `transaction.on_commit`. The Explorer then offers "New *label*" on the dataset form; the job is built against the `provisioning` row, starts from `mark_ready` and is torn down when the dataset ends. `previous` is the dataset's earlier target when a resume replaces one that is gone |
| `admin_inlines()` | `()` | Your row deserves a panel on the Target admin page |
| `validate_goals(goals)` | no-op | Some goals cannot run against this advisor; raise `ValueError` at job submission. `load-content` also calls it, one goal at a time, and prints each refusal as a warning |
| `validate_target_options(options)` | rejects any options | Jobs may pass per-job knobs (`SyntheticJob.target_options`); return the normalised dict |
| `describe_target_options(options)` | `""` | The Explorer should label runs by those knobs |
| `persona_prompt_addendum()` | `""` | The persona must know something about this advisor's UI or conventions |

An interface that provisions keeps everything about it in its own app (a runtime
model one-to-one with `Target`, a lifecycle service, Celery tasks on a queue of
its own, a reaper, provisioner classes with `provision`, `health`, `teardown`);
the core only ever sees the `Target` row and the hooks. When a runtime answers,
call `TargetService().mark_ready(target, url)`; when it never will,
`TargetService().mark_failed(target, reason)`. Both move the row out of
`provisioning` and start, or fail, the datasets waiting for it.

## 3. The app

```python
# src/careerbench_runner/targets/interfaces/echo/apps.py
from django.apps import AppConfig


class EchoConfig(AppConfig):
    name = "careerbench_runner.targets.interfaces.echo"
    label = "echo"

    def ready(self) -> None:
        from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
        from careerbench_runner.targets.registry import registry
        registry.register(EchoInterface)
```

Add `"careerbench_runner.targets.interfaces.echo"` to `INSTALLED_APPS`. That is the whole integration:
`GET /api/targets/interfaces` now lists `echo`, `POST /api/targets` accepts
`interface="echo"`, dispatch routes its conversations to `queues.GEN`, and
the admission gate counts them against that queue's cap.

The app can live outside this repository. Any importable Django app that
registers an interface works, so a third-party target interface is a normal
Python package.

## 4. Checks and tests

`manage.py check` validates every registered interface (the session class is a
`TargetSession`, provisioners are `Provisioner`s, exactly one default, the queue
is known). Failures name the interface class.

Inherit the contract tests in your app's test suite:

```python
# src/careerbench_runner/targets/tests/test_echo_interface.py
from django.test import SimpleTestCase, TestCase

from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
from careerbench_runner.targets.interfaces.echo.session import EchoSession
from careerbench_runner.targets.testing import TargetInterfaceContract, TargetSessionContract


class EchoInterfaceTests(TargetInterfaceContract, SimpleTestCase):
    interface_class = EchoInterface


class EchoSessionTests(TargetSessionContract, TestCase):
    def make_session(self):
        return EchoSession(self.transcript)   # create a Transcript in setUp
```

`TargetInterfaceContract` checks the declarations; `TargetSessionContract` drives a
real `open` → `send_learner_message` → `close` cycle against whatever fakes `make_session` wires.
The shipped `echo` interface uses the same mixins: see
`src/careerbench_runner/targets/tests/test_echo_interface.py`. `careerbench_runner.targets.testing.temporary_interface(cls)`
registers an interface for one test.

## Settings

Read your own settings the Django way (`getattr(settings, "ECHO_URL", ...)`), or
add a section to `careerbench_runner/conf.py` so they appear in the generated
[configuration reference](../operations/configuration.md). Provider secrets for
provisioned runtimes should reach the runtime, not CareerBench Runner: a cloud
provisioner, for example, passes only the content pin as an override and lets the
task definition inject secrets.
