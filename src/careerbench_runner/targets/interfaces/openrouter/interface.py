"""An advisor that is a plain LLM served through OpenRouter."""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import openai
from django.conf import settings
from django.db import transaction
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from careerbench_runner.core.errors import MissingProviderKey
from careerbench_runner.jobs import queues
from careerbench_runner.llm.openrouter_client import check_model_exists
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.protocol import AdvisorTurn, TargetSession
from careerbench_runner.targets.registry import TargetInterface

if TYPE_CHECKING:
    from django.contrib.admin.options import InlineModelAdmin

    from careerbench_runner.targets.models import Target
    from careerbench_runner.targets.schemas import TargetCreateSchema


class OpenRouterOptions(BaseModel):
    """``POST /api/targets`` options for an ``openrouter`` target."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(..., min_length=1)
    system_prompt: str | None = Field(None, min_length=1)
    temperature: float | None = Field(None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(None, gt=0)


def parse_options(options: dict[str, Any]) -> OpenRouterOptions:
    try:
        return OpenRouterOptions.model_validate(options)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'options'}: {e['msg']}" for e in exc.errors())
        raise ValueError(f"Invalid options for openrouter: {problems}") from exc


class OpenRouterInterface(TargetInterface):
    """A plain LLM as the AI coach, called through OpenRouter's chat completions API. Create
    one target per AI coach configuration with ``options={"model": "<openrouter model id>"}``
    and optionally ``system_prompt`` (a neutral career-coaching prompt when omitted),
    ``temperature`` and ``max_tokens``. Needs ``OPENROUTER_API_KEY``. Jobs take no
    ``target_options``; the cost each reply reports is the transcript's cost.
    """

    key = "openrouter"
    label = "OpenRouter"
    queue = queues.GEN

    def session_class(self) -> type[TargetSession]:
        from careerbench_runner.targets.interfaces.openrouter.session import OpenRouterSession

        return OpenRouterSession

    def create_target(self, payload: TargetCreateSchema) -> Target:
        from careerbench_runner.targets.interfaces.openrouter.models import OpenRouterAdvisor
        from careerbench_runner.targets.models import Target

        options = parse_options(payload.options)
        if not settings.OPENROUTER_API_KEY:
            raise MissingProviderKey("OPENROUTER_API_KEY")
        check_model_exists(options.model)
        with transaction.atomic():
            target = Target.objects.create(
                name=payload.name,
                interface=self.key,
                url=settings.OPENROUTER_BASE_URL.rstrip("/"),
                status=TargetStatus.READY,
            )
            OpenRouterAdvisor.objects.create(target=target, **options.model_dump(exclude_none=True))
        return target

    def describe(self, target: Target) -> dict[str, Any] | None:
        from careerbench_runner.targets.interfaces.openrouter.models import OpenRouterAdvisor

        advisor = OpenRouterAdvisor.objects.filter(target=target).first()
        return advisor.to_dict() if advisor else None

    def admin_inlines(self) -> tuple[type[InlineModelAdmin], ...]:
        from careerbench_runner.targets.interfaces.openrouter.admin import OpenRouterAdvisorInline

        return (OpenRouterAdvisorInline,)

    def send_test_message(self, options: Mapping[str, Any], text: str) -> AdvisorTurn:
        from careerbench_runner.targets.interfaces.openrouter.models import OpenRouterAdvisor

        parsed = parse_options(dict(options))
        if not settings.OPENROUTER_API_KEY:
            raise MissingProviderKey("OPENROUTER_API_KEY")
        # Unsaved: it only carries the options (and the default system prompt) into the request.
        advisor = OpenRouterAdvisor(**parsed.model_dump(exclude_none=True))
        kwargs: dict[str, Any] = {
            "model": advisor.model,
            "messages": [
                {"role": "system", "content": advisor.system_prompt},
                {"role": "user", "content": text},
            ],
        }
        if advisor.temperature is not None:
            kwargs["temperature"] = advisor.temperature
        if advisor.max_tokens is not None:
            kwargs["max_tokens"] = advisor.max_tokens
        client = openai.OpenAI(
            api_key=settings.OPENROUTER_API_KEY, base_url=settings.OPENROUTER_BASE_URL, max_retries=0, timeout=60.0
        )
        started = time.monotonic()
        try:
            response = client.chat.completions.create(**kwargs)
        except openai.OpenAIError as exc:
            status = getattr(exc, "status_code", None)
            raise ValueError(f"OpenRouter {status or type(exc).__name__}: {exc}") from exc
        finally:
            client.close()
        elapsed_ms = (time.monotonic() - started) * 1000
        choice = (response.choices or [None])[0]
        reply = ""
        if choice is not None:
            reply = (choice.message.content or "").strip()
        if not reply:
            raise ValueError("OpenRouter returned an empty reply")
        usage = response.usage
        return AdvisorTurn(
            advisor_text=reply,
            usage_data={
                "prompt_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                "completion_tokens": getattr(usage, "completion_tokens", 0) or 0,
            },
            latency_data={"total_duration_ms": elapsed_ms},
        )
