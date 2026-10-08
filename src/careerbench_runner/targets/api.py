"""Ninja API routes for advisor targets."""
from __future__ import annotations

import uuid

from asgiref.sync import sync_to_async
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry
from careerbench_runner.targets.schemas import TargetCreateSchema, TargetInterfaceSchema, TargetOutputSchema, TargetTeardownSchema
from careerbench_runner.targets.services import (
    NoDefaultTarget,
    TargetBusy,
    TargetCapReached,
    TargetNotFound,
    TargetService,
    target_to_schema,
)

router = Router(tags=["Targets"])


@router.get("/targets", response=list[TargetOutputSchema])
async def list_targets(
    request: HttpRequest,
    interface: str | None = None,
    status: str | None = None,
):
    """List advisor targets. The default target, if this deployment has one, is created on first use."""

    def _list() -> list[TargetOutputSchema]:
        try:
            TargetService().default()
        except NoDefaultTarget:
            pass
        qs = Target.objects.all()
        if interface:
            qs = qs.filter(interface=interface)
        if status:
            qs = qs.filter(status=status)
        return [target_to_schema(t) for t in qs]

    return await sync_to_async(_list)()


@router.get("/targets/interfaces", response=list[TargetInterfaceSchema])
def list_target_interfaces(request: HttpRequest):
    """Target interfaces this deployment can run, each with a description of what it accepts."""
    return [
        TargetInterfaceSchema(
            key=interface.key,
            label=interface.display_name,
            description=interface.description,
            queue=interface.queue,
            is_default=interface.is_default,
        )
        for interface in registry.all()
    ]


@router.get("/targets/{target_id}", response=TargetOutputSchema)
async def get_target(request: HttpRequest, target_id: uuid.UUID):
    """Poll a target; provisioned ones move provisioning -> ready | failed."""
    # Serialised inside the sync call: describe() may follow relations.
    try:
        return await sync_to_async(lambda: target_to_schema(TargetService().resolve(target_id)))()
    except TargetNotFound as e:
        raise HttpError(404, str(e)) from e


@router.post("/targets", response={201: TargetOutputSchema, 202: TargetOutputSchema})
async def create_target(request: HttpRequest, payload: TargetCreateSchema):
    """Register a static target (201, ready) or have the interface start one (202, provisioning).

    The interface owns ``options`` (``GET /api/targets/interfaces`` describes each);
    one that provisions answers 202: poll ``GET /api/targets/{id}`` until ``ready``.
    """
    def _create() -> tuple[int, TargetOutputSchema]:
        target = TargetService().create(payload)
        code = 202 if target.status == TargetStatus.PROVISIONING else 201
        return code, target_to_schema(target)

    try:
        return await sync_to_async(_create)()
    except TargetCapReached as e:
        raise HttpError(429, str(e)) from e
    except ValueError as e:
        raise HttpError(400, str(e)) from e


@router.delete("/targets/{target_id}", response={202: TargetTeardownSchema})
async def delete_target(request: HttpRequest, target_id: uuid.UUID, force: bool = False):
    """Tear a target down. 409 while it still has pending or running transcripts unless ``force``.

    The target becomes ``torn_down`` immediately (no new jobs); an interface
    that started a runtime removes it in the background.
    """

    def _teardown() -> Target:
        service = TargetService()
        target = service.resolve(target_id)
        return service.request_teardown(target, force=force)

    try:
        target = await sync_to_async(_teardown)()
    except TargetNotFound as e:
        raise HttpError(404, str(e)) from e
    except TargetBusy as e:
        raise HttpError(409, str(e)) from e
    except ValueError as e:
        raise HttpError(400, str(e)) from e
    return 202, TargetTeardownSchema(target_id=target.uuid, status=target.status)
