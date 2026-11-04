"""Persona business logic."""
from __future__ import annotations

from careerbench_runner.content.models import ContentStatus, Persona
from careerbench_runner.content.schemas import PersonaOutputSchema


class PersonaQueryService:
    """List and filter personas."""

    def list_personas(
        self,
        random_sample: bool = False,
        number_of_personas: int | None = None,
        geography: str | None = None,
    ) -> list[Persona]:
        qs = Persona.objects.filter(status=ContentStatus.PUBLISHED)
        if geography:
            qs = qs.filter_geography(geography)
        if random_sample:
            count = number_of_personas or 10
            return list(qs.random_subset(count))
        if number_of_personas:
            return list(qs[:number_of_personas])
        return list(qs)


def persona_to_schema(persona: Persona) -> PersonaOutputSchema:
    return PersonaOutputSchema(
        persona_uuid=persona.uuid,
        user_persona=persona.user_persona,
        geography=persona.geography or None,
        slug=persona.slug or None,
        content_id=persona.content_id,
    )
