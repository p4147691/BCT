"""Short-lived proof that the calling chat received this particular solo prepare."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import secrets
import threading
import time

from bct.loop_recipe_contracts import LoopContractError


_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_LIFETIME_MS = 120_000
_HOST_DENIED = "Cannot access contents of the page. Extension manifest must request permission to access the respective host."


def peer_access_denied(reply):
    return (isinstance(reply, dict) and reply.get("type") == "host:result"
            and reply.get("ok") is False and reply.get("error") == _HOST_DENIED
            and re.fullmatch(r"delayed-read-[0-9a-f]{24}", str(reply.get("requestId"))) is not None)


@dataclass(frozen=True)
class SoloOrigin:
    work_identity: tuple
    target: dict
    turn_key: str
    source_sha: str
    line: str
    issued_ms: int
    deadline: float

    def witnessed(self, target, reply):
        """Wait only for missing UI. Contradictory source, completion or attachment fails closed."""
        if time.monotonic() >= self.deadline:
            raise LoopContractError("LOOP_SOLO_ORIGIN_EXPIRED")
        if (target != self.target or not isinstance(reply, dict) or reply.get("ok") is not True
                or reply.get("type") != "host:result"
                or not re.fullmatch(r"delayed-read-[0-9a-f]{24}", str(reply.get("requestId")))
                or reply.get("conversationKey") != target["conversation_key"]
                or type(reply.get("tabId")) is not int or reply["tabId"] != target["tab_id"]
                or type(reply.get("windowId")) is not int or reply["windowId"] != target["window_id"]
                or type(reply.get("observedAt")) is not int
                or not self.issued_ms <= reply["observedAt"] < self.issued_ms + _LIFETIME_MS
                or reply.get("terminal") is not False or reply.get("completedLatestUserTurnKey") != ""
                or reply.get("observationState") not in {"EMPTY", "IN_PROGRESS"}):
            raise LoopContractError("LOOP_SOLO_ORIGIN_CHANGED")
        count = reply.get("latestUserTextOccurrenceCount")
        if type(count) is int and count == 0 and reply.get("latestUserTurnKey") == "" and reply.get("latestUserSha256") == "":
            return False
        if (type(count) is not int or count != 1 or reply.get("latestUserTurnKey") != self.turn_key
                or reply.get("latestUserSha256") != self.source_sha):
            raise LoopContractError("LOOP_SOLO_ORIGIN_CHANGED")
        # The marker must be in the ongoing assistant output on this exact
        # user turn; tool arguments, the user bubble and other pages do not count.
        response_count = reply.get("responseSourceUserTextOccurrenceCount")
        return (reply["observationState"] == "IN_PROGRESS"
                and reply.get("responseSourceUserTurnKey") == self.turn_key
                and reply.get("responseSourceUserSha256") == self.source_sha
                and type(response_count) is int and response_count == 1
                and re.fullmatch(_UUID, str(reply.get("responseTurnKey"))) is not None
                and reply.get("visibleSoloProgressSha256") == hashlib.sha256(self.line.encode()).hexdigest())


class SoloOrigins:
    """Per-server pending challenges, bound to a Work assignment and an exact source."""

    def __init__(self):
        self._pending = {}
        self._lock = threading.Lock()

    def issue(self, work, target, turn_key, source_sha):
        if not re.fullmatch(_UUID + r":0:user", turn_key):
            raise LoopContractError("LOOP_START_SOURCE_COMPETITOR_UNVERIFIED")
        now = time.monotonic()
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if v.deadline > now}
            if len(self._pending) >= 128:
                raise LoopContractError("LOOP_SOLO_ORIGIN_CAPACITY")
            handle = "loop-origin-" + secrets.token_hex(16)
            origin = SoloOrigin((work.work_id, work.owner_principal_id, work.assignment_epoch),
                                dict(target), turn_key, source_sha, "BCT 시작 확인 " + secrets.token_hex(16),
                                time.time_ns() // 1_000_000, now + _LIFETIME_MS / 1000)
            self._pending[handle] = origin
        return {"status": "SOURCE_CONFIRMATION_REQUIRED", "effects": "NONE_READ_ONLY",
                "entry_context_id": handle, "display_line": origin.line,
                "next_action": "Display display_line verbatim as a separate visible assistant progress line in "
                               "this same response. Then call start_solo with this entry_context_id, the original "
                               "instruction_text and the first plan. Do not send any browser message, ask the user "
                               "to echo the line, or call prepare_solo again."}

    def get(self, work, handle):
        with self._lock:
            origin = self._pending.get(handle)
            if not origin or origin.work_identity != (work.work_id, work.owner_principal_id, work.assignment_epoch):
                raise LoopContractError("LOOP_SOLO_ORIGIN_UNKNOWN")
            if time.monotonic() >= origin.deadline:
                del self._pending[handle]
                raise LoopContractError("LOOP_SOLO_ORIGIN_EXPIRED")
            return origin
