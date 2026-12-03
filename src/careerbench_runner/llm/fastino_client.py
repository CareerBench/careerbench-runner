"""Fastino's decision models (System One API): typed questions over a state, typed answers.

One request carries a ``state`` (text or JSON) and ``questions`` keyed by id, each with a
``type`` (``noul``: yes/no, ``choice``: one of ``criteria``, ``score``: one of the levels in
``criteria``) and ``instructions``. Every answer comes back with a ``confidence``; choice and
score answers also with ``probabilities``. There is no text output and no tool use.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, ClassVar

import httpx
from django.conf import settings

from careerbench_runner.llm.decision_base import BaseDecisionClient, DecisionModelError

logger = logging.getLogger(__name__)

ENDPOINT = "/v1/systemone"
MAX_ATTEMPTS = 3
RETRY_STATUSES = {429, 500, 502, 503, 504}


class FastinoClient(BaseDecisionClient):
    provider: ClassVar[str] = "fastino"

    @classmethod
    def configuration_problem(cls) -> str | None:
        return None if settings.FASTINO_API_KEY else "FASTINO_API_KEY is not set"

    def __init__(self, api_key: str | None = None, base_url: str | None = None, timeout: float | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.api_key = api_key if api_key is not None else settings.FASTINO_API_KEY
        if not self.api_key:
            raise DecisionModelError("FASTINO_API_KEY is not set")
        self._client = httpx.AsyncClient(
            base_url=(base_url or settings.FASTINO_BASE_URL).rstrip("/"),
            timeout=timeout or settings.DECISION_TIMEOUT_S,
            headers={"Authorization": f"Bearer {self.api_key}"},
            transport=transport,
        )

    async def ask(self, model: str, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """POST the questions; returns the response body ({model, answers, usage}). Retries 429 and 5xx."""
        payload = {"model": model, "state": state, "questions": questions}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = await self._client.post(ENDPOINT, json=payload)
            except httpx.HTTPError as exc:
                if attempt == MAX_ATTEMPTS:
                    raise DecisionModelError(f"request failed: {exc}") from exc
                await asyncio.sleep(2 ** attempt)
                continue
            if response.status_code == 200:
                return response.json()
            if response.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                logger.warning("decision model %s returned %s; retrying", model, response.status_code)
                await asyncio.sleep(2 ** attempt)
                continue
            raise DecisionModelError(error_message(response), response.status_code)
        raise AssertionError("unreachable")

    async def decide(self, model: str, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        body = await self.ask(model, state, questions)
        answers = {qid: normalize_answer(answer) for qid, answer in (body.get("answers") or {}).items()}
        return {"answers": answers, "usage": {"input_tokens": int((body.get("usage") or {}).get("input_tokens") or 0)}}

    async def aclose(self) -> None:
        await self._client.aclose()


def error_message(response: httpx.Response) -> str:
    try:
        error = response.json().get("error") or {}
        return f"{response.status_code} {error.get('type', '')}: {error.get('message', response.text)}".strip()
    except ValueError:
        return f"{response.status_code}: {response.text[:300]}"


def normalize_answer(answer: dict[str, Any]) -> dict[str, Any]:
    """One answer as ``{type, value, confidence, probabilities}``: the chosen key, the level, or True/False."""
    kind = answer.get("type")
    if kind == "noul":
        p = float(answer["noul"])
        return {"type": kind, "value": p >= 0.5, "confidence": answer["confidence"], "probabilities": {"true": p, "false": 1 - p}}
    if kind == "choice":
        return {"type": kind, "value": answer["choice"], "confidence": answer["confidence"], "probabilities": answer.get("probabilities") or {}}
    if kind == "score":
        return {"type": kind, "value": answer["score"], "confidence": answer["confidence"],
                "probabilities": answer.get("probabilities") or {}, "expected_level": answer.get("expected_level")}
    raise DecisionModelError(f"unknown answer type {kind!r}")
