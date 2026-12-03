"""The token to send to a tool server: a static key, or an OAuth access token kept fresh.

A server bound with ``oauth`` in ``JUDGE_TOOL_SERVERS`` issues short-lived access tokens and
a refresh token that is good for one use: the token endpoint returns a new one each time and
rejects (often revoking the whole grant over) a refresh token used twice. So the current
refresh token lives in ``core.ToolServerToken``, not the environment, and every refresh holds
that row's lock: two workers never spend the same refresh token.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import Any

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from careerbench_runner.core.errors import CareerBenchError
from careerbench_runner.core.models import ToolServerToken

logger = logging.getLogger(__name__)

# Refresh this long before the access token expires, so a long tool loop never runs on a dead token.
EXPIRY_MARGIN = timedelta(minutes=5)
TOKEN_REQUEST_TIMEOUT_S = 30.0


class ToolAuthError(CareerBenchError):
    """The server's token endpoint refused to refresh; the binding needs a new refresh token."""


def access_token(server: str) -> str | None:
    """The bearer token for ``server`` (None for an open server). May refresh, so call it from sync code."""
    binding = settings.JUDGE_TOOL_SERVERS[server]
    if "oauth" in binding:
        return oauth_access_token(server, binding["oauth"])
    return binding.get("authorization_token")


def oauth_access_token(server: str, oauth: dict[str, str]) -> str:
    seed_hash = hashlib.sha256(oauth["refresh_token"].encode()).hexdigest()
    ToolServerToken.objects.get_or_create(server=server, defaults={"seed_hash": seed_hash, "refresh_token": oauth["refresh_token"]})
    with transaction.atomic():
        row = ToolServerToken.objects.select_for_update().get(server=server)
        if row.seed_hash != seed_hash:
            # A new refresh token was configured: the stored chain belongs to the old grant.
            row.seed_hash, row.refresh_token, row.access_token, row.expires_at = seed_hash, oauth["refresh_token"], "", None
        now = timezone.now()
        if row.access_token and row.expires_at and row.expires_at - EXPIRY_MARGIN > now:
            return row.access_token
        tokens = refresh(oauth, row.refresh_token, server)
        row.access_token = tokens["access_token"]
        row.refresh_token = tokens.get("refresh_token") or row.refresh_token
        row.expires_at = now + timedelta(seconds=int(tokens.get("expires_in") or 3600))
        row.save()
        logger.info("Refreshed the access token of tool server %s", server)
        return row.access_token


def refresh(oauth: dict[str, str], refresh_token: str, server: str) -> dict[str, Any]:
    """One refresh_token grant (RFC 6749 section 6)."""
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": oauth["client_id"]}
    if oauth.get("client_secret"):
        data["client_secret"] = oauth["client_secret"]
    try:
        response = httpx.post(oauth["token_url"], data=data, timeout=TOKEN_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise ToolAuthError(f"tool server {server}: token endpoint unreachable: {exc}") from exc
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code != 200 or "access_token" not in body:
        reason = body.get("error_description") or body.get("error") or f"HTTP {response.status_code}"
        raise ToolAuthError(f"tool server {server}: refresh refused ({reason}); bind a new refresh token")
    return body
