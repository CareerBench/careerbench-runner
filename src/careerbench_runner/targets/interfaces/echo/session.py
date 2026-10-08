"""The echo session: no network, one deterministic reply per learner message."""
from __future__ import annotations

import uuid

from careerbench_runner.targets.protocol import AdvisorTurn, TargetSession


class EchoSession(TargetSession):
    async def open(self) -> None:
        self.transcript.session_ref = {**(self.transcript.session_ref or {}), "echo_session": str(uuid.uuid4())}
        await self.transcript.asave(update_fields=["session_ref", "updated_at"])

    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        prefix = (self.transcript.parent_job.target_options or {}).get("prefix", "")
        return AdvisorTurn(
            advisor_text=f"{prefix}You said: {learner_message}",
            learner_message_uuid=str(uuid.uuid4()),
            advisor_message_uuid=str(uuid.uuid4()),
            usage_data={"prompt_tokens": len(learner_message.split()), "completion_tokens": len(learner_message.split()) + 2},
        )

    async def close(self) -> None:
        return None
