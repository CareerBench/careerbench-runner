"""API key authentication for Django Ninja."""
from __future__ import annotations

from typing import Any

from asgiref.sync import sync_to_async
from django.http import HttpRequest
from ninja.errors import HttpError
from ninja.security import APIKeyHeader
from rest_framework_api_key.models import APIKey

from careerbench_runner.core.models import ReadOnlyAPIKey

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class APIKeyAuth(APIKeyHeader):
    """
    Validates ``Authorization: Api-Key <key>`` against rest_framework_api_key records.

    Returns the key instance on success, None otherwise. A ``ReadOnlyAPIKey``
    on a write method is a 403, not a 401: the key is valid but not allowed.
    """

    param_name = "Authorization"

    def _extract_key(self, header_value: str | None) -> str | None:
        if not header_value:
            return None
        parts = header_value.split(" ", 1)
        if len(parts) != 2 or parts[0] != "Api-Key":
            return None
        return parts[1].strip()

    async def authenticate(self, request: HttpRequest, key: str | None) -> Any | None:
        api_key = self._extract_key(key)
        if not api_key:
            return None
        for model in (APIKey, ReadOnlyAPIKey):
            try:
                instance = await sync_to_async(model.objects.get_from_key)(api_key)
            except (model.DoesNotExist, ValueError):
                continue
            if not instance.is_valid:
                return None
            if model is ReadOnlyAPIKey and request.method not in READ_METHODS:
                raise HttpError(403, "Read-only API key")
            return instance
        return None
