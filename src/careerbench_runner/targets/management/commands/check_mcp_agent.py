"""Verify the Agent SDK and its bundled Claude CLI work in this image."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Check that claude-agent-sdk is importable and its bundled CLI runs (optionally one API round-trip)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--query",
            action="store_true",
            help="Also run a one-turn query against the API (costs one small call).",
        )

    def handle(self, *args, **options) -> None:
        try:
            import claude_agent_sdk
        except ImportError as exc:
            raise CommandError(f"claude-agent-sdk not installed: {exc}") from exc
        self.stdout.write(f"claude-agent-sdk {claude_agent_sdk.__version__}")

        bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
        if not bundled.is_file():
            raise CommandError(
                f"No bundled CLI at {bundled}; install Node and @anthropic-ai/claude-code instead."
            )
        proc = subprocess.run([str(bundled), "--version"], capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise CommandError(f"bundled CLI failed ({proc.returncode}): {proc.stderr.strip()}")
        self.stdout.write(f"bundled CLI ok: {proc.stdout.strip()}")

        if options["query"]:
            asyncio.run(self._roundtrip())

    async def _roundtrip(self) -> None:
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

        options = ClaudeAgentOptions(
            max_turns=1,
            tools=[],
            system_prompt="Reply with the single word: ok",
            env={"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"},
        )
        async for message in query(prompt="ping", options=options):
            if isinstance(message, ResultMessage):
                status = "error" if message.is_error else "ok"
                self.stdout.write(
                    f"api round-trip {status}: model turns={message.num_turns} "
                    f"cost=${message.total_cost_usd or 0:.4f} result={message.result!r}"
                )
