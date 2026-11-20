"""Tokens for tool servers: static keys, and OAuth access tokens refreshed under a row lock."""
from __future__ import annotations

import hashlib
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from careerbench_runner.core.models import ToolServerToken
from careerbench_runner.evals import tool_auth

OAUTH = {"url": "https://mcp.example.org/", "oauth": {"token_url": "https://mcp.example.org/token", "client_id": "c1", "refresh_token": "seed"}}


def token_response(access: str, refresh: str, status: int = 200) -> MagicMock:
    body = {"access_token": access, "refresh_token": refresh, "expires_in": 3600} if status == 200 else {"error": "invalid_grant", "error_description": "refresh token is not valid"}
    return MagicMock(status_code=status, headers={"content-type": "application/json"}, json=MagicMock(return_value=body))


@override_settings(JUDGE_TOOL_SERVERS={"static": {"url": "https://s/", "authorization_token": "k"}, "open": {"url": "https://o/"}, "oauthed": OAUTH})
class ToolAuthTests(TestCase):
    def test_static_and_open_servers_need_no_refresh(self) -> None:
        self.assertEqual(tool_auth.access_token("static"), "k")
        self.assertIsNone(tool_auth.access_token("open"))

    def test_the_rotated_refresh_token_is_kept_and_a_live_access_token_reused(self) -> None:
        with patch("careerbench_runner.evals.tool_auth.httpx.post", return_value=token_response("a1", "r1")) as post:
            self.assertEqual(tool_auth.access_token("oauthed"), "a1")
            self.assertEqual(tool_auth.access_token("oauthed"), "a1")
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["data"]["refresh_token"], "seed")
        row = ToolServerToken.objects.get(server="oauthed")
        self.assertEqual((row.refresh_token, row.seed_hash), ("r1", hashlib.sha256(b"seed").hexdigest()))

    def test_a_token_near_expiry_is_refreshed_with_the_latest_refresh_token(self) -> None:
        ToolServerToken.objects.create(server="oauthed", seed_hash=hashlib.sha256(b"seed").hexdigest(), refresh_token="r1",
                                       access_token="a1", expires_at=timezone.now() + timedelta(minutes=2))
        with patch("careerbench_runner.evals.tool_auth.httpx.post", return_value=token_response("a2", "r2")) as post:
            self.assertEqual(tool_auth.access_token("oauthed"), "a2")
        self.assertEqual(post.call_args.kwargs["data"]["refresh_token"], "r1")
        self.assertEqual(ToolServerToken.objects.get(server="oauthed").refresh_token, "r2")

    def test_a_newly_configured_refresh_token_replaces_the_stored_chain(self) -> None:
        ToolServerToken.objects.create(server="oauthed", seed_hash="old-seed", refresh_token="r9", access_token="a9",
                                       expires_at=timezone.now() + timedelta(hours=1))
        with patch("careerbench_runner.evals.tool_auth.httpx.post", return_value=token_response("a1", "r1")) as post:
            self.assertEqual(tool_auth.access_token("oauthed"), "a1")
        self.assertEqual(post.call_args.kwargs["data"]["refresh_token"], "seed")

    def test_a_refused_refresh_says_to_bind_a_new_token(self) -> None:
        with patch("careerbench_runner.evals.tool_auth.httpx.post", return_value=token_response("", "", status=400)):
            with self.assertRaises(tool_auth.ToolAuthError) as ctx:
                tool_auth.access_token("oauthed")
        self.assertIn("refresh token is not valid", str(ctx.exception))
