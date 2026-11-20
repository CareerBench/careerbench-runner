"""Runs a single synthetic transcript from start to completion."""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from django.utils import timezone

from careerbench_runner.llm.cost import CostCalculator
from careerbench_runner.jobs.enums import JobStatus, MessageRole, TranscriptStatus
from careerbench_runner.llm.errors import AnthropicError, OpenAIError
from careerbench_runner.conversation.errors import OrchestrationError
from careerbench_runner.conversation.persona import PersonaAgent
from careerbench_runner.conversation.prompts import PersonaPromptBuilder
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript, TranscriptEvent, TranscriptMetadata
from careerbench_runner.llm.base import BaseLLMClient
from careerbench_runner.llm.usage import LLMUsage, add_cache_write_counts
from careerbench_runner.targets.protocol import TargetSession, AdvisorError, AdvisorSoftError, AdvisorEvent, AdvisorTurn
from careerbench_runner.targets.registry import registry

logger = logging.getLogger(__name__)


class ConversationRunner:
    """Drives one Transcript from PENDING to COMPLETED or FAILED.

    The loop and persistence live here. The learner is a :class:`PersonaAgent`;
    the advisor is the :class:`TargetSession` the job's target interface provides.
    All database access uses Django's async ORM (this runs inside ``asyncio.run``).
    """

    def __init__(
        self,
        transcript: Transcript,
        *,
        session: TargetSession | None = None,
        session_kwargs: dict[str, Any] | None = None,
        llm_client: BaseLLMClient | None = None,
        prompt_builder: PersonaPromptBuilder | None = None,
        cost_calculator: CostCalculator | None = None,
    ) -> None:
        self.transcript = transcript
        self.interface = registry.get(transcript.parent_job.target.interface)
        self.session = session or self.interface.create_session(transcript, **(session_kwargs or {}))
        self.persona = PersonaAgent(
            script=transcript.persona.user_persona,
            goal_body=self._goal_body(),
            persona_llm=transcript.parent_job.persona_llm,
            llm_client=llm_client,
            prompt_builder=prompt_builder
            or PersonaPromptBuilder(addendum=self.interface.persona_prompt_addendum()),
        )
        self.cost_calculator = cost_calculator or CostCalculator()
        # Set when the session reports its own cost; else the advisor's cost is unknown.
        self._backend_cost_usd: float | None = None

    @property
    def llm_client(self) -> BaseLLMClient:
        return self.persona.llm_client

    def _goal_body(self) -> str:
        goal = getattr(self.transcript, "goal", None)
        if goal is not None and getattr(goal, "body", None):
            return goal.body
        return ""

    async def run(self) -> None:
        """Execute the full conversation loop."""
        await self._mark_in_progress()
        try:
            await self.session.open()
            while True:
                if await self._should_stop_max_messages():
                    self.transcript.completion_reason = "max_messages"
                    break
                persona_text, satisfied, persona_usage = await self.persona.next_message(
                    await self._load_history()
                )
                self._record_persona_usage(persona_usage)
                if not persona_text and not satisfied:
                    self.transcript.completion_reason = "empty_response"
                    break
                if satisfied and not persona_text:
                    self.transcript.completion_reason = "persona_satisfied"
                    break
                result = await self._send_to_advisor(persona_text)
                await self._persist_turn(result, persona_text, is_error=False)
                if satisfied:
                    self.transcript.completion_reason = "persona_satisfied"
                    break
                await asyncio.sleep(1.0)
            await self._finalize()
        except AdvisorError as e:
            logger.error("Transcript %s advisor error (%s): %s", self.transcript.uuid, e.reason, e)
            await self._mark_failed(e.reason)
            raise OrchestrationError(str(e)) from e
        except (AnthropicError, OpenAIError) as e:
            logger.error("Transcript %s persona LLM error: %s", self.transcript.uuid, e)
            await self._mark_failed("api_error")
            raise OrchestrationError(str(e)) from e
        except Exception as e:
            logger.error("Transcript %s error: %s", self.transcript.uuid, e)
            await self._mark_failed("error")
            raise OrchestrationError(str(e)) from e
        finally:
            await self.session.close()
            await self.llm_client.aclose()

    async def _mark_in_progress(self) -> None:
        self.transcript.status = TranscriptStatus.IN_PROGRESS
        await self._save_transcript(update_fields=["status", "updated_at"])
        await SyntheticJob.objects.filter(
            pk=self.transcript.parent_job_id,
            status=JobStatus.PENDING,
        ).aupdate(status=JobStatus.IN_PROGRESS, updated_at=timezone.now())

    async def _mark_failed(self, reason: str) -> None:
        self.transcript.status = TranscriptStatus.FAILED
        self.transcript.completion_reason = reason
        self.transcript.completed_at = timezone.now()
        # The turns before the failure were paid for; keep their usage on the row.
        await self._save_transcript(
            update_fields=[
                "status",
                "completion_reason",
                "completed_at",
                "updated_at",
                "prompt_tokens",
                "completion_tokens",
                "cached_tokens",
                "persona_prompt_tokens",
                "persona_completion_tokens",
                "persona_cached_tokens",
                "persona_reasoning_tokens",
                "persona_total_cost",
                "cache_write_tokens",
            ]
        )

    async def _load_history(self) -> list[dict[str, Any]]:
        history: list[dict[str, Any]] = []
        queryset = Message.objects.filter(transcript=self.transcript, is_error=False).order_by(
            "sequence_number"
        )
        async for message in queryset:
            history.append({"type": message.type, "text_content": message.text_content})
        return history

    async def _should_stop_max_messages(self) -> bool:
        # Error/retry duplicates do not consume the conversation budget.
        count = await Message.objects.filter(transcript=self.transcript, is_error=False).acount()
        return count >= self.transcript.parent_job.max_messages

    def _record_persona_usage(self, usage: LLMUsage) -> None:
        """Add one learner-turn's tokens and priced cost onto the transcript."""
        # Cache writes count in prompt tokens (they were not read from a cache); the JSON
        # column records how many carry the write premium so dollars can be re-derived.
        self.transcript.persona_prompt_tokens += usage.input_tokens + usage.cache_write_tokens
        self.transcript.persona_completion_tokens += usage.output_tokens
        self.transcript.persona_cached_tokens += usage.cache_read_input_tokens
        self.transcript.persona_reasoning_tokens += usage.reasoning_tokens
        self.transcript.cache_write_tokens = add_cache_write_counts(
            self.transcript.cache_write_tokens or {},
            "persona",
            usage.cache_write_5m_tokens,
            usage.cache_write_1h_tokens,
        )
        turn_cost = self.cost_calculator.cost_for(
            prompt_tokens=usage.input_tokens,
            completion_tokens=usage.output_tokens,
            cached_tokens=usage.cache_read_input_tokens,
            model_identifier=self.persona.persona_llm["model_identifier"],
            cache_write_5m_tokens=usage.cache_write_5m_tokens,
            cache_write_1h_tokens=usage.cache_write_1h_tokens,
        )
        earlier_cost = self.transcript.persona_total_cost or 0.0
        self.transcript.persona_total_cost = earlier_cost + turn_cost

    async def _send_to_advisor(self, learner_message: str) -> AdvisorTurn:
        """Deliver the learner's message; store and re-send on soft errors the session flags as retriable."""
        attempt = 0
        while True:
            attempt += 1
            try:
                return await self.session.send_learner_message(learner_message)
            except AdvisorSoftError as exc:
                await self._persist_turn(exc.turn, learner_message, is_error=True)
                if attempt >= exc.max_attempts:
                    raise
                delay = exc.backoff(attempt)
                logger.warning(
                    "Transcript %s advisor soft error; retry %d/%d in %.2fs",
                    self.transcript.uuid,
                    attempt,
                    exc.max_attempts,
                    delay,
                )
                await asyncio.sleep(delay)

    async def _persist_turn(
        self,
        result: AdvisorTurn,
        persona_text: str,
        *,
        is_error: bool = False,
    ) -> None:
        usage = result.usage_data or {}
        if not is_error:
            self.transcript.prompt_tokens += usage.get("prompt_tokens", 0)
            self.transcript.completion_tokens += usage.get("response_tokens", 0) or usage.get(
                "completion_tokens", 0
            )
            self.transcript.cached_tokens += usage.get("cached_tokens", 0)
            self.transcript.cache_write_tokens = add_cache_write_counts(
                self.transcript.cache_write_tokens or {},
                "advisor",
                int(usage.get("cache_write_5m_tokens") or 0),
                int(usage.get("cache_write_1h_tokens") or 0),
            )
            if result.cost_usd is not None:
                self._backend_cost_usd = (self._backend_cost_usd or 0.0) + result.cost_usd

        seq = await Message.objects.filter(transcript=self.transcript).acount()
        user_uuid = result.learner_message_uuid
        # Soft-error turns are stored for the Explorer and eval filtering even when
        # the advisor omitted message ids; synthesize ids in that case only.
        if user_uuid or (is_error and persona_text):
            await Message.objects.acreate(
                transcript=self.transcript,
                uuid=uuid.UUID(user_uuid) if user_uuid else uuid.uuid4(),
                type=MessageRole.LEARNER,
                text_content=persona_text,
                sequence_number=seq,
                is_error=is_error,
                created_at=timezone.now(),
            )
            seq += 1

        sys_uuid = result.advisor_message_uuid
        sys_text = result.advisor_text or ""
        if sys_uuid or (is_error and sys_text):
            message_uuid = uuid.UUID(sys_uuid) if sys_uuid else uuid.uuid4()
            await Message.objects.acreate(
                transcript=self.transcript,
                uuid=message_uuid,
                type=MessageRole.ADVISOR,
                text_content=sys_text,
                sequence_number=seq,
                is_error=is_error,
                created_at=timezone.now(),
            )
            latency = result.latency_data or {}
            token_stats = latency.get("token_stats") or {}
            if usage:
                token_stats = {**token_stats, "usage_data": usage}
            await TranscriptMetadata.objects.acreate(
                transcript=self.transcript,
                message_uuid=message_uuid,
                ttft_ms=latency.get("ttft_ms"),
                total_duration_ms=latency.get("total_duration_ms", 0),
                content_chunks=token_stats.get("content_chunks", 0),
                tokens_detail=token_stats,
            )
            if result.events:
                await self._persist_events(result.events, message_uuid)

    async def _persist_events(self, events: list[AdvisorEvent], message_uuid: uuid.UUID) -> None:
        base = await TranscriptEvent.objects.filter(transcript=self.transcript).acount()
        rows = [
            TranscriptEvent(
                transcript=self.transcript,
                message_uuid=message_uuid,
                sequence_number=base + index,
                kind=event.kind,
                name=(event.name or "")[:255],
                payload=event.payload,
                is_error=event.is_error,
            )
            for index, event in enumerate(events)
        ]
        await TranscriptEvent.objects.abulk_create(rows)

    async def _finalize(self) -> None:
        if not self.transcript.completion_reason:
            self.transcript.completion_reason = "max_messages"
        self.transcript.message_count = await Message.objects.filter(transcript=self.transcript).acount()

        ttft_values: list[float] = []
        async for row in TranscriptMetadata.objects.filter(transcript=self.transcript):
            if row.ttft_ms is not None:
                ttft_values.append(row.ttft_ms)
        if ttft_values:
            self.transcript.avg_ttft_ms = sum(ttft_values) / len(ttft_values)

        # Accumulate: a transcript re-dispatched to continue an existing
        # conversation keeps the cost of the turns already on the row.
        earlier_cost = self.transcript.total_cost or 0.0
        reported_cost = self._backend_cost_usd or 0.0
        total_cost = earlier_cost + reported_cost
        if total_cost <= 0 and self.interface.key != "echo":
            # Only the echo advisor calls no model. Any real advisor costs something,
            # so $0 means the target never told us, and showing it would read as free.
            total_cost = None
        self.transcript.total_cost = total_cost
        self.transcript.status = TranscriptStatus.COMPLETED
        self.transcript.completed_at = timezone.now()
        await self._save_transcript()
        logger.info(
            "Transcript %s completed: %s messages", self.transcript.uuid, self.transcript.message_count
        )

    async def _save_transcript(self, update_fields: list[str] | None = None) -> None:
        if update_fields is not None:
            await self.transcript.asave(update_fields=update_fields)
        else:
            await self.transcript.asave()
