"""Solo intake may wait for an overlapping read, then uses a fresh complete roster."""
import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bct import monitor_runtime as monitor
from bct.core.models import Work
from bct.core.store import Store
from bct.current_nodes import classify_current_nodes
from bct.integrations.rcc import RelayUnavailable
from bct.mcp_server import build_mcp
from bct.send_delayed_message import _rcc_submitted_text_sha256
from test_loop_self_dispatch import production_snapshot


OWNER = "eeeeeeee-0000-4000-8000-000000000002"
INSTANCE = "a" * 32
SESSION = "b" * 32
PROMPT = "Find the alternate file."


def projection(*instances):
    return {"monitor": {"current_nodes": classify_current_nodes(list(instances)),
                        "rcc": {"instances": list(instances)}}}


class SoloRosterOverlapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / "fixture.sqlite")
        self.store.create_work(Work("trial", "isolated", (str(self.root),), frozenset({"browser"}), "bct-mcp-local"))
        self.capture = self.root / "solo-prepare-capture"
        self.capture.mkdir()
        (self.capture / "target.json").write_text(json.dumps({
            "instance_id": INSTANCE, "session_id": SESSION, "tab_id": 2, "window_id": 3,
            "expires_at_unix": int(time.time()) + 300,
        }))
        self.browser = Mock()
        self.browser._read_target_state.return_value = (SESSION, [dict(conversationKey=OWNER, tabId=2, windowId=3)])
        self.browser.client.request.side_effect = lambda **args: dict(
            ok=True, type="host:result", requestId=args["request_id"], conversationKey=OWNER, tabId=2, windowId=3,
            latestUserTurnKey=OWNER + ":0:user", latestUserSha256=_rcc_submitted_text_sha256(PROMPT),
            latestUserTextOccurrenceCount=1, completedLatestUserTurnKey="")
        self.enterContext(patch.object(monitor, "_RCC_HEALTH", {}))
        self.enterContext(patch.object(monitor, "_RCC_INFLIGHT", set()))
        self.open = production_snapshot(owner=OWNER)["rcc"]["instances"][0]
        self.busy = {**self.open, "state": "UNKNOWN", "error": "PROBE_IN_PROGRESS", "cached": True}

    async def prepare(self, provider, action="prepare_solo"):
        ops = SimpleNamespace(capabilities=("browser",), _features={"browser": self.browser})
        server = build_mcp(SimpleNamespace(store=self.store, operations=ops), status_provider=provider, compact_catalogue=True)
        result = (await server.call_tool("bct_loop_recipe", dict(
            action=action, work_id="trial", instruction_text=PROMPT))).structured_content
        ref = result.get("source_capture")
        receipt = json.loads((self.capture / (ref["receipt_id"] + ".json")).read_bytes()) if ref else {}
        return result, receipt

    async def test_two_real_status_builds_share_no_cached_authority(self):
        entered, release = threading.Event(), threading.Event()
        wire = []

        def reply(**request):
            wire.append(request["request_id"])
            if len(wire) == 1:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("fixture owner was not released")
            return {"state": dict(sessionId=SESSION, tabs=[dict(tabId=2, windowId=3, url="https://chatgpt.com/c/" + OWNER)],
                                  endpoints=[dict(tabId=2, conversationKey=OWNER, presence="OPEN",
                                                  connection={"disconnected": False}, telemetry={"readiness": "IDLE"})])}

        self.enterContext(patch.object(monitor, "discover_instance_ids", return_value=[INSTANCE]))
        self.enterContext(patch.object(monitor, "NamedPipeRelayClient", return_value=SimpleNamespace(request=reply)))

        def status():
            raw = monitor.build_monitor_state(store=self.store, service_state={}, data_root=self.root)
            if raw["current_nodes"]["unavailable_instances"]:
                release.set()
            return {"monitor": raw}

        sibling = asyncio.create_task(asyncio.to_thread(status))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            result, receipt = await self.prepare(status)
        finally:
            release.set()
            await sibling
        self.assertEqual(result["status"], "PREPARED")
        self.assertEqual(result["source_user_turn_key"], OWNER + ":0:user")
        first, fresh = receipt["roster_reads"]
        self.assertEqual((first["observation_state"], first["fresh_instance_count"], first["unavailable_instances"]),
                         ("UNAVAILABLE", 0, 1))
        self.assertTrue(first["overlap_wait_finished"])
        self.assertEqual(first["errors"][0]["error"], "PROBE_IN_PROGRESS")
        self.assertEqual((fresh["observation_state"], fresh["unavailable_instances"], fresh["errors"]), ("FRESH", 0, []))
        self.assertEqual(len(set(wire)), 2)
        self.assertEqual(self.browser.client.request.call_count, 1)

    async def test_collision_recovery_does_not_require_an_armed_operator(self):
        (self.capture / "target.json").unlink()
        provider = Mock(side_effect=[projection(self.busy), projection(self.open)])
        result, receipt = await self.prepare(provider)
        self.assertEqual((result["status"], provider.call_count, receipt), ("PREPARED", 2, {}))

    async def test_partial_freshness_waits_only_for_exclusively_overlapping_instances(self):
        other = {**self.busy, "instance_id": "c" * 32}
        current = {**other, "cached": False, "state": "OPEN", "tabs": []}
        result, receipt = await self.prepare(Mock(side_effect=[
            projection(self.open, other), projection(self.open, current)]))
        self.assertEqual(result["status"], "PREPARED")
        first = receipt["roster_reads"][0]
        self.assertEqual((first["observation_state"], first["fresh_instance_count"], first["reported_instance_count"],
                          first["unavailable_instances"]), ("FRESH", 1, 2, 1))
        self.browser.client.request.reset_mock()
        unavailable = {**other, "instance_id": "d" * 32, "state": "UNAVAILABLE", "error": "RelayUnavailable",
                       "error_code": "RCC_PIPE_UNAVAILABLE:private-detail"}
        provider = Mock(return_value=projection(self.open, other, unavailable))
        result, receipt = await self.prepare(provider)
        self.assertEqual((result["reason"], provider.call_count), ("LOOP_START_SOURCE_UNAVAILABLE", 1))
        item, = receipt["roster_reads"]
        self.assertEqual((item["unavailable_instances"], item["decision"]), (2, "REJECTED"))
        self.assertIn("RCC_PIPE_UNAVAILABLE", json.dumps(item))
        self.assertNotIn("private-detail", json.dumps(receipt))
        self.browser.client.request.assert_not_called()

    async def test_persistent_overlap_and_missing_or_changed_instance_do_not_read_a_chat(self):
        for final in (projection(), projection({**self.open, "instance_id": "f" * 32}),
                      projection({**self.open, "session_id": "c" * 32})):
            with self.subTest(final=final["monitor"]["current_nodes"]["observation"]):
                result, receipt = await self.prepare(Mock(side_effect=[projection(self.busy), final]))
                self.assertEqual(result["reason"], "LOOP_START_SOURCE_UNAVAILABLE")
                self.assertEqual(receipt["roster_reads"][-1]["decision"], "INSTANCE_OR_SESSION_CHANGED")
                self.assertEqual(receipt["read_state"], "NOT_VISITED")
        provider = Mock(return_value=projection(self.busy))
        with patch.object(monitor, "wait_for_rcc_probes", return_value=False):
            result, receipt = await self.prepare(provider)
        self.assertEqual((result["reason"], provider.call_count), ("LOOP_START_SOURCE_UNAVAILABLE", 1))
        self.assertFalse(receipt["roster_reads"][0]["overlap_wait_finished"])
        provider.reset_mock()
        result, receipt = await self.prepare(provider)
        self.assertEqual((result["reason"], provider.call_count), ("LOOP_START_SOURCE_UNAVAILABLE", 3))
        self.browser.client.request.assert_not_called()

    async def test_competing_turn_discovered_after_wait_rejects_both_sources(self):
        other = "11111111-0000-4000-8000-000000000001"
        peer = {**self.open["tabs"][0], "tab_id": 4, "node_label": "N41",
                "conversation_key": other, "url": "https://chatgpt.com/c/" + other}
        refreshed = {**self.open, "tabs": [*self.open["tabs"], peer]}
        self.browser._read_target_state.return_value = (SESSION, [
            dict(conversationKey=OWNER, tabId=2, windowId=3), dict(conversationKey=other, tabId=4, windowId=3)])
        original = self.browser.client.request.side_effect

        def same_prompt(**args):
            key = args["extra"]["conversationKey"]
            return {**original(**args), "conversationKey": key, "latestUserTurnKey": key + ":0:user",
                    "tabId": args["extra"]["tabId"]}

        self.browser.client.request.side_effect = same_prompt
        result, receipt = await self.prepare(Mock(side_effect=[projection(self.busy), projection(refreshed)]))
        self.assertEqual(result["reason"], "LOOP_START_SOURCE_AMBIGUOUS")
        self.assertNotIn("entry_context_id", result)
        self.assertEqual(self.browser.client.request.call_count, 2)
        self.assertEqual([x["decision"] for x in receipt["roster_reads"]], ["WAIT_FOR_PROBE", "ACCEPTED"])

    async def test_empty_missing_deferred_and_transport_errors_are_distinguishable(self):
        client = SimpleNamespace(request=Mock(side_effect=RelayUnavailable("RCC_PIPE_UNAVAILABLE:private-detail")))
        with patch.object(monitor, "NamedPipeRelayClient", return_value=client):
            failed = monitor._rcc_states([INSTANCE])
            cooled_down = monitor._rcc_states([INSTANCE])
        self.assertEqual(client.request.call_count, 1)
        for rows in (failed, cooled_down):
            provider = Mock(return_value=projection(*rows))
            result, receipt = await self.prepare(provider)
            self.assertEqual((result["reason"], provider.call_count), ("LOOP_START_SOURCE_UNAVAILABLE", 1))
            item, = receipt["roster_reads"]
            self.assertEqual(item["errors"][0]["code"], "RCC_PIPE_UNAVAILABLE")
            self.assertNotIn("private-detail", json.dumps(receipt))
        for snap, state, count in ((projection(), "NOT_OBSERVED", 0),
                                   ({"monitor": {}}, None, None),
                                   (projection({**self.busy, "error": "PROBE_DEFERRED"}), "UNAVAILABLE", 1)):
            provider = Mock(return_value=snap)
            result, receipt = await self.prepare(provider)
            self.assertEqual((result["reason"], provider.call_count), ("LOOP_START_SOURCE_UNAVAILABLE", 1))
            item, = receipt["roster_reads"]
            self.assertEqual((item["observation_state"], item["unavailable_instances"]), (state, count))
        self.browser.client.request.assert_not_called()

    async def test_classic_prepare_keeps_immediate_failure(self):
        provider = Mock(return_value=projection(self.busy))
        result, receipt = await self.prepare(provider, action="prepare")
        self.assertEqual((result["reason"], provider.call_count, receipt), ("LOOP_START_SOURCE_UNAVAILABLE", 1, {}))
        self.browser.client.request.assert_not_called()
