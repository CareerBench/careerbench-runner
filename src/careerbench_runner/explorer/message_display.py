"""Parse advisor message text into display segments for the explorer UI.

Advisor text is stored as the user saw it (each target session strips its own
protocol markers). This module turns UI directive fences (``chiplist`` /
``buttonlist`` / ``joblist``, blocks an advisor's UI may render as chips, buttons
and job cards) into structured widgets and leaves the rest as text.
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any

from django.utils.safestring import SafeString, mark_safe

_FENCE_RE = re.compile(
    r"```(chiplist|buttonlist|joblist)\r?\n(.*?)\r?\n```",
    re.DOTALL,
)
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")


@dataclass
class TurnSegment:
    """One renderable chunk of a conversation turn."""

    kind: str  # text | chiplist | buttonlist | joblist
    text: str = ""
    items: list[Any] = field(default_factory=list)

    @property
    def html(self) -> SafeString:
        """Escaped text with light ``**bold**`` / ``*italic*`` markdown."""
        return render_inline_markdown(self.text)


def render_inline_markdown(text: str | None) -> SafeString:
    """Escape HTML, then apply a tiny safe markdown subset."""
    escaped = html.escape(text or "")
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_RE.sub(r"<em>\1</em>", escaped)
    return mark_safe(escaped)


def display_text(raw: str | None) -> str:
    """The message body to show; stored text is already clean."""
    return (raw or "").strip()


def parse_turn_segments(raw: str | None) -> list[TurnSegment]:
    """Split a turn's text into text + directive segments."""
    text = display_text(raw)
    if not text:
        return []

    segments: list[TurnSegment] = []
    pos = 0
    for match in _FENCE_RE.finditer(text):
        if match.start() > pos:
            pre = text[pos : match.start()].strip()
            if pre:
                segments.append(TurnSegment(kind="text", text=pre))
        directive = match.group(1)
        payload = match.group(2).strip()
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            segments.append(TurnSegment(kind="text", text=match.group(0).strip()))
            pos = match.end()
            continue

        segment = _directive_segment(directive, data, fallback=match.group(0).strip())
        segments.append(segment)
        pos = match.end()

    if pos < len(text):
        rest = text[pos:].strip()
        if rest:
            segments.append(TurnSegment(kind="text", text=rest))

    if not segments:
        segments.append(TurnSegment(kind="text", text=text))
    return segments


def _directive_segment(
    directive: str, data: Any, *, fallback: str
) -> TurnSegment:
    if directive == "chiplist" and isinstance(data, list):
        return TurnSegment(
            kind="chiplist",
            items=[str(item) for item in data],
        )
    if directive == "buttonlist" and isinstance(data, list):
        items: list[dict[str, str]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            items.append(
                {
                    "name": str(item.get("Name") or item.get("name") or "Activity"),
                    "description": str(
                        item.get("Description") or item.get("description") or ""
                    ),
                }
            )
        if items:
            return TurnSegment(kind="buttonlist", items=items)
    if directive == "joblist" and isinstance(data, list):
        items = []
        for item in data:
            if not isinstance(item, dict):
                continue
            items.append(
                {
                    "title": str(item.get("title") or item.get("Name") or "Job"),
                    "description": str(
                        item.get("truncated_description")
                        or item.get("Description")
                        or item.get("description")
                        or ""
                    ),
                }
            )
        if items:
            return TurnSegment(kind="joblist", items=items)
    return TurnSegment(kind="text", text=fallback)
