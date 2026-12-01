"""The synthetic learner."""
from __future__ import annotations

from typing import Any

from django.conf import settings

from careerbench_runner.llm.config import persona_llm_or_default
from careerbench_runner.conversation.prompts import PersonaPromptBuilder
from careerbench_runner.llm.base import BaseLLMClient
from careerbench_runner.llm.factory import create_llm_client
from careerbench_runner.llm.usage import LLMUsage


def cache_block_ends(blocks: list[str]) -> list[int]:
    """Cumulative character offsets of every block except the trailing instructions.

    The last offset is the cache breakpoint (end of the base on the first turn, or
    end of the last history message on later turns). Instructions stay after it.
    """
    if len(blocks) < 2:
        return []
    ends: list[int] = []
    offset = 0
    for block in blocks[:-1]:
        offset += len(block)
        ends.append(offset)
    return ends


class PersonaAgent:
    """Plays a persona script towards a goal, one message at a time.

    Each call to :meth:`next_message` renders the persona prompt (script, goal
    completion criteria, conversation so far) and asks the persona LLM for the
    learner's next line. The LLM signals that the learner is satisfied with the
    prompt's end token, which is stripped from the returned text.
    """

    def __init__(
        self,
        *,
        script: str,
        goal_body: str = "",
        persona_llm: dict[str, Any] | None = None,
        llm_client: BaseLLMClient | None = None,
        prompt_builder: PersonaPromptBuilder | None = None,
    ) -> None:
        self.script = script
        self.goal_body = goal_body
        # Persona LLM snapshot captured on the job at creation time; settings
        # for jobs created before the snapshot existed.
        self.persona_llm = persona_llm_or_default(persona_llm)
        # A snapshot from before ``effort`` existed has none: the client follows the settings.
        self.llm_client = llm_client or create_llm_client(
            provider=self.persona_llm["provider"], thinking_effort=self.persona_llm.get("effort")
        )
        self.prompt_builder = prompt_builder or PersonaPromptBuilder()

    @property
    def end_token(self) -> str:
        return self.prompt_builder.cfg.chat_end_token

    async def next_message(self, history: list[dict[str, Any]]) -> tuple[str, bool, LLMUsage]:
        """Return ``(text, satisfied, usage)``; ``text`` may be empty when the learner is done."""
        if history:
            blocks = self.prompt_builder.build_continuation_blocks(self.script, history, self.goal_body)
        else:
            blocks = self.prompt_builder.build_initial_blocks(self.script, self.goal_body)
        prompt = "".join(blocks)
        ends = cache_block_ends(blocks) if settings.GENERATION_PROMPT_CACHE else None
        response, usage = await self.llm_client.generate_completion(
            prompt=prompt,
            model=self.persona_llm["model_identifier"],
            temperature=self.persona_llm["temperature"],
            cache_block_ends=ends,
        )
        satisfied = self.end_token in response
        return response.replace(self.end_token, "").strip(), satisfied, usage
