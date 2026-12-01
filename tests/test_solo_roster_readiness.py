"""Public solo source discovery with a confirmed peer that has no readiness."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from bct.core.models import Work
from bct.core.store import Store
from bct.loop_self_dispatch import LoopSelfDispatcher
from bct.loop_store import LoopStateError
from bct.mcp_server import build_mcp
from bct.send_delayed_message import _rcc_submitted_text_sha256
from test_loop_self_dispatch import snapshot


FIRST = "11111111-0000-4000-8000-000000000001"
LAST = "eeeeeeee-0000-4000-8000-000000000002"
INSTRUCTION = "Find the alternate input."
SOURCE_HASH = _rcc_submitted_text_sha256(INSTRUCTION)
OTHER_HASH = _rcc_submitted_text_sha256("Unrelated request")
UNCERTAIN = "LOOP_START_SOURCE_COMPETITOR_UNVERIFIED"


class SoloRosterReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def prepare(self, *, peer_first=True, peer_reply=None, peer_present=True,
                      second_hash=SOURCE_HASH, change_session=False, armed=False,
                      duplicate_tab=False, command="prepare_solo", peer_ready=False):
        peer, owner = (FIRST, LAST) if peer_first else (LAST, FIRST)
        view = snapshot(owner=owner)
        instance = view["rcc"]["instances"][0]
        node = view["current_nodes"]["items"][0]
        tab = instance["tabs"][0]
        activity = {"connection": {"disconnected": None}, "telemetry": {"readiness": ""}}
        if peer_ready:
            activity = {}
        view["current_nodes"]["items"].append({**node, **activity, "conversation_uuid": peer, "tab_id": 4})
        instance["tabs"].append({**tab, **activity, "conversation_key": peer, "tab_id": 4})
        if not peer_ready:
            with self.assertRaisesRegex(LoopStateError, "LOOP_NODE_NOT_EXACT_IDLE"):
                LoopSelfDispatcher.exact_route(view, peer, require_idle=False)
        if duplicate_tab:
            instance["tabs"].append({**instance["tabs"][-1], "tab_id": 5})

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "fixture.sqlite")
            store.create_work(Work("trial", "test", (tmp,), frozenset({"browser"}), "bct-mcp-local"))
            if armed:
                directory = Path(tmp) / "solo-prepare-capture"
                directory.mkdir()
                (directory / "target.json").write_text(json.dumps(dict(
                    instance_id="a"*32, session_id="b"*32, tab_id=2, window_id=3,
                    expires_at_unix=int(time.time())+300)))
            browser = Mock()
            locations = [{"conversationKey": owner, "tabId": 2, "windowId": 3}]
            if peer_present:
                locations.append({"conversationKey": peer, "tabId": 4, "windowId": 3})
            browser._read_target_state.return_value = ("b"*32, locations)
            if change_session:
                # A differently attached peer cannot authorize exclusion, even when the source is readable.
                browser._read_target_state.side_effect = [("c"*32, locations), ("b"*32, locations)]
            reads = []

            def reply(**request):
                key = request["extra"]["conversationKey"]
                reads.append(key)
                result = dict(ok=True, requestId=request["request_id"], conversationKey=key,
                              tabId=4 if key == peer else 2, windowId=3,
                              latestUserTurnKey=key+":0:user", latestUserTextOccurrenceCount=1,
                              latestUserSha256=OTHER_HASH if key == peer else second_hash)
                if key == peer:
                    result.update(peer_reply or {})
                return result

            browser.client.request.side_effect = reply
            ops = SimpleNamespace(capabilities=("browser",), _features={"browser": browser})
            server = build_mcp(SimpleNamespace(store=store, operations=ops),
                               status_provider=lambda: {"monitor": view}, compact_catalogue=True)
            result = (await server.call_tool("bct_loop_recipe", dict(
                action=command, work_id="trial", instruction_text=INSTRUCTION))).structured_content
            record = None
            if armed:
                receipt = directory / (result["source_capture"]["receipt_id"]+".json")
                record = json.loads(receipt.read_bytes())
                self.assertNotIn(peer, receipt.read_text())
            return result, reads, record

    async def test_distinct_peer_before_or_after_source(self):
        for first, armed in ((True, False), (False, False), (True, True)):
            with self.subTest(first=first, armed=armed):
                result, reads, record = await self.prepare(peer_first=first, armed=armed)
                owner = LAST if first else FIRST
                self.assertEqual(reads, [FIRST, LAST])
                self.assertEqual(result["status"], "PREPARED")
                self.assertEqual(result["manager"]["conversation_key"], owner)
                self.assertEqual(result["source_user_turn_key"], owner+":0:user")
                if armed:
                    self.assertEqual(record["read_state"], "RETURNED")
                    self.assertEqual(record["scan_events"][-1],
                                     {"position": 1, "reason": "EXCLUDED_DIFFERENT_USER_TURN"})

    async def test_uncertain_peer_cannot_be_ignored_or_selected(self):
        for fields in (
            {"latestUserSha256": None},
            {"latestUserTurnKey": ""}, {"latestUserTurnKey": FIRST+":1:assistant"},
            {"latestUserTextOccurrenceCount": 0}, {"latestUserTextOccurrenceCount": True},
            {"firstSubmitRecovery": {"sha256": SOURCE_HASH}}, {"firstSubmitSource": {"sha256": SOURCE_HASH}},
            {"ok": False}, {"windowId": 4}, {"tabId": 2}, {"conversationKey": LAST},
        ):
            with self.subTest(fields=fields):
                result, reads, record = await self.prepare(peer_reply=fields, armed=True)
                self.assertEqual(reads, [FIRST, LAST])
                self.assertEqual(result["reason"], UNCERTAIN)
                self.assertNotIn("entry_context_id", result)
                self.assertEqual(record["rcc"]["tabId"], 2)
                self.assertEqual(record["scan_events"][-1], {"position": 1, "reason": UNCERTAIN})

    async def test_host_denial_requests_origin_confirmation_without_selecting_a_manager(self):
        denied = {"type":"host:result", "ok":False,
                  "error":"Cannot access contents of the page. Extension manifest must request permission to access the respective host."}
        for armed in (False, True):
            result, reads, record = await self.prepare(peer_reply=denied, armed=armed)
            self.assertEqual(reads, [FIRST, LAST])
            self.assertEqual(result["status"], "SOURCE_CONFIRMATION_REQUIRED")
            self.assertNotIn("manager", result)
            self.assertNotIn("source_user_turn_key", result)
            if armed:
                self.assertEqual(record["scan_events"][-1]["reason"], "LOOP_START_SOURCE_PEER_ACCESS_DENIED")
                self.assertNotIn(result["display_line"], json.dumps(record))

    async def test_matching_unready_peer_neither_disappears_nor_becomes_manager(self):
        for other_hash, reason in ((SOURCE_HASH, "LOOP_START_SOURCE_AMBIGUOUS"),
                                   (OTHER_HASH, "LOOP_START_SOURCE_READINESS_UNVERIFIED")):
            with self.subTest(other_hash=other_hash):
                result, reads, _ = await self.prepare(peer_reply={"latestUserSha256": SOURCE_HASH},
                                                      second_hash=other_hash)
                self.assertEqual(reads, [FIRST, LAST])
                self.assertEqual(result["reason"], reason)
                self.assertNotIn("entry_context_id", result)

    async def test_inexact_unready_attachment_keeps_healthy_source_unbound(self):
        for change in ({"change_session": True}, {"peer_present": False}, {"duplicate_tab": True}):
            with self.subTest(change=change):
                result, reads, _ = await self.prepare(**change)
                self.assertEqual(reads, [LAST])
                self.assertEqual(result["reason"], UNCERTAIN)

    async def test_ready_competitor_and_non_solo_keep_existing_rules(self):
        result, _, _ = await self.prepare(peer_ready=True, peer_reply={"latestUserSha256": SOURCE_HASH})
        self.assertEqual(result["reason"], "LOOP_START_SOURCE_AMBIGUOUS")
        result, reads, _ = await self.prepare(command="prepare")
        self.assertEqual(result["reason"], "LOOP_START_SOURCE_UNAVAILABLE")
        self.assertEqual(reads, [])
