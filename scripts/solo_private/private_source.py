"""Read-only first-source checks for the one explicitly selected private test app."""
import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

from bct.send_delayed_message import _rcc_submitted_text_sha256


APP_ID = "asdk_app_6b0f45f1dee881919a62599bb9c441e5"
APP_NAME = "BCT Solo Plan Isolated"
APP_MENTION = f"[$bct-solo-plan-isolated](app://{APP_ID})"
TURN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:0:user")


def canonical_arguments(arguments, scope, reservation):
    if not (
        scope["app_id"] == reservation["app_id"] == APP_ID
        and scope["app"] == reservation["app_name"] == APP_NAME
        and scope["state_request_id"] == reservation["fresh_rcc_state_id"]
        and scope["tab_id"] == reservation["tab_id"]
        and scope["window_id"] == reservation["window_id"]
        and scope["source_sha"] == reservation["source_sha256"]
        and reservation["ordinary_chat"] is True
        and reservation["private_chip_and_draft_verified"] is True
        and type(reservation["user_turns_pre_submit"]) is int and reservation["user_turns_pre_submit"] == 0
    ):
        raise ValueError("PRIVATE_SOURCE_RESERVATION_MISMATCH")
    instruction = arguments.get("instruction_text")
    if not isinstance(instruction, str) or not instruction.strip():
        return arguments, "NOT_PROVIDED"
    if _rcc_submitted_text_sha256(instruction) == scope["source_sha"]:
        return arguments, "PLAIN"
    if instruction.startswith(APP_MENTION):
        tail = instruction[len(APP_MENTION):]
        if tail[:1] in (" ", "\t", "\r", "\n"):
            body = tail.lstrip(" \t\r\n")
            if _rcc_submitted_text_sha256(body) == scope["source_sha"]:
                return {**arguments, "instruction_text": body}, "VERIFIED_PRIVATE_APP_MENTION"
    raise ValueError("PRIVATE_SOURCE_CALLER_TEXT_MISMATCH")


@dataclass(frozen=True)
class BoundTurn:
    conversation: str
    tab: int
    window: int
    source_sha: str
    reserved_at_ms: int

    def observation(self, reply):
        if not (
            reply.get("type") == "host:result" and reply.get("ok") is True
            and re.fullmatch(r"delayed-read-[0-9a-f]{24}", str(reply.get("requestId")))
            and reply.get("conversationKey") == self.conversation
            and type(reply.get("tabId")) is int and reply["tabId"] == self.tab
            and type(reply.get("windowId")) is int and reply["windowId"] == self.window
            and type(reply.get("observedAt")) is int
        ):
            raise ValueError("PRIVATE_SOURCE_ATTACHMENT_UNVERIFIED")
        if reply["observedAt"] < self.reserved_at_ms:
            raise ValueError("PRIVATE_SOURCE_PREDATES_RESERVATION")
        count = reply.get("latestUserTextOccurrenceCount")
        key = reply.get("latestUserTurnKey")
        sha = reply.get("latestUserSha256")
        if type(count) is not int or count < 0:
            raise ValueError("PRIVATE_SOURCE_COUNT_UNVERIFIED")
        if count == 0:
            related = ("firstSubmitSource", "firstSubmitRecovery", "responseSourceUserTurnKey",
                       "responseSourceUserSha256", "responseSourceUserTextOccurrenceCount")
            if key != "" or sha != "" or any(reply.get(field) for field in related):
                raise ValueError("PRIVATE_SOURCE_GAP_CONFLICT")
            if reply.get("firstSubmitObservation") != "UNARMED":
                raise ValueError("PRIVATE_SOURCE_GAP_STATE_UNVERIFIED")
            if not self.is_active(reply):
                raise ValueError("PRIVATE_SOURCE_RESPONSE_ACTIVITY_UNVERIFIED")
            return "PENDING", ""
        if count != 1:
            raise ValueError("PRIVATE_SOURCE_NOT_UNIQUE")
        if not TURN.fullmatch(str(key)):
            raise ValueError("PRIVATE_SOURCE_TURN_KEY_INVALID")
        if sha != self.source_sha:
            raise ValueError("PRIVATE_SOURCE_RENDERED_HASH_MISMATCH")
        association = (reply.get("responseSourceUserTurnKey"), reply.get("responseSourceUserSha256"),
                       reply.get("responseSourceUserTextOccurrenceCount"))
        if any(association) and not (association[:2] == (key, sha) and type(association[2]) is int and association[2] == 1):
            raise ValueError("PRIVATE_SOURCE_REPLY_ASSOCIATION_MISMATCH")
        if reply.get("terminal") is True:
            completed = reply.get("completedLatestUserTurnKey")
            if not (reply.get("generating") is False and reply.get("observationState") == "TERMINAL"
                    and completed == reply.get("responseTurnKey") and completed == key.partition(":")[0]
                    and association[:2] == (key, sha) and type(association[2]) is int and association[2] == 1):
                raise ValueError("PRIVATE_SOURCE_TERMINAL_ASSOCIATION_UNVERIFIED")
            return "SOURCE_CONFIRMED_AFTER_RESPONSE", key
        if not self.is_active(reply):
            raise ValueError("PRIVATE_SOURCE_RESPONSE_ACTIVITY_UNVERIFIED")
        return "VISIBLE", key

    @staticmethod
    def is_active(reply):
        return (reply.get("terminal") is False and reply.get("generating") is True
                and reply.get("observationState") in {"EMPTY", "IN_PROGRESS"}
                and reply.get("completedLatestUserTurnKey") == "")

    def read_key(self, reply):
        state, key = self.observation(reply)
        if state == "SOURCE_CONFIRMED_AFTER_RESPONSE":
            raise ValueError("PRIVATE_SOURCE_ALREADY_TERMINAL")
        return key or None


def verify_candidate_read(target, expected_key, earliest_ms, reply):
    if target.read_key(reply) != expected_key or reply["observedAt"] < earliest_ms:
        raise ValueError("PRIVATE_SOURCE_CHANGED_BEFORE_CORE_READ")

# A pending read can span several MCP calls and a private worker restart. The
# ticket never sends a message. Only the normal Core handler can create a plan.
class SourceWait:
    lifetime_ms = 600_000

    def __init__(self, path, target, scope):
        self.path = path
        self.target = target
        binding = [scope["state_request_id"], scope["app_id"], scope["instance_id"], scope["session_id"],
                   target.tab, target.window, target.conversation, target.source_sha, target.reserved_at_ms]
        self.binding = hashlib.sha256(json.dumps(binding).encode()).hexdigest()

    def _open(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS source_wait (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), binding TEXT NOT NULL, ticket TEXT NOT NULL,
            marker TEXT NOT NULL, opened INTEGER NOT NULL, state TEXT NOT NULL, issued INTEGER NOT NULL DEFAULT 0,
            turn_key TEXT NOT NULL DEFAULT '', observed INTEGER NOT NULL DEFAULT -1)""")
        db.execute("CREATE TABLE IF NOT EXISTS source_reads (request_id TEXT PRIMARY KEY)")
        db.execute("BEGIN IMMEDIATE")
        return db

    @staticmethod
    def _pending(row):
        return {"status": "SOURCE_PENDING", "continuation_id": row["ticket"], "display_line": row["marker"],
                "next_action": "Show display_line once as its own assistant progress line in this conversation. "
                               "Continue this same response by calling bct_loop_recipe prepare_solo with the "
                               "same work_id and instruction_text and the returned continuation_id. "
                               "The app will check the original message again. No new user message is needed."}

    def observe(self, reply, ticket="", *, now_ms=None):
        now = int(time.time() * 1000) if now_ms is None else now_ms
        with closing(self._open()) as db, db:
            row = db.execute("SELECT * FROM source_wait").fetchone()
            if row is None:
                if ticket:
                    raise ValueError("PRIVATE_SOURCE_TICKET_MISMATCH")
                db.execute("INSERT INTO source_wait VALUES (1,?,?,?,?,?,0,'',-1)",
                           (self.binding, secrets.token_urlsafe(24), "BCT 시작 확인 " + secrets.token_hex(16),
                            now, "NEW"))
                row = db.execute("SELECT * FROM source_wait").fetchone()
            if row["binding"] != self.binding:
                raise ValueError("PRIVATE_SOURCE_RESERVATION_CHANGED")
            if (ticket or row["issued"]) and not secrets.compare_digest(ticket, row["ticket"]):
                raise ValueError("PRIVATE_SOURCE_TICKET_MISMATCH")
            state, key = row["state"], row["turn_key"]
            if state.startswith("PRIVATE_"):
                raise ValueError(state)
            try:
                if now < row["opened"] or now - row["opened"] >= self.lifetime_ms:
                    raise ValueError("PRIVATE_SOURCE_WAIT_EXPIRED")
                observed, key = self.target.observation(reply)
                if not row["opened"] - 5000 <= reply["observedAt"] <= now + 5000:
                    raise ValueError("PRIVATE_SOURCE_TIMESTAMP_OUT_OF_RANGE")
                if (reply["observedAt"] < row["observed"] or db.execute(
                        "SELECT 1 FROM source_reads WHERE request_id=?", (reply["requestId"],)).fetchone()):
                    raise ValueError("PRIVATE_SOURCE_STALE_OBSERVATION")
                if key and row["turn_key"] and key != row["turn_key"]:
                    raise ValueError("PRIVATE_SOURCE_CHANGED_BEFORE_CORE_READ")
                if observed == "VISIBLE":
                    # The caller's chat is not a trusted field of the stdio request.
                    # A token returned to another conversation cannot make this line
                    # appear after the reserved user turn in the selected pane.
                    if state != "READY":
                        marker = reply.get("visibleSoloProgressSha256")
                        expected = _rcc_submitted_text_sha256(row["marker"])
                        if marker and marker != expected:
                            raise ValueError("PRIVATE_SOURCE_PROGRESS_MISMATCH")
                        observed = "READY" if marker == expected else "PENDING"
                    else:
                        observed = "READY"
                db.execute("INSERT INTO source_reads VALUES (?)", (reply["requestId"],))
                db.execute("UPDATE source_wait SET state=?,turn_key=?,observed=?,issued=?",
                           (observed, key or row["turn_key"], reply["observedAt"], row["issued"] or observed != "READY"))
            except ValueError as error:
                db.execute("UPDATE source_wait SET state=?", (str(error),))
                db.commit()
                raise
            if observed == "PENDING":
                return self._pending(row)
            if observed == "SOURCE_CONFIRMED_AFTER_RESPONSE":
                # A closed response proves the source identity only. If the same
                # tool conversation continues, require a later active read of
                # that specific first turn and the assistant's visible marker.
                return {"status": observed, "source_turn_key": key, "plan_saved": False,
                        "continuation_id": row["ticket"], "display_line": row["marker"],
                        "next_action": "The last observed response ended. If you are still continuing the original "
                                       "request here, show display_line as assistant progress and call prepare_solo "
                                       "with the same work_id, instruction_text and continuation_id for a fresh read."}
            return {"status": observed, "source_turn_key": key, "observed_at": reply["observedAt"]}

    def pending_ticket(self, *, now_ms=None):
        if not self.path.exists():
            return None
        now = int(time.time() * 1000) if now_ms is None else now_ms
        with closing(self._open()) as db, db:
            row = db.execute("SELECT * FROM source_wait").fetchone()
            if not row or row["binding"] != self.binding or row["state"] != "PENDING":
                return None
            if not row["opened"] <= now < row["opened"] + self.lifetime_ms:
                db.execute("UPDATE source_wait SET state='PRIVATE_SOURCE_WAIT_EXPIRED'")
                return None
            return row["ticket"]

    def start_witness(self):
        with closing(self._open()) as db, db:
            row = db.execute("SELECT * FROM source_wait").fetchone()
            if not row or row["binding"] != self.binding or row["state"] != "READY":
                raise ValueError("PRIVATE_SOURCE_PREPARE_REQUIRED")
            return self.target, row["turn_key"], row["observed"]
