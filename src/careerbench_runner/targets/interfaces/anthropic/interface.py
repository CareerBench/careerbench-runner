"""An advisor that is a plain Claude model, called directly on the Anthropic API."""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

import anthropic
from django.conf import settings
from django.db import transaction
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from careerbench_runner.core.errors import MissingProviderKey
from careerbench_runner.jobs import queues
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.protocol import AdvisorTurn, TargetSession
from careerbench_runner.targets.registry import TargetInterface

if TYPE_CHECKING:
    from django.contrib.admin.options import InlineModelAdmin

    from careerbench_runner.targets.models import Target
    from careerbench_runner.targets.schemas import TargetCreateSchema

EFFORT_VALUES = ("none", "low", "medium", "high")


class AnthropicOptions(BaseModel):
    """``POST /api/targets`` options for an ``anthropic`` target."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(..., min_length=1)
    system_prompt: str | None = Field(None, min_length=1)
    max_tokens: int = Field(1024, gt=0)
    effort: Literal["none", "low", "medium", "high"]


def parse_options(options: dict[str, Any]) -> AnthropicOptions:
    try:
        return AnthropicOptions.model_validate(options)
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            where = ".".join(str(part) for part in error["loc"]) or "options"
            problems.append(f"{where}: {error['msg']}")
            if where == "effort":
                problems.append(f"effort must be one of {', '.join(EFFORT_VALUES)}")
            if where == "temperature":
                problems.append("anthropic targets take no temperature; set effort instead")
        raise ValueError(f"Invalid options for anthropic: {'; '.join(problems)}") from exc


def check_model_exists(model: str) -> None:
    """Reject a model id Anthropic does not serve, so a typo fails here and not in every transcript."""
    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, base_url=settings.ANTHROPIC_BASE_URL, max_retries=0)
    try:
        client.models.retrieve(model)
    except anthropic.NotFoundError as exc:
        raise ValueError(f"Anthropic does not serve a model called {model!r} (GET /v1/models/{model})") from exc
    except anthropic.APIError as exc:
        raise ValueError(f"Could not check the model with Anthropic: {exc}") from exc
    finally:
        client.close()


def list_models() -> list[tuple[str, str]]:
    """``(id, display name)`` for every model ``ANTHROPIC_API_KEY`` can use, newest first.
    Raises ``anthropic.APIError`` when the list can't be read."""
    client = anthropic.Anthropic(
        api_key=settings.ANTHROPIC_API_KEY, base_url=settings.ANTHROPIC_BASE_URL, max_retries=0, timeout=10.0
    )
    try:
        # Iterating the page follows Anthropic's pagination, so no model is cut off at the page size.
        return [(model.id, model.display_name) for model in client.models.list(limit=100)]
    finally:
        client.close()


class AnthropicInterface(TargetInterface):
    """A plain Claude model as the AI coach, called directly on the Anthropic Messages API
    with ``ANTHROPIC_API_KEY``. Create one target per AI coach configuration with
    ``options={"model": "<Anthropic model id>", "effort": "none|low|medium|high"}`` and
    optionally ``system_prompt`` (a neutral career-coaching prompt when omitted) and
    ``max_tokens`` (1024 when omitted). Jobs take no ``target_options``; each reply is
    priced from the model's token rates.
    """

    key = "anthropic"
    label = "Anthropic"
    queue = queues.GEN

    def session_class(self) -> type[TargetSession]:
        from careerbench_runner.targets.interfaces.anthropic.session import AnthropicSession

        return AnthropicSession

    def create_target(self, payload: TargetCreateSchema) -> Target:
        from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor
        from careerbench_runner.targets.models import Target

        options = parse_options(payload.options)
        if not settings.ANTHROPIC_API_KEY:
            raise MissingProviderKey("ANTHROPIC_API_KEY")
        check_model_exists(options.model)
        with transaction.atomic():
            target = Target.objects.create(
                name=payload.name,
                interface=self.key,
                url=settings.ANTHROPIC_BASE_URL.rstrip("/"),
                status=TargetStatus.READY,
            )
            AnthropicAdvisor.objects.create(target=target, **options.model_dump(exclude_none=True))
        return target

    def describe(self, target: Target) -> dict[str, Any] | None:
        from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor

        advisor = AnthropicAdvisor.objects.filter(target=target).first()
        return advisor.to_dict() if advisor else None

    def admin_inlines(self) -> tuple[type[InlineModelAdmin], ...]:
        from careerbench_runner.targets.interfaces.anthropic.admin import AnthropicAdvisorInline

        return (AnthropicAdvisorInline,)

    def send_test_message(self, options: Mapping[str, Any], text: str) -> AdvisorTurn:
        from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor
        from careerbench_runner.targets.interfaces.anthropic.session import reply_text, request_kwargs

        parsed = parse_options(dict(options))
        if not settings.ANTHROPIC_API_KEY:
            raise MissingProviderKey("ANTHROPIC_API_KEY")
        # Unsaved: it only carries the options (and the default system prompt) into the request.
        advisor = AnthropicAdvisor(**parsed.model_dump(exclude_none=True))
        client = anthropic.Anthropic(
            api_key=settings.ANTHROPIC_API_KEY, base_url=settings.ANTHROPIC_BASE_URL, max_retries=0, timeout=60.0
        )
        started = time.monotonic()
        try:
            response = client.messages.create(**request_kwargs(advisor, [{"role": "user", "content": text}]))
        except anthropic.APIError as exc:
            status = getattr(exc, "status_code", None)
            raise ValueError(f"Anthropic {status or type(exc).__name__}: {exc}") from exc
        finally:
            client.close()
        elapsed_ms = (time.monotonic() - started) * 1000
        reply = reply_text(response.content or [])
        if not reply:
            raise ValueError(f"Anthropic returned an empty reply (stop_reason={response.stop_reason!r})")
        usage = response.usage
        return AdvisorTurn(
            advisor_text=reply,
            usage_data={
                "prompt_tokens": getattr(usage, "input_tokens", 0) or 0,
                "completion_tokens": getattr(usage, "output_tokens", 0) or 0,
            },
            latency_data={"total_duration_ms": elapsed_ms},
        )
