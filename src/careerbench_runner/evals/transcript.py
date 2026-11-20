"""Build judge transcripts from stored chat messages."""
from __future__ import annotations

from django.conf import settings

from careerbench_runner.jobs.models import Transcript

# The cost estimate counts these too (explorer.cost_estimate.measure_transcript_tokens).
TRANSCRIPT_HEADER = (
    "## Conversation for evaluation\n\n"
    "**Scoring scope:** Judge only messages labeled **Advisor** below. "
    "Messages labeled **Learner (context only)** show what the learner said; "
    "use them for context, but apply criteria to the advisor's replies.\n\n"
    "## Transcript\n\n"
)
LEARNER_LABEL = "**Learner (context only):** "
ADVISOR_LABEL = "**Advisor:** "
MESSAGE_SEPARATOR = "\n\n"


def format_transcript(transcript: Transcript) -> str:
    """Render chat messages into the {{transcript}} string for eval prompts."""
    messages = list(
        transcript.messages.filter(is_error=False).order_by("sequence_number")
    )
    lines: list[str] = [TRANSCRIPT_HEADER]
    for msg in messages:
        text = (msg.text_content or "").strip()
        if not text:
            continue
        if msg.type == "learner":
            lines.append(f"{LEARNER_LABEL}{text}{MESSAGE_SEPARATOR}")
        elif msg.type == "advisor":
            lines.append(f"{ADVISOR_LABEL}{text}{MESSAGE_SEPARATOR}")
    return "".join(lines).rstrip()


TRANSCRIPT_PLACEHOLDER = "{{transcript}}"


def split_transcript_prompt(prompt: str, transcript: str) -> tuple[str, str]:
    """Split the filled prompt into the rubric prefix and the transcript suffix.

    ``prefix + suffix`` is exactly ``inject_transcript(prompt, transcript)``. The
    prefix is everything before the first placeholder, so it is the same for every
    transcript of an eval and can be cached by the provider.
    """
    if TRANSCRIPT_PLACEHOLDER not in prompt:
        return f"{prompt.rstrip()}\n\n", transcript
    head, tail = prompt.split(TRANSCRIPT_PLACEHOLDER, 1)
    rest = tail.replace(TRANSCRIPT_PLACEHOLDER, transcript)
    return head, transcript + rest


def cache_prefix_chars(prefix: str) -> int:
    """How many leading prompt characters to mark cacheable (0 when JUDGE_PROMPT_CACHE is off)."""
    if not settings.JUDGE_PROMPT_CACHE:
        return 0
    return len(prefix)


def inject_transcript(prompt: str, transcript: str) -> str:
    """Replace {{transcript}} or append transcript if placeholder missing."""
    prefix, suffix = split_transcript_prompt(prompt, transcript)
    return prefix + suffix
