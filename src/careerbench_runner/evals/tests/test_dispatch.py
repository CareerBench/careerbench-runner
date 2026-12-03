"""How sync-mode pairs are enqueued: fan-out by default, or a Celery chain when sequential."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from careerbench_runner.evals.services import EvalDispatcher
from careerbench_runner.jobs.enums import EvalResultStatus


def pending_stub(uuid: str) -> MagicMock:
    stub = MagicMock()
    stub.status = EvalResultStatus.PENDING
    stub.uuid = uuid
    return stub


class EvalDispatcherTests(SimpleTestCase):
    @override_settings(EVAL_DISPATCH_SEQUENTIAL=False)
    def test_default_fans_out_one_task_per_pair(self) -> None:
        with patch("careerbench_runner.evals.tasks.run_eval_pair") as pair:
            EvalDispatcher().dispatch([pending_stub("a"), pending_stub("b")])
        self.assertEqual([call.args[0] for call in pair.delay.call_args_list], ["a", "b"])

    @override_settings(EVAL_DISPATCH_SEQUENTIAL=True)
    def test_sequential_enqueues_a_chain(self) -> None:
        chain_result = MagicMock()
        with patch("careerbench_runner.evals.tasks.run_eval_pair") as pair, \
                patch("celery.chain", return_value=chain_result) as chain_fn:
            pair.si.side_effect = lambda uuid: f"sig:{uuid}"
            EvalDispatcher().dispatch([pending_stub("a"), pending_stub("b")])
        chain_fn.assert_called_once_with("sig:a", "sig:b")
        chain_result.delay.assert_called_once_with()
        pair.delay.assert_not_called()
