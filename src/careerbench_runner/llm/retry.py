"""Backoff helpers for persona / judge LLM provider rate limits."""
from __future__ import annotations

import logging
import math
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import SimpleNamespace

from django.conf import settings
from tenacity import wait_exponential_jitter

# Anthropic MCP connector: "mcp_servers[0] 'career_pathways': Authentication error while ..."
_MCP_SERVER_AUTH_RE = re.compile(
    r"mcp_servers\[\d+\]\s+'([^']+)':\s*Authentication error",
    re.IGNORECASE,
)
_MCP_AUTH_PHRASE = "authentication error while communicating with mcp server"


def parse_retry_after(raw: str | None) -> float | None:
    """Parse a ``Retry-After`` value in either delay-seconds or HTTP-date form.

    Returns None when absent, unparseable, negative, or non-finite so the caller
    falls back to its own exponential backoff. ``Retry-After`` delay-seconds
    cannot be negative; ``float`` also accepts ``nan`` and ``inf``.
    """
    if raw is None:
        return None
    text = raw.strip()
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
        return None
    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if retry_at is None:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


logger = logging.getLogger(__name__)


def is_rate_limit_error(exc: BaseException) -> bool:
    """True for OpenAI/Anthropic 429 / RateLimitError, a google-genai 429 (``code``), or close equivalents."""
    name = exc.__class__.__name__
    if name == "RateLimitError":
        return True
    status = getattr(exc, "status_code", None)
    if status == 429 or getattr(exc, "code", None) == 429:
        return True
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) == 429:
        return True
    return False


def _exc_status_code(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    response_status = getattr(response, "status_code", None) if response is not None else None
    return response_status if isinstance(response_status, int) else None


def is_mcp_auth_error(exc: BaseException) -> bool:
    """True when Anthropic's MCP connector could not authenticate to a tool server.

    These are configuration problems, not transients: retrying burns attempts and only
    shows up in worker logs while the eval looks stuck.
    """
    text = str(exc)
    lowered = text.lower()
    status = _exc_status_code(exc)
    if _MCP_SERVER_AUTH_RE.search(text) or _MCP_AUTH_PHRASE in lowered:
        return True
    if status in (401, 403) and "mcp" in lowered:
        return True
    return False


def mcp_auth_error_message(exc: BaseException) -> str:
    """User-facing text for an MCP connector authentication failure."""
    match = _MCP_SERVER_AUTH_RE.search(str(exc))
    name = match.group(1) if match else "unknown"
    return (
        f"Tool server {name!r} rejected authentication via Anthropic's MCP connector. "
        "Check its API key under Explorer → Settings."
    )


def _retry_after_from_exc(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    if response is None:
        return None
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    raw = None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:
        raw = None
    return parse_retry_after(raw)


def persona_backoff_seconds(attempt_number: int, exc: BaseException | None = None) -> float:
    """Seconds to sleep before the next persona LLM attempt.

    Honors provider ``Retry-After`` (capped) when present on a rate-limit error;
    otherwise exponential backoff with jitter using PERSONA_BACKOFF_* settings.
    """
    wait = wait_exponential_jitter(
        initial=settings.PERSONA_BACKOFF_INITIAL_SECONDS,
        max=settings.PERSONA_BACKOFF_MAX_SECONDS,
    )
    fallback = float(wait(SimpleNamespace(attempt_number=attempt_number)))
    if exc is None or not is_rate_limit_error(exc):
        return fallback
    suggested = _retry_after_from_exc(exc)
    if suggested is None:
        return fallback
    return min(suggested, settings.PERSONA_MAX_RETRY_AFTER_SECONDS)


def log_persona_retry(
    operation: str,
    attempt: int,
    max_attempts: int,
    delay: float,
    exc: BaseException,
) -> None:
    """Emit a consistent warning before sleeping on a persona LLM retry."""
    reason = str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__
    source = (
        "Retry-After"
        if is_rate_limit_error(exc) and _retry_after_from_exc(exc) is not None
        else "default backoff"
    )
    logger.warning(
        "Persona LLM %s retry %d/%d in %.2fs (%s): %s",
        operation,
        attempt,
        max_attempts,
        delay,
        source,
        reason,
    )
