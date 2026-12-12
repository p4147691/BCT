"""Public solo preparation across a remount, and the resulting first-Watch fence."""
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bct.core.models import Work
from bct.core.store import Store
from bct.mcp_server import build_mcp
from bct.send_delayed_message import SendDelayedMessageService, _rcc_submitted_text_sha256
from test_loop_self_dispatch import snapshot


CHAT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
TURN = OTHER + ":0:user"


class SoloReplacementTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_without_capture_binds_only_the_original_observation(self):
        prompt = "Check the replacement."
        sha = _rcc_submitted_text_sha256(prompt)
        at = int(time.time()*1000)
        marker = dict(conversationKey=CHAT, observationId=OTHER, sha256=sha, submittedAt=at-1000, turnKey="")
        empty = dict(ok=True, tabId=2, windowId=3, conversationKey=CHAT, observedAt=at, terminal=False,
                     observationState="IN_PROGRESS", latestUserTextOccurrenceCount=0, latestUserTurnKey="",
                     latestUserSha256="", completedLatestUserTurnKey="", firstSubmitRecovery=marker)
        bound = {**empty, "latestUserTextOccurrenceCount": 1, "latestUserTurnKey": TURN, "latestUserSha256": sha,
                 "firstSubmitRecovery": {**marker, "turnKey": TURN}}
        for scenario, expected in (
                ("normal", "PREPARED"), ("released", "LOOP_START_SOURCE_NOT_FOUND"),
                ("swapped_ticket", "LOOP_START_SOURCE_REPLACEMENT_CHANGED"),
                ("expired", "LOOP_START_SOURCE_REPLACEMENT_CHANGED"),
                ("terminal", "LOOP_START_SOURCE_REPLACEMENT_CHANGED"),
                ("moved", "LOOP_START_SOURCE_REPLACEMENT_CHANGED"),
                ("different_final_key", "LOOP_START_SOURCE_REPLACEMENT_CHANGED"),
                ("concurrent_source", "LOOP_START_SOURCE_AMBIGUOUS")):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                store = Store(Path(tmp)/"state.sqlite")
                store.create_work(Work("trial", "test", (tmp,), frozenset({"browser"}), "bct-mcp-local"))
                ops = SimpleNamespace(capabilities=("browser",), _features={"browser": Mock()})
                reads, rosters = [], []
                def status():
                    view = snapshot(owner=CHAT)
                    if rosters and scenario == "moved":
                        view["rcc"]["instances"][0]["session_id"] = "c"*32
                    if rosters and scenario == "concurrent_source":
                        view["current_nodes"]["items"].append({
                            **view["current_nodes"]["items"][0], "conversation_uuid": OTHER, "tab_id": 4})
                        tabs = view["rcc"]["instances"][0]["tabs"]
                        tabs.append({**tabs[0], "conversation_key": OTHER, "tab_id": 4})
                    rosters.append(True)
                    return {"monitor": view}
                def read(*, instance_id, conversation_key, expected_attachment):
                    reads.append(conversation_key)
                    if conversation_key == OTHER:
                        return {**bound, "conversationKey": OTHER, "tabId": 4, "firstSubmitRecovery": None}
                    self.assertEqual(expected_attachment, ("b"*32,2,3))
                    if len(reads)==1:
                        return {**empty, "firstSubmitRecovery": None} if scenario=="released" else empty
                    if scenario == "swapped_ticket":
                        return {**bound, "firstSubmitRecovery": {**bound["firstSubmitRecovery"], "observationId": CHAT}}
                    if scenario == "expired":
                        return {**bound, "observedAt": marker["submittedAt"]+120000}
                    if scenario == "terminal":
                        return {**bound, "terminal": True, "completedLatestUserTurnKey": TURN}
                    if scenario == "different_final_key" and len(reads)>2:
                        return {**bound, "latestUserTurnKey": CHAT+":0:user", "firstSubmitRecovery":
                                {**bound["firstSubmitRecovery"], "turnKey": CHAT+":0:user"}}
                    return bound
                server = build_mcp(SimpleNamespace(store=store,operations=ops),status_provider=status,compact_catalogue=True)
                with patch.object(SendDelayedMessageService,"latest",side_effect=read), patch(
                        "bct.persistent_loop_runtime._SOLO_REPLACEMENT_INTERVAL", 0.001):
                    result=(await server.call_tool("bct_loop_recipe",dict(
                        action="prepare_solo", work_id="trial", instruction_text=prompt))).structured_content
                self.assertEqual(result.get("reason",result["status"]),expected)
                self.assertNotIn("source_capture",result)
                if scenario=="normal":
                    self.assertEqual(result["source_user_turn_key"],TURN)
                    self.assertEqual(reads,[CHAT,CHAT,CHAT])
                if scenario=="released":
                    self.assertEqual(reads,[CHAT])

    def test_first_watch_can_observe_segments_merging_into_one_answer(self):
        from bct.loop_source_capture import first_reply_segments_time

        body = "The final answer."
        sha = hashlib.sha256(body.encode()).hexdigest()
        target = {"conversation_key": CHAT, "window_id": 3, "tab_id": 2}
        before = dict(ok=True, conversationKey=CHAT, tabId=2, windowId=3, observedAt=100,
                      responseTurnCount=3, responseTurnKey=OTHER, responseSha256="b"*64,
                      observationState="IN_PROGRESS", terminal=False, completedLatestUserTurnKey="",
                      latestUserTurnKey=TURN, latestUserSha256="a"*64, latestUserTextOccurrenceCount=1,
                      responseSourceUserTurnKey=TURN, responseSourceUserSha256="a"*64, responseSourceUserTextOccurrenceCount=1)
        self.assertEqual(first_reply_segments_time(before, target, TURN, "a"*64), 100)
        for change in ({"terminal": True}, {"latestUserTextOccurrenceCount": True}, {"responseTurnCount": 1},
                       {"windowId": 9}, {"responseSourceUserTurnKey": ""}, {"responseTurnKey": ""}, {"observedAt": None}):
            self.assertIsNone(first_reply_segments_time({**before, **change}, target, TURN, "a"*64))
        context = dict(execution_path="LOOP", instance_id="a"*32, watched_session_id="b"*32, watched_tab_id=2,
                       watched_window_id=3, baseline_count=3, baseline_key=OTHER, baseline_sha="b"*64,
                       baseline_generating=False, first_reply_segments_observed_at=100,
                       source_user_turn_key=TURN, source_user_sha256="a"*64)
        row = dict(context=context, conversation_key=CHAT, response_turn_id="first")
        after = {**before, "observedAt": 101, "responseTurnCount": 1, "responseText": body, "responseSha256": sha,
                 "observationState": "TERMINAL", "terminal": True, "inputReady": True, "generating": False}
        service = SendDelayedMessageService.__new__(SendDelayedMessageService)
        for key in (OTHER, CHAT):
            service.latest = Mock(return_value={**after, "responseTurnKey": key})
            self.assertTrue(service._response_for(row)["response_complete"])
            service.latest.assert_called_once_with(instance_id="a"*32, conversation_key=CHAT,
                                                   expected_attachment=("b"*32, 2, 3))
        for change in ({"observedAt": 100}, {"observedAt": None}, {"responseTurnKey": ""}, {"responseTurnCount": 0},
                       {"responseSha256": "b"*64}, {"latestUserTurnKey": ""}, {"responseSourceUserSha256": "f"*64},
                       {"latestUserTextOccurrenceCount": 2}, {"tabId": 7}, {"terminal": False}, {"inputReady": False}):
            service.latest = Mock(return_value={**after, **change})
            self.assertEqual(service._response_for(row), {}, change)
        del context["first_reply_segments_observed_at"]
        service.latest = Mock(return_value=after)
        self.assertEqual(service._response_for(row), {})

    def test_empty_first_reply_segment_baseline_accepts_only_same_terminal_wrapper(self):
        body = "Final response after tool segments collapse."
        digest = hashlib.sha256(body.encode()).hexdigest()
        ctx = dict(execution_path="LOOP", source_proof_kind="RCC_PREARM_USER_TURN",
                   instance_id="a"*32, watched_session_id="b"*32, watched_tab_id=2,
                   watched_window_id=3, baseline_count=3, baseline_key=OTHER,
                   baseline_sha="", baseline_generating=True,
                   source_user_turn_key=TURN, source_user_sha256="a"*64)
        row = dict(context=ctx, conversation_key=CHAT, response_turn_id="first")
        final = dict(ok=True, conversationKey=CHAT, tabId=2, windowId=3,
                     observedAt=200, observationState="TERMINAL", terminal=True,
                     generating=False, inputReady=True, responseTurnCount=1,
                     responseTurnKey=OTHER, completedLatestUserTurnKey=OTHER,
                     latestUserTurnKey=TURN, responseSourceUserTurnKey=TURN,
                     latestUserSha256="a"*64, responseSourceUserSha256="a"*64,
                     latestUserTextOccurrenceCount=1, responseSourceUserTextOccurrenceCount=1,
                     responseText=body, responseSha256=digest)
        service = SendDelayedMessageService.__new__(SendDelayedMessageService)
        service.latest = Mock(return_value=final)
        self.assertTrue(service._response_for(row)["response_complete"])
        service.latest.assert_called_once_with(instance_id="a"*32, conversation_key=CHAT,
                                                expected_attachment=("b"*32,2,3))
        for change in ({"responseTurnKey":CHAT}, {"completedLatestUserTurnKey":""},
                       {"tabId":7}, {"windowId":4}, {"conversationKey":OTHER},
                       {"responseSourceUserTurnKey":CHAT+":0:user"}, {"latestUserSha256":"b"*64},
                       {"responseSourceUserTextOccurrenceCount":2}, {"latestUserTextOccurrenceCount":True},
                       {"terminal":False}, {"inputReady":False}, {"generating":True},
                       {"responseSha256":"f"*64}, {"responseText":""}, {"responseTurnCount":0},
                       {"observedAt":None}):
            service.latest = Mock(return_value={**final, **change})
            self.assertEqual(service._response_for(row), {}, change)
        for change in ({"baseline_generating":False}, {"baseline_sha":"b"*64},
                       {"source_proof_kind":"BCT_PLANNED_SOURCE_SEND"}, {"watched_session_id":""},
                       {"baseline_key":CHAT}, {"execution_path":"DIRECT_EXACT_TARGET"}):
            service.latest = Mock(return_value=final)
            self.assertEqual(service._response_for({**row,"context":{**ctx,**change}}), {},change)

    def test_recovered_watch_requires_exact_attachment_source_and_new_terminal_reply(self):
        body = "Finished."
        sha = hashlib.sha256(body.encode()).hexdigest()
        context = dict(execution_path="LOOP", instance_id="a"*32, watched_session_id="b"*32, watched_tab_id=2, watched_window_id=3,
                       first_submit_replacement_id=OTHER, baseline_count=1, baseline_key="tool-placeholder",
                       baseline_sha="b"*64, baseline_generating=False, source_user_turn_key=TURN,
                       source_user_sha256="a"*64)
        row = dict(context=context, conversation_key=CHAT, response_turn_id="first")
        terminal = dict(ok=True,conversationKey=CHAT,tabId=2,windowId=3,responseTurnCount=1,terminal=True,
                        generating=False,inputReady=True,observationState="TERMINAL",responseTurnKey="reply",
                        responseText=body,responseSha256=sha,latestUserTurnKey=TURN,latestUserSha256="a"*64,
                        responseSourceUserTurnKey=TURN,responseSourceUserSha256="a"*64,
                        latestUserTextOccurrenceCount=1,responseSourceUserTextOccurrenceCount=1)
        service=SendDelayedMessageService.__new__(SendDelayedMessageService)
        service.latest=Mock(return_value=terminal)
        self.assertTrue(service._response_for(row)["response_complete"])
        service.latest.assert_called_once_with(instance_id="a"*32,conversation_key=CHAT,expected_attachment=("b"*32,2,3))
        for conflict in ({"tabId":4},{"conversationKey":OTHER},{"responseTurnKey":"tool-placeholder"},
                         {"latestUserTextOccurrenceCount":2},{"responseSourceUserTextOccurrenceCount":True},
                         {"responseSourceUserSha256":"e"*64},{"responseTurnCount":0},{"terminal":False},
                         {"observationState":"IN_PROGRESS"},{"generating":True},{"inputReady":False},
                         {"responseSha256":"b"*64}):
            with self.subTest(conflict=conflict):
                service.latest.return_value={**terminal,**conflict}
                self.assertEqual(service._response_for(row),{})
        service.latest.return_value=terminal
        del context["first_submit_replacement_id"]
        self.assertEqual(service._response_for(row),{})
