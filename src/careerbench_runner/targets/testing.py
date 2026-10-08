"""Contract tests for target interfaces. Inherit them in your interface's test suite.

    class MyInterfaceTests(TargetInterfaceContract, SimpleTestCase):
        interface_class = MyInterface

    class MySessionTests(TargetSessionContract, TestCase):
        def make_session(self):
            return MySession(self.transcript, client=FakeClient())

The session contract drives a real ``open`` → ``send`` → ``close`` cycle, so
``make_session`` should wire fakes for the network, not the real advisor.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import ClassVar

from asgiref.sync import async_to_sync

from django.contrib.admin.options import InlineModelAdmin

from careerbench_runner.targets.protocol import TargetSession, AdvisorEvent, AdvisorTurn
from careerbench_runner.targets.registry import TargetInterface, registry


class TargetInterfaceContract:
    """Structural expectations every registered interface must meet."""

    interface_class: ClassVar[type[TargetInterface]]

    def test_declares_key_and_queue(self) -> None:
        interface = self.interface_class()
        self.assertIsInstance(interface.key, str)
        self.assertTrue(interface.key)
        self.assertIsInstance(interface.queue, str)
        self.assertTrue(interface.queue)

    def test_session_class_is_a_target_session(self) -> None:
        session = self.interface_class().session_class()
        self.assertTrue(issubclass(session, TargetSession), session)

    def test_hooks_answer_in_the_contract_types(self) -> None:
        interface = self.interface_class()
        self.assertIsInstance(interface.description, str)
        self.assertIsInstance(interface.persona_prompt_addendum(), str)
        self.assertEqual(interface.validate_target_options({}), {})
        self.assertEqual(interface.validate_target_options(None), {})
        self.assertIsInstance(interface.describe_target_options({}), str)
        for inline in interface.admin_inlines():
            self.assertTrue(issubclass(inline, InlineModelAdmin), inline)

    def test_is_registered(self) -> None:
        interface = self.interface_class()
        self.assertIn(interface.key, registry)
        self.assertIsInstance(registry.get(interface.key), self.interface_class)

    def test_default_interface_builds_a_default_target(self) -> None:
        interface = self.interface_class()
        if interface.is_default:
            spec = interface.default_target()
            self.assertIsInstance(spec, dict)
            self.assertEqual(spec.get("interface"), interface.key)


class TargetSessionContract:
    """Behavioural expectations for a ``TargetSession`` driven by the runner."""

    def make_session(self) -> TargetSession:
        raise NotImplementedError("return a session wired to fakes")

    def persona_message(self) -> str:
        return "Hi, I want help choosing a career."

    def test_open_send_close(self) -> None:
        session = self.make_session()
        self.assertIsInstance(session, TargetSession)

        async def drive() -> AdvisorTurn:
            await session.open()
            try:
                return await session.send_learner_message(self.persona_message())
            finally:
                await session.close()

        turn = async_to_sync(drive)()
        self.assertIsInstance(turn, AdvisorTurn)
        self.assertIsInstance(turn.advisor_text, str)
        self.assertIsInstance(turn.usage_data, dict)
        self.assertIsInstance(turn.latency_data, dict)
        for event in turn.events:
            self.assertIsInstance(event, AdvisorEvent)

    def test_close_is_idempotent(self) -> None:
        session = self.make_session()

        async def drive() -> None:
            await session.close()
            await session.close()

        async_to_sync(drive)()


@contextmanager
def temporary_interface(interface_cls: type[TargetInterface]) -> Iterator[TargetInterface]:
    """Register an interface for the duration of a test and remove it afterwards."""
    registry.register(interface_cls)
    try:
        yield registry.get(interface_cls.key)
    finally:
        registry.unregister(interface_cls.key)
