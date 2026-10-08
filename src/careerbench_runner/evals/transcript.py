"""Build judge transcripts from stored chat messages."""
from __future__ import annotations

from careerbench_runner.jobs.models import Transcript


def format_transcript(transcript: Transcript) -> str:
    """Render chat messages into the {{transcript}} string for eval prompts."""
    messages = list(
        transcript.messages.filter(is_error=False).order_by("sequence_number")
    )
    lines: list[str] = [
        "## Conversation for evaluation\n\n",
        "**Scoring scope:** Judge only messages labeled **Advisor** below. "
        "Messages labeled **Learner (context only)** show what the learner said; "
        "use them for context, but apply criteria to the advisor's replies.\n\n",
        "## Transcript\n\n",
    ]
    for msg in messages:
        text = (msg.text_content or "").strip()
        if not text:
            continue
        if msg.type == "learner":
            lines.append(f"**Learner (context only):** {text}\n\n")
        elif msg.type == "advisor":
            lines.append(f"**Advisor:** {text}\n\n")
    return "".join(lines).rstrip()


def inject_transcript(prompt: str, transcript: str) -> str:
    """Replace {{transcript}} or append transcript if placeholder missing."""
    if "{{transcript}}" in prompt:
        return prompt.replace("{{transcript}}", transcript)
    return f"{prompt.rstrip()}\n\n{transcript}"
