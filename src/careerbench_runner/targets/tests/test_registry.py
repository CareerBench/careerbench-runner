"""The target registry, its hooks' defaults, its system checks and the interfaces endpoint."""
from __future__ import annotations

import json

from django.core.checks import Error
from django.test import Client, SimpleTestCase, TestCase
from rest_framework_api_key.models import APIKey

from careerbench_runner.jobs import queues
from careerbench_runner.targets.checks import check_target_interfaces
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.protocol import TargetSession, AdvisorTurn
from careerbench_runner.targets.schemas import TargetCreateSchema
from careerbench_runner.targets.registry import TargetInterface, TargetRegistry, UnknownTargetInterface, registry


class EchoBackend(TargetSession):
    async def open(self) -> None:
        return None

    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        return AdvisorTurn(advisor_text=learner_message)

    async def close(self) -> None:
        return None


class EchoTarget(TargetInterface):
    """Repeats the learner. A registry test double (the shipped one is `echo`).

    Second paragraph: not part of the description.
    """

    key = "parrot"
    queue = queues.GEN

    def session_class(self):
        return EchoBackend


class RegistryTests(SimpleTestCase):
    def test_register_get_and_introspect(self) -> None:
        reg = TargetRegistry()
        reg.register(EchoTarget)
        interface = reg.get("parrot")
        self.assertIsInstance(interface, EchoTarget)
        self.assertIn("parrot", reg)
        self.assertEqual(reg.keys(), ("parrot",))
        self.assertEqual(reg.for_queue(queues.GEN), ("parrot",))
        self.assertEqual(reg.choices(), [("parrot", "parrot")])
        self.assertEqual(interface.description, "Repeats the learner. A registry test double (the shipped one is `echo`).")

    def test_registering_twice_is_idempotent_but_kind_clashes_are_errors(self) -> None:
        reg = TargetRegistry()
        reg.register(EchoTarget)
        reg.register(EchoTarget)

        class OtherEcho(EchoTarget):
            pass

        with self.assertRaises(ValueError):
            reg.register(OtherEcho)

    def test_unknown_kind_names_the_registered_ones(self) -> None:
        reg = TargetRegistry()
        reg.register(EchoTarget)
        with self.assertRaises(UnknownTargetInterface) as ctx:
            reg.get("nope")
        self.assertIn("parrot", str(ctx.exception))

    def test_no_default_interface_is_none_and_two_is_an_error(self) -> None:
        reg = TargetRegistry()
        reg.register(EchoTarget)
        self.assertIsNone(reg.default())

        class DefaultA(EchoTarget):
            key = "a"
            is_default = True

        class DefaultB(EchoTarget):
            key = "b"
            is_default = True

        reg.register(DefaultA)
        self.assertIs(type(reg.default()), DefaultA)
        reg.register(DefaultB)
        with self.assertRaises(LookupError):
            reg.default()

    def test_the_shipped_interfaces_are_registered_by_their_apps(self) -> None:
        self.assertEqual(set(registry.keys()), {"echo", "openrouter", "anthropic"})
        self.assertEqual(registry.default().key, "echo")
        self.assertEqual(set(registry.for_queue(queues.GEN)), {"echo", "openrouter", "anthropic"})
        self.assertEqual(queues.queue_for_interface("echo"), queues.GEN)


class HookDefaultTests(TestCase):
    """What an interface gets without overriding anything."""

    def test_create_target_is_a_ready_static_endpoint(self) -> None:
        target = EchoTarget().create_target(TargetCreateSchema(name="e", interface="parrot", url="http://parrot.test/"))
        self.assertEqual((target.interface, target.url, target.status), ("parrot", "http://parrot.test", TargetStatus.READY))
        self.assertIsNone(EchoTarget().describe(target))
        EchoTarget().request_teardown(target)
        self.assertEqual(Target.objects.get(pk=target.pk).status, TargetStatus.TORN_DOWN)

    def test_create_target_rejects_options_and_a_missing_url(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            EchoTarget().create_target(TargetCreateSchema(name="e", interface="parrot", url="http://x", options={"a": 1}))
        self.assertIn("take no options", str(ctx.exception))
        with self.assertRaises(ValueError):
            EchoTarget().create_target(TargetCreateSchema(name="e", interface="parrot"))

    def test_options_prompt_and_inlines_defaults(self) -> None:
        interface = EchoTarget()
        self.assertEqual(interface.validate_target_options(None), {})
        with self.assertRaises(ValueError):
            interface.validate_target_options({"model": "x"})
        self.assertEqual(interface.describe_target_options({"model": "x"}), "")
        self.assertEqual(interface.persona_prompt_addendum(), "")
        self.assertEqual(interface.admin_inlines(), ())
        interface.validate_goals([])  # no-op


class ChecksTests(SimpleTestCase):
    def test_installed_kinds_pass(self) -> None:
        self.assertEqual([p for p in check_target_interfaces(None) if isinstance(p, Error)], [])

    def test_a_broken_plugin_is_reported_by_name(self) -> None:
        class Broken(TargetInterface):
            key = "broken"
            queue = "gen.broken"

            def session_class(self):
                return object

        registry.register(Broken)
        try:
            problems = check_target_interfaces(None)
        finally:
            registry.unregister("broken")
        ids = {p.id for p in problems}
        self.assertIn("targets.E005", ids)  # session_class not a TargetSession
        self.assertTrue(any("Broken" in str(p.msg) for p in problems))


class InterfacesApiTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")

    def test_lists_registered_interfaces_with_their_descriptions(self) -> None:
        resp = self.client.get("/api/targets/interfaces")
        self.assertEqual(resp.status_code, 200, resp.content)
        by_key = {k["key"]: k for k in resp.json()}
        self.assertTrue(by_key["echo"]["is_default"])
        self.assertIn("Replies with the learner", by_key["echo"]["description"])
        self.assertEqual(by_key["echo"]["queue"], queues.GEN)

    def test_unknown_interface_and_options_on_a_static_one_are_400(self) -> None:
        resp = self.client.post(
            "/api/targets",
            data=json.dumps({"name": "x", "interface": "nope", "url": "https://x.test"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Unknown target interface", resp.json()["detail"])
        resp = self.client.post(
            "/api/targets",
            data=json.dumps({"name": "y", "interface": "echo", "options": {"provisioner": "docker"}}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("take no options", resp.json()["detail"])
