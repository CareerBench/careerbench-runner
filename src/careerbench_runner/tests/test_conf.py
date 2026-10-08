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
        self.assertEqual(cfg.persona.max_messages_per_transcript, 12)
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

    def test_reference_documents_every_variable(self) -> None:
        cfg = Config.from_env({})
        text = render(cfg.sections())
        for env in ("DJANGO_SECRET_KEY", "REDIS_URL", "PERSONA_ROLEPLAYING_LLM", "JUDGE_PANEL", "DOCS_ROOT"):
            self.assertIn(f"`{env}`", text)
