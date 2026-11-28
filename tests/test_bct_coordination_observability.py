from __future__ import annotations

import asyncio
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from bct.operation_queries import read_operation
from bct.status_views import coordination_attention, receipt_attention
from bct.trace_timing import completed_request_timings, recent_stages, TRACE_ID, traced_dispatch


class TimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_queue_is_observed_on_worker_admission(self):
        token = TRACE_ID.set("test-queue-correlation")
        try:
            self.assertEqual(await traced_dispatch(int, "17"), 17)
        finally:
            TRACE_ID.reset(token)
        row = next(e for e in recent_stages() if e["trace_id"] == "test-queue-correlation")
        self.assertEqual(row["stage"], "queue_acquired")
        self.assertGreaterEqual(row["queue_ms"], 0)

    def test_projection_correlates_interleaved_requests_and_preserves_absence(self):
        stages = [
            dict(trace_id="a", stage="request_ingress"),
            dict(trace_id="b", stage="request_ingress"),
            dict(trace_id="b", stage="queue_acquired", queue_ms=0.25),
            dict(trace_id="a", stage="handler_done", tool_kind="operation_get", wait_ms=11, execution_ms=3),
            dict(trace_id="b", stage="feature_execution", elapsed_ms=8),
            dict(trace_id="b", stage="handler_done", tool_kind="execute", execution_ms=19),
            dict(trace_id="a", stage="response_complete", asgi_total_ms=15),
            dict(trace_id="b", stage="response_complete", asgi_total_ms=30),
        ]
        a, b = completed_request_timings(stages)
        self.assertEqual((a["queue_ms"], a["tunnel_ms"], a["receipt_wait_ms"], a["execution_ms"]),
                         (None, None, 11, 3))
        self.assertEqual((b["queue_ms"], b["execution_ms"], b["core_http_ms"]), (0.25, 8, 30))


class ReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_journal_read_error_preserves_unknown_and_other_request_progress(self):
        store = Mock()
        state = SimpleNamespace(value="RUNNING")
        def read(**kwargs):
            if kwargs["operation_id"] == "other":
                return SimpleNamespace(state=SimpleNamespace(value="FINISHED"),
                                       as_dict=lambda: {"outcome": "APPLIED"})
            return SimpleNamespace(state=state, as_dict=lambda: {"outcome": "UNKNOWN"})
        store.get_operation_for.side_effect = read
        store.get_operation_steps_for.side_effect = sqlite3.OperationalError("database locked")
        store.get_effect_journal_for.return_value = [{"evidence": "exact"}]
        pending = asyncio.create_task(read_operation(store, principal_id="p", work_id="w",
                                                     operation_id="first", wait_seconds=1))
        other = await asyncio.wait_for(read_operation(store, principal_id="p", work_id="w",
                                                       operation_id="other"), 0.5)
        self.assertEqual(other["outcome"], "APPLIED")
        self.assertFalse(pending.done())
        state.value = "FINISHED"
        exact = await pending
        self.assertEqual(exact["unavailable_journals"], ["step_journal"])
        self.assertEqual(exact["effect_journal"], [{"evidence": "exact"}])
        self.assertEqual(exact["attention"], "RESULT_UNKNOWN")
        self.assertEqual(exact["next_safe_step"], "RECONCILE_SAME_RECEIPT_ONLY")
        self.assertEqual(store.mock_calls[0].kwargs["principal_id"], "p")

    def test_evidence_missing_approval_vs_worker_vs_unknown(self):
        self.assertEqual(receipt_attention("NOT_APPLIED", "APPROVAL_SIGNED_GRANT_REQUIRED"), "APPROVAL_REQUIRED")
        self.assertIsNone(receipt_attention("NOT_APPLIED", "APPROVAL_SCOPE_MISMATCH"))
        view = coordination_attention(
            {"monitor": {"claim_diagnostics": [{"outcome": "UNKNOWN", "operation_id": "o"}]}},
            [{"watch_state": "WATCHING", "next_safe_step": "WAIT_FOR_EXACT_RESPONSE"},
             {"watch_state": "RETURNED_TO_MANAGER"}],
        )
        self.assertEqual([r["state"] for r in view],
                         ["RESULT_UNKNOWN", "AWAITING_WORKER_RESPONSE", "AWAITING_MANAGER"])
