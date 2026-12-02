"""Pending solo source confirmation cannot authorize a start on its own."""
from dataclasses import replace
import hashlib
import unittest
from unittest.mock import patch

from bct.core.models import Work
from bct.loop_recipe_contracts import LoopContractError
from bct.loop_solo_origin import SoloOrigins, peer_access_denied, retained_first_submit


class SoloOriginTests(unittest.TestCase):
    def setUp(self):
        self.origins = SoloOrigins()
        self.work = Work("trial", "trial", (".",), frozenset({"browser"}), "owner")
        self.chat = "11111111-1111-4111-8111-111111111111"
        self.turn = "22222222-2222-4222-8222-222222222222:0:user"
        self.target = dict(instance_id="a"*32, session_id="b"*32, tab_id=2, window_id=3, conversation_key=self.chat)
        self.pending = self.origins.issue(self.work, self.target, self.turn, "d"*64)
        self.handle = self.pending["entry_context_id"]
        self.origin = self.origins.get(self.work, self.handle)
        self.reply = dict(type="host:result", requestId="delayed-read-"+"a"*24, ok=True,
                          conversationKey=self.chat, tabId=2, windowId=3, observedAt=self.origin.issued_ms,
                          terminal=False, observationState="IN_PROGRESS", completedLatestUserTurnKey="",
                          latestUserTurnKey=self.turn, latestUserSha256="d"*64, latestUserTextOccurrenceCount=1,
                          responseTurnKey=self.chat, responseSourceUserTurnKey=self.turn,
                          responseSourceUserSha256="d"*64, responseSourceUserTextOccurrenceCount=1,
                          visibleSoloProgressSha256=hashlib.sha256(self.origin.line.encode()).hexdigest(),
                          responseText="Later assistant segment")

    def test_work_epoch_and_process_lifetime(self):
        self.assertEqual(self.pending["status"], "SOURCE_CONFIRMATION_REQUIRED")
        guide = self.pending["next_action"]
        self.assertLess(guide.index("Display display_line verbatim"), guide.index("action=start_solo"))
        for name in ("work_id", "entry_context_id", "instruction_text", "direction_text", "overall_plan",
                     "plan.initial_plan", "plan.completion_conditions", "description", "test_target", "source_head",
                     "active_stage_id", "depends_on", "requirements"):
            self.assertIn(name, guide)
        self.assertNotIn("manager", self.pending)
        for work in (replace(self.work, work_id="other"), replace(self.work, owner_principal_id="other"),
                     replace(self.work, assignment_epoch=self.work.assignment_epoch+1)):
            with self.assertRaisesRegex(LoopContractError, "ORIGIN_UNKNOWN"):
                self.origins.get(work, self.handle)
        with self.assertRaisesRegex(LoopContractError, "ORIGIN_UNKNOWN"):
            SoloOrigins().get(self.work, self.handle)
        with patch("bct.loop_solo_origin.time.monotonic", return_value=self.origin.deadline):
            with self.assertRaisesRegex(LoopContractError, "ORIGIN_EXPIRED"):
                self.origin.witnessed(self.target, self.reply)
            with self.assertRaisesRegex(LoopContractError, "ORIGIN_EXPIRED"):
                self.origins.get(self.work, self.handle)
        with self.assertRaisesRegex(LoopContractError, "ORIGIN_UNKNOWN"):
            self.origins.get(self.work, self.handle)

    def test_bound_live_assistant_and_exact_user_occurrence(self):
        self.assertTrue(self.origin.witnessed(self.target, self.reply))
        for change in (dict(visibleSoloProgressSha256=""), dict(visibleSoloProgressSha256=None, responseText=self.origin.line),
                       dict(responseSourceUserTurnKey=""), dict(responseSourceUserSha256="e"*64),
                       dict(responseSourceUserTextOccurrenceCount=True), dict(responseTurnKey="")):
            with self.subTest(change=list(change)):
                self.assertFalse(self.origin.witnessed(self.target, {**self.reply, **change}))
        empty = dict(latestUserTurnKey="", latestUserSha256="", latestUserTextOccurrenceCount=0)
        self.assertFalse(self.origin.witnessed(self.target, {**self.reply, **empty}))
        for change in (dict(latestUserTextOccurrenceCount=2), dict(latestUserTextOccurrenceCount=True),
                       dict(latestUserTurnKey=self.chat+":0:user"), dict(terminal=True),
                       dict(completedLatestUserTurnKey=self.turn), dict(conversationKey=""),
                       dict(tabId=True), dict(windowId=4), dict(ok=False), dict(type="unverified"),
                       dict(requestId="unverified"), dict(observedAt=self.origin.issued_ms-1)):
            with self.subTest(change=list(change)), self.assertRaisesRegex(LoopContractError, "ORIGIN_CHANGED"):
                self.origin.witnessed(self.target, {**self.reply, **change})
        with self.assertRaisesRegex(LoopContractError, "ORIGIN_CHANGED"):
            self.origin.witnessed({**self.target,"session_id":"c"*32}, self.reply)

    def test_bound_keyless_first_submit_requires_its_exact_visible_reply(self):
        proof = dict(kind="BOUND_ALIAS", conversationKey=self.chat, turnKey=self.turn, sha256="d"*64,
                     submittedAt=self.origin.issued_ms - 20, responseSourceIsAlias=True)
        reply = {**self.reply, "latestUserTurnKey": "", "responseSourceUserTurnKey": "", "firstSubmitSource": proof}
        self.assertTrue(self.origin.witnessed(self.target, reply))
        for change in (dict(visibleSoloProgressSha256=""), dict(responseSourceUserSha256="e"*64),
                       dict(responseSourceUserTextOccurrenceCount=2), dict(responseSourceUserTurnKey=self.turn),
                       dict(firstSubmitSource={**proof, "responseSourceIsAlias": False})):
            with self.subTest(change=list(change)):
                self.assertFalse(self.origin.witnessed(self.target, {**reply, **change}))
        for change in (dict(latestUserTextOccurrenceCount=2), dict(latestUserTextOccurrenceCount=True),
                       dict(latestUserSha256="e"*64), dict(firstSubmitObservation="RELEASED"), dict(terminal=True),
                       dict(firstSubmitSource={**proof, "kind": "OTHER"}),
                       dict(firstSubmitSource={**proof, "conversationKey": self.chat[::-1]}),
                       dict(firstSubmitSource={**proof, "submittedAt": self.origin.issued_ms - 120000}),
                       dict(firstSubmitSource={k:v for k,v in proof.items() if k != "kind"})):
            with self.subTest(change=list(change)):
                self.assertIsNone(retained_first_submit({**reply, **change}, self.chat))
                with self.assertRaisesRegex(LoopContractError, "ORIGIN_CHANGED"):
                    self.origin.witnessed(self.target, {**reply, **change})

    def test_two_pending_calls_cannot_use_each_others_progress(self):
        other = self.origins.issue(self.work, self.target, self.turn, "d"*64)
        self.assertNotEqual(other["entry_context_id"], self.handle)
        self.assertNotEqual(other["display_line"], self.origin.line)
        other_origin = self.origins.get(self.work, other["entry_context_id"])
        self.assertFalse(other_origin.witnessed(self.target, {**self.reply, "observedAt": other_origin.issued_ms}))
        with self.assertRaisesRegex(LoopContractError, "SOURCE_COMPETITOR_UNVERIFIED"):
            self.origins.issue(self.work, self.target, "fallback-turn-0", "d"*64)

    def test_host_denial_is_typed_and_never_inferred_from_missing_content(self):
        denial = {"type":"host:result", "requestId":"delayed-read-"+"b"*24, "ok":False,
                  "error":"Cannot access contents of the page. Extension manifest must request permission to access the respective host."}
        self.assertTrue(peer_access_denied(denial))
        for fields in ({"ok":True}, {"type":"other"}, {"requestId":None}, {"error":"Unavailable"}):
            self.assertFalse(peer_access_denied({**denial, **fields}))
