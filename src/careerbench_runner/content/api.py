"""Ninja API routes for bench content: goals, personas, evals."""
from __future__ import annotations

from asgiref.sync import sync_to_async
from django.http import HttpRequest
from ninja import Query, Router

from careerbench_runner.content.models import EvalDefinition, GoalDefinition
from careerbench_runner.content.schemas import EvalListItemSchema, GoalOutputSchema, PersonaOutputSchema
from careerbench_runner.content.services import PersonaQueryService, persona_to_schema

router = Router(tags=["Content"])


@router.get("/goals", response=list[GoalOutputSchema])
async def list_goals(request):
    """List published goals loaded via ``just load-content``.

    ``goal_id`` is the content-repo id to pass in ``goal_ids`` when submitting a
    job. ``external_refs`` holds advisor-side ids from the goal refs map;
    an interface that needs one documents its key.
    """

    def _list() -> list[GoalOutputSchema]:
        rows = GoalDefinition.objects.filter(status="published").order_by("slug")
        return [
            GoalOutputSchema(
                goal_id=g.content_id,
                slug=g.slug,
                name=g.name,
                description=g.description or None,
                external_refs=g.external_refs or {},
                content_hash=g.content_hash or None,
            )
            for g in rows
        ]

    return await sync_to_async(_list)()


@router.get("/user-persona", response=list[PersonaOutputSchema])
async def list_personas(
    request,
    random: bool = False,
    number_of_personas: int | None = Query(None, ge=1),
    geography: str | None = None,
):
    """List personas loaded via ``just load-content`` (content-repo fixtures)."""
    service = PersonaQueryService()
    personas = await sync_to_async(service.list_personas)(
        random_sample=random,
        number_of_personas=number_of_personas,
        geography=geography,
    )
    return [persona_to_schema(p) for p in personas]


@router.get("/evals", response=list[EvalListItemSchema])
async def list_evals(request: HttpRequest):
    """List published eval fixtures loaded via ``just load-content``."""

    def _list() -> list[EvalListItemSchema]:
        rows = EvalDefinition.objects.filter(status="published").order_by("slug")
        return [
            EvalListItemSchema(
                eval_id=e.content_id,
                slug=e.slug,
                name=e.name,
                description=e.description or None,
                content_hash=e.content_hash or None,
            )
            for e in rows
        ]

    return await sync_to_async(_list)()
