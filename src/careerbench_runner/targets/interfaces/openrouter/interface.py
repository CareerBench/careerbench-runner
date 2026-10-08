"""An advisor that is a plain LLM served through OpenRouter."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from careerbench_runner.jobs import queues
from careerbench_runner.llm.openrouter_client import check_model_exists
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.protocol import TargetSession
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
    """A plain LLM as the advisor, called through OpenRouter's chat completions API. Create
    one target per advisor configuration with ``options={"model": "<openrouter model id>"}``
    and optionally ``system_prompt`` (a neutral career-advisor prompt when omitted),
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
            raise ValueError("OPENROUTER_API_KEY is not set in this deployment")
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
