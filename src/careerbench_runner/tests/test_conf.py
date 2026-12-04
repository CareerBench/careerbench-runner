"""Typed configuration: parsing, defaults, aliases and the generated reference."""
from __future__ import annotations

from django.test import SimpleTestCase

from careerbench_runner.conf import Config, ConfigError
from careerbench_runner.core.management.commands.config_reference import render


class ConfigTests(SimpleTestCase):
    def test_defaults_when_the_environment_is_empty(self) -> None:
        cfg = Config.from_env({})
        self.assertTrue(cfg.django.debug)
        self.assertEqual(cfg.django.allowed_hosts, ["localhost", "127.0.0.1", "api"])
        self.assertEqual(cfg.database.name, "careerbench")
        self.assertEqual(cfg.persona.max_messages_per_transcript, 40)
        self.assertEqual(cfg.admission.cap(cfg.admission.gen), 20)
        self.assertEqual(cfg.judge.panel[0]["provider"], "anthropic")

    def test_values_are_parsed_by_type(self) -> None:
        cfg = Config.from_env(
            {
                "DJANGO_DEBUG": "0",
                "DJANGO_ALLOWED_HOSTS": " a.test, b.test ,",
                "CELERY_WORKER_CONCURRENCY": "8",
                "POSTGRES_VIA_PROXY": "1",
                "MAX_CONCURRENT_GEN": "3",
                "JUDGE_PANEL": (
                    '[{"provider":"anthropic","model_identifier":"claude-opus-4-6"},'
                    '{"provider":"openai","model_identifier":"gpt-4.1"}]'
                ),
            }
        )
        self.assertFalse(cfg.django.debug)
        self.assertEqual(cfg.django.allowed_hosts, ["a.test", "b.test"])
        self.assertEqual(cfg.celery.worker_concurrency, 8)
        self.assertTrue(cfg.database.via_proxy)
        self.assertEqual(cfg.admission.cap(cfg.admission.gen), 3)
        self.assertEqual(
            [j["provider"] for j in cfg.judge.panel], ["anthropic", "openai"]
        )

    def test_openai_is_only_an_additional_judge(self) -> None:
        for env in (
            {"JUDGE_PANEL": '[{"provider":"openai","model_identifier":"gpt-4.1"}]'},
            {"PERSONA_LLM_PROVIDER": "openai"},
            {"APPLICABILITY_LLM_PROVIDER": "openai"},
        ):
            with self.subTest(env=env), self.assertRaises(ConfigError) as ctx:
                Config.from_env(env)
            self.assertIn(next(iter(env)), str(ctx.exception))

    def test_legacy_aliases_and_bad_json_fall_back(self) -> None:
        cfg = Config.from_env({"AWS_REGION": "eu-west-1", "JUDGE_PANEL": "{not json"})
        self.assertEqual(cfg.metrics.region, "eu-west-1")
        self.assertEqual(Config.from_env({"AWS_REGION": "eu-west-1", "METRICS_AWS_REGION": "us-east-1"}).metrics.region, "us-east-1")
        # Falls back to the default panel: a single Anthropic judge.
        self.assertEqual(len(cfg.judge.panel), 1)
        self.assertEqual(cfg.judge.panel[0]["provider"], "anthropic")

    def test_unparseable_values_name_the_variable(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"CELERY_TASK_TIME_LIMIT": "soon"})
        self.assertIn("CELERY_TASK_TIME_LIMIT", str(ctx.exception))

    def test_judge_tool_servers_bind_a_name_to_an_endpoint(self) -> None:
        self.assertEqual(Config.from_env({}).judge.tool_servers, {})
        cfg = Config.from_env(
            {"JUDGE_TOOL_SERVERS": '{"occupation_reference": {"url": "https://mcp.example.org/", "authorization_token": "t0k"}}'}
        )
        self.assertEqual(
            cfg.judge.tool_servers,
            {"occupation_reference": {"url": "https://mcp.example.org/", "authorization_token": "t0k"}},
        )
        # URL-only still parses; admission treats it as missing an API key unless auth is "none".
        cfg = Config.from_env({"JUDGE_TOOL_SERVERS": '{"open": {"url": "https://open.example.org/"}}'})
        self.assertEqual(cfg.judge.tool_servers, {"open": {"url": "https://open.example.org/"}})
        cfg = Config.from_env({"JUDGE_TOOL_SERVERS": '{"open": {"url": "https://open.example.org/", "auth": "none"}}'})
        self.assertEqual(cfg.judge.tool_servers, {"open": {"url": "https://open.example.org/", "auth": "none"}})

    def test_judge_tool_servers_take_an_oauth_refresh_binding(self) -> None:
        raw = '{"p": {"url": "https://a/", "oauth": {"token_url": "https://a/token", "client_id": "c", "refresh_token": "r"}}}'
        self.assertEqual(
            Config.from_env({"JUDGE_TOOL_SERVERS": raw}).judge.tool_servers,
            {"p": {"url": "https://a/", "oauth": {"token_url": "https://a/token", "client_id": "c", "refresh_token": "r"}}},
        )

    def test_judge_tool_servers_take_cache_tools(self) -> None:
        raw = '{"p": {"url": "https://a/", "cache_tools": ["lookup_occupation"]}}'
        self.assertEqual(
            Config.from_env({"JUDGE_TOOL_SERVERS": raw}).judge.tool_servers,
            {"p": {"url": "https://a/", "cache_tools": ["lookup_occupation"]}},
        )

    def test_judge_tool_servers_reject_a_bad_shape(self) -> None:
        for raw in (
            "{not json",
            "[]",
            '{"x": {}}',
            '{"x": {"url": "https://a/", "token": "t"}}',
            '{"x": {"url": "https://a/", "cache_tools": "lookup"}}',
            '{"x": {"url": "https://a/", "cache_tools": [""]}}',
            '{"x": {"url": "https://a/", "oauth": {"token_url": "https://a/token", "client_id": "c"}}}',
            '{"x": {"url": "https://a/", "authorization_token": "t", "oauth": {"token_url": "u", "client_id": "c", "refresh_token": "r"}}}',
            '{"x": {"url": "https://a/", "auth": "basic"}}',
            '{"x": {"url": "https://a/", "auth": "none", "authorization_token": "t"}}',
        ):
            with self.subTest(raw=raw), self.assertRaises(ConfigError) as ctx:
                Config.from_env({"JUDGE_TOOL_SERVERS": raw})
            self.assertIn("JUDGE_TOOL_SERVERS", str(ctx.exception))

    def test_reference_documents_every_variable(self) -> None:
        cfg = Config.from_env({})
        text = render(cfg.sections())
        for env in ("DJANGO_SECRET_KEY", "REDIS_URL", "PERSONA_ROLEPLAYING_LLM", "JUDGE_PANEL", "DOCS_ROOT"):
            self.assertIn(f"`{env}`", text)
