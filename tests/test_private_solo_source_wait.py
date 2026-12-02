"""Resuming the private MCP precheck never supplies a user turn or a Watch receipt."""
import hashlib
from pathlib import Path
import tempfile
import unittest
import uuid

from scripts.solo_private.private_source import BoundTurn, SourceWait, verify_candidate_read


class PrivateSourceWaitTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "wait.sqlite"
        self.chat = str(uuid.uuid4())
        self.scope = dict(state_request_id="first", app_id="private", instance_id="instance", session_id="session")
        self.sha = "a" * 64
        self.target = BoundTurn(self.chat, 1, 2, self.sha, 1000)
        self.wait = SourceWait(self.path, self.target, self.scope)
        self.turn = str(uuid.uuid4())
        self.key = self.turn + ":0:user"
        self.now = 1000

    def sample(self, count=0, **overrides):
        self.now += 1
        return dict(dict(type="host:result", ok=True, requestId="delayed-read-" + uuid.uuid4().hex[:24],
                         conversationKey=self.chat, tabId=1, windowId=2, observedAt=self.now,
                         terminal=False, generating=True, observationState="EMPTY" if not count else "IN_PROGRESS",
                         latestUserTextOccurrenceCount=count, latestUserTurnKey=self.key if count else "",
                         latestUserSha256=self.sha if count else "", completedLatestUserTurnKey="",
                         firstSubmitObservation="UNARMED"), **overrides)

    def observe(self, reply, ticket="", wait=None):
        return (wait or self.wait).observe(reply, ticket, now_ms=self.now)

    def pending(self):
        return self.observe(self.sample())

    def test_thirteen_gaps_resume_after_restart_with_visible_private_challenge(self):
        pending = self.pending()
        token = pending["continuation_id"]
        for _ in range(12):
            self.assertEqual(self.observe(self.sample(), token), pending)
        self.now += 244_345
        recovered = SourceWait(self.path, self.target, self.scope)
        self.assertEqual(self.observe(self.sample(1), token, recovered)["status"], "SOURCE_PENDING")
        marker = hashlib.sha256(pending["display_line"].encode()).hexdigest()
        ready = self.observe(self.sample(1, visibleSoloProgressSha256=marker), token, recovered)
        self.assertEqual(ready["status"], "READY")
        verify_candidate_read(*recovered.start_witness(), self.sample(1))
        with self.assertRaisesRegex(ValueError, "TICKET_MISMATCH"):
            self.observe(self.sample(1))
        with self.assertRaisesRegex(ValueError, "CHANGED_BEFORE_CORE_READ"):
            verify_candidate_read(*recovered.start_witness(), self.sample(1, latestUserTurnKey=str(uuid.uuid4())+":0:user"))

    def test_ended_response_confirms_identity_only(self):
        token = self.pending()["continuation_id"]
        r = self.sample(1, terminal=True, generating=False, observationState="TERMINAL",
                        completedLatestUserTurnKey=self.turn, responseTurnKey=self.turn,
                        responseSourceUserTurnKey=self.key, responseSourceUserSha256=self.sha,
                        responseSourceUserTextOccurrenceCount=1)
        self.assertEqual(self.observe(r, token)["status"], "SOURCE_CONFIRMED_AFTER_RESPONSE")
        with self.assertRaisesRegex(ValueError, "PREPARE_REQUIRED"):
            self.wait.start_witness()

    def test_linked_terminal_can_be_followed_only_by_fresh_active_same_source(self):
        pending = self.pending()
        ticket = pending["continuation_id"]
        terminal = self.sample(1, terminal=True, generating=False, observationState="TERMINAL",
                               completedLatestUserTurnKey=self.turn, responseTurnKey=self.turn,
                               responseSourceUserTurnKey=self.key, responseSourceUserSha256=self.sha,
                               responseSourceUserTextOccurrenceCount=1)
        ended = self.observe(terminal, ticket)
        self.assertFalse(ended["plan_saved"])
        self.assertIsNone(self.wait.pending_ticket(now_ms=self.now))
        self.assertEqual(ended["continuation_id"], ticket)
        with self.assertRaisesRegex(ValueError, "PREPARE_REQUIRED"):
            self.wait.start_witness()
        self.assertEqual(self.observe(self.sample(), ticket)["status"], "SOURCE_PENDING")
        self.assertEqual(self.observe(self.sample(1), ticket)["status"], "SOURCE_PENDING")
        marker = hashlib.sha256(pending["display_line"].encode()).hexdigest()
        self.assertEqual(self.observe(self.sample(1, visibleSoloProgressSha256=marker), ticket)["status"], "READY")
        verify_candidate_read(*self.wait.start_witness(), self.sample(1))

    def test_reject_duplicate_wrong_room_missing_digest_stale_and_mixed_sources(self):
        for changes, code in [
            ({"latestUserTextOccurrenceCount":2}, "NOT_UNIQUE"),
            ({"latestUserTextOccurrenceCount":None}, "COUNT_UNVERIFIED"),
            ({"conversationKey":str(uuid.uuid4())}, "ATTACHMENT_UNVERIFIED"),
            ({"latestUserSha256":"b"*64}, "RENDERED_HASH_MISMATCH"),
            ({"tabId":99}, "ATTACHMENT_UNVERIFIED"),
            ({"responseSourceUserTurnKey":"another"}, "REPLY_ASSOCIATION_MISMATCH"),
            ({"visibleSoloProgressSha256":"f"*64}, "PROGRESS_MISMATCH"),
            ({"observedAt":0}, "PREDATES_RESERVATION"),
        ]:
            with self.subTest(code=code, fields=list(changes)):
                wait = SourceWait(self.path.with_name(uuid.uuid4().hex), self.target, self.scope)
                pending = self.observe(self.sample(), wait=wait)
                with self.assertRaisesRegex(ValueError, code):
                    self.observe(self.sample(1, **changes), pending["continuation_id"], wait)
                with self.assertRaisesRegex(ValueError, code):
                    self.observe(self.sample(1), pending["continuation_id"], wait)

    def test_token_and_reservation_bind_work_across_calls(self):
        token = self.pending()["continuation_id"]
        for f in ("state_request_id", "app_id", "session_id", "instance_id"):
            wait = SourceWait(self.path, self.target, {**self.scope, f:"other"})
            with self.assertRaisesRegex(ValueError, "RESERVATION_CHANGED"):
                self.observe(self.sample(1), token, wait)
        for token in ("", "another"):
            with self.assertRaisesRegex(ValueError, "TICKET_MISMATCH"):
                self.observe(self.sample(1), token)

    def test_repeated_id_and_absolute_expiry(self):
        gap = self.sample()
        token = self.observe(gap)["continuation_id"]
        with self.assertRaisesRegex(ValueError, "STALE_OBSERVATION"):
            self.observe(gap, token)
        wait = SourceWait(self.path.with_name("expire"), self.target, self.scope)
        token = self.observe(self.sample(), wait=wait)["continuation_id"]
        self.now += 600_001
        with self.assertRaisesRegex(ValueError, "WAIT_EXPIRED"):
            self.observe(self.sample(1), token, wait)

    def test_visible_first_read_in_other_chat_cannot_authorize_start(self):
        pending = self.observe(self.sample(1))
        self.assertEqual(pending["status"], "SOURCE_PENDING")
        ticket = pending["continuation_id"]
        self.assertIsNotNone(self.wait.pending_ticket(now_ms=self.now))
        self.assertEqual(self.observe(self.sample(1), ticket)["status"], "SOURCE_PENDING")
        with self.assertRaisesRegex(ValueError, "PREPARE_REQUIRED"):
            self.wait.start_witness()
        with self.assertRaisesRegex(ValueError, "TICKET_MISMATCH"):
            self.observe(self.sample(1))
        digest = hashlib.sha256(pending["display_line"].encode()).hexdigest()
        self.assertEqual(self.observe(self.sample(1, visibleSoloProgressSha256=digest), ticket)["status"], "READY")
        self.assertIsNone(self.wait.pending_ticket(now_ms=self.now))
        verify_candidate_read(*self.wait.start_witness(), self.sample(1))
        with self.assertRaisesRegex(ValueError, "NOT_UNIQUE"):
            verify_candidate_read(*self.wait.start_witness(), self.sample(2))
