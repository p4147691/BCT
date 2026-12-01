"""Operator-armed, local evidence from one exact tab during public solo prepare."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from bct.trace_timing import TRACE_ID


_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_TURN = rf"(?:{_UUID}(?::[0-9]{{1,8}}:(?:user|assistant))?|(?:conversation-turn|fallback-turn|turn)-[0-9]{{1,8}})"
_ATTACHMENT = ("instance_id", "session_id", "window_id", "tab_id")


def _identifier(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def entry_run_suffix(work_id, conversation_key, turn_key, source_sha):
    payload = json.dumps([work_id, conversation_key, turn_key, source_sha])
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def retained_first_submit(response, conversation_key):
    """Supplement an explicitly empty, current DOM read. Never override conflicting evidence."""
    proof = response.get("firstSubmitSource")
    now = response.get("observedAt")
    if (not isinstance(proof, dict) or response.get("ok") is not True
            or response.get("conversationKey") != conversation_key or proof.get("conversationKey") != conversation_key
            or response.get("terminal") is not False or response.get("observationState") not in ("IN_PROGRESS", "EMPTY")
            or response.get("latestUserTurnKey") != "" or response.get("latestUserSha256") != ""
            or response.get("completedLatestUserTurnKey") != ""
            or type(response.get("latestUserTextOccurrenceCount")) is not int or response["latestUserTextOccurrenceCount"] != 0
            or not _identifier(proof.get("turnKey"), rf"{_UUID}:0:user")
            or not _identifier(proof.get("sha256"), r"[a-f0-9]{64}")
            or type(now) is not int or type(proof.get("submittedAt")) is not int
            or not 0 <= now - proof["submittedAt"] < 120000):
        return None
    return {key: proof[key] for key in ("conversationKey", "turnKey", "sha256", "submittedAt")}


def replacement_observation(response, target):
    """Validate a trusted gap marker against the current, exact RCC read."""
    marker = response.get("firstSubmitRecovery")
    if (not isinstance(marker, dict) or response.get("ok") is not True
            or marker.get("conversationKey") != target["conversation_key"]
            or response.get("conversationKey") != target["conversation_key"]
            or type(response.get("tabId")) is not int or response["tabId"] != target["tab_id"]
            or type(response.get("windowId")) is not int or response["windowId"] != target["window_id"]
            or not _identifier(marker.get("observationId"), _UUID)
            or not _identifier(marker.get("sha256"), r"[0-9a-f]{64}")
            or type(marker.get("submittedAt")) is not int or type(response.get("observedAt")) is not int
            or not 0 <= response["observedAt"] - marker["submittedAt"] < 120000
            or response.get("terminal") is not False or response.get("observationState") not in ("IN_PROGRESS", "EMPTY")
            or response.get("completedLatestUserTurnKey") != ""
            or type(response.get("latestUserTextOccurrenceCount")) is not int):
        return None
    turn = marker.get("turnKey")
    if turn == "":
        if (response["latestUserTextOccurrenceCount"] != 0 or response.get("latestUserTurnKey") != ""
                or response.get("latestUserSha256") != ""):
            return None
    elif (not _identifier(turn, rf"{_UUID}:0:user") or response["latestUserTextOccurrenceCount"] != 1
          or response.get("latestUserTurnKey") != turn or response.get("latestUserSha256") != marker["sha256"]):
        return None
    return {key: marker[key] for key in ("observationId", "submittedAt", "sha256", "turnKey")}


def unready_peer_user_hash(response, target):
    """Read a peer's rendered user hash without granting it a start route."""
    if not isinstance(response, dict):
        return None
    sha = response.get("latestUserSha256")
    key = response.get("latestUserTurnKey")
    count = response.get("latestUserTextOccurrenceCount")
    if (response.get("ok") is True and response.get("conversationKey") == target["conversation_key"]
            and type(response.get("windowId")) is int and response["windowId"] == target["window_id"]
            and type(response.get("tabId")) is int and response["tabId"] == target["tab_id"]
            and _identifier(sha, r"[a-f0-9]{64}")
            and _identifier(key, _TURN) and not key.endswith(":assistant")
            and type(count) is int and count >= 1
            and all(field not in response for field in ("firstSubmitRecovery", "firstSubmitSource"))):
        return sha
    return None


class SoloSourceCapture:
    @classmethod
    def armed(cls, state_path, work_id):
        directory = Path(state_path).parent / "solo-prepare-capture"
        try:
            with (directory / "target.json").open("rb") as selector:
                data = selector.read(1025)
            if len(data) > 1024:
                return None
            target = json.loads(data)
            if (not isinstance(target, dict)
                    or not all(_identifier(target.get(k), r"[0-9a-f]{32}") for k in _ATTACHMENT[:2])
                    or not all(type(target.get(k)) is int and target[k] > 0 for k in _ATTACHMENT[2:])
                    or type(target.get("expires_at_unix")) is not int
                    or not 0 < target["expires_at_unix"] - time.time() <= 3600):
                return None
        except (OSError, ValueError):
            return None
        return cls(directory, {k: target[k] for k in _ATTACHMENT}, work_id)

    def __init__(self, directory, target, work_id):
        self.directory = directory
        self.target = target
        self.receipt_id = uuid.uuid4().hex
        self.record = {
            "action": "prepare_solo", "receipt_id": self.receipt_id, "mcp_trace_id": TRACE_ID.get(),
            "started_at_unix_ns": time.time_ns(), "target": target, "read_state": "NOT_VISITED",
            "work_id_sha256": hashlib.sha256(work_id.encode()).hexdigest(),
        }

    def scan_event(self, position, reason):
        # Ordered scan diagnostics must not retain another conversation's text or identity.
        self.record.setdefault("scan_events", []).append({"position": position, "reason": reason})

    def begin_read(self, route):
        if any(route[k] != self.target[k] for k in _ATTACHMENT):
            return False
        if "read_started_at_unix_ns" in self.record:
            # Keep each actual envelope separate from the next read, including failures.
            fields = ("read_started_at_unix_ns", "read_finished_at_unix_ns", "conversation_key", "read_state",
                      "rcc", "invalid_fields", "submitted_hash_matches", "first_submit_hash_matches",
                      "first_submit_proof_state", "read_error", "read_error_type")
            self.record.setdefault("prior_reads", []).append({k: self.record.pop(k) for k in fields if k in self.record})
        self.record.update(conversation_key=route["conversation_key"], read_state="NO_REPLY",
                           read_started_at_unix_ns=time.time_ns())
        return True

    def read_failed(self, exc):
        self.record.update(read_finished_at_unix_ns=time.time_ns(), read_error_type=type(exc).__name__)
        if str(exc) in {
            "RCC_TRANSPORT_NOT_STARTED", "RCC_TRANSPORT_UNKNOWN_AFTER_DISPATCH",
            "RCC_INSTANCE_UNAVAILABLE", "RCC_PIPE_SERVER_IDENTITY_UNAVAILABLE",
            "RCC_PIPE_SERVER_REJECTED", "RCC_PIPE_UNAVAILABLE", "RCC_PIPE_CLOSED_AFTER_DISPATCH",
            "RCC_RESPONSE_TIMEOUT_AFTER_DISPATCH", "RCC_INSTANCE_RESPONSE_MISMATCH",
            "RCC_STATE_INSTANCE_MISMATCH", "DELAYED_TARGET_NOT_EXACT",
        }:
            self.record["read_error"] = str(exc)

    def received(self, response, submitted_hashes):
        # Only host:result envelopes have passed the transport's request ID check.
        self.record["read_finished_at_unix_ns"] = time.time_ns()
        if not response:
            self.record["read_state"] = "NO_ENVELOPE"
            return
        self.record["read_state"] = "RETURNED"
        values = {}
        invalid = []
        for key, pattern in (
            ("requestId", r"delayed-read-[0-9a-f]{24}"), ("conversationKey", _UUID),
            ("latestUserTurnKey", _TURN), ("completedLatestUserTurnKey", _TURN),
            ("responseTurnKey", _TURN), ("latestUserSha256", r"[0-9a-f]{64}"),
        ):
            if key not in response:
                continue
            value = response[key]
            if value is None or value == "" or _identifier(value, pattern):
                values[key] = value
            else:
                invalid.append(key)
        for key, kind in (("ok", bool), ("tabId", int), ("windowId", int), ("observedAt", int),
                          ("latestUserTextOccurrenceCount", int), ("terminal", bool)):
            if key in response:
                if response[key] is None or type(response[key]) is kind:
                    values[key] = response[key]
                else:
                    invalid.append(key)
        for key, allowed in (("observationState", ("EMPTY", "IN_PROGRESS", "TERMINAL", "NOT_APPLIED", "UNKNOWN")),
                             ("firstSubmitObservation", ("UNARMED", "ARMED", "PROVISIONAL", "AWAITING_REPLACEMENT", "KEY_OBSERVED", "BOUND", "RELEASED"))):
            if key in response:
                if response[key] is None or response[key] in allowed:
                    values[key] = response[key]
                else:
                    invalid.append(key)
        if "error" in response:
            error = response["error"]
            if error is None or error in (
                "READ_LATEST_ASSISTANT_IDENTITY_INVALID", "READ_LATEST_ASSISTANT_IDENTITY_MISMATCH",
                "READ_LATEST_ASSISTANT_CONVERSATION_MISMATCH", "READ_LATEST_ASSISTANT_TOO_LARGE",
                "READ_LATEST_ASSISTANT_UNAVAILABLE", "READ_LATEST_ASSISTANT_FAILED",
            ):
                values["error"] = error
            else:
                invalid.append("error")
        if "firstSubmitRecovery" in response:
            marker = replacement_observation(response, {**self.target, "conversation_key": self.record.get("conversation_key")})
            if marker:
                values["firstSubmitRecovery"] = marker
            else:
                invalid.append("firstSubmitRecovery")
        self.record.update(rcc=values, invalid_fields=invalid, submitted_sha256=sorted(submitted_hashes))
        proof = retained_first_submit(response, self.record.get("conversation_key"))
        self.record["first_submit_proof_state"] = "ABSENT"
        if "firstSubmitSource" in response:
            self.record["first_submit_proof_state"] = "ACCEPTED" if proof else "REJECTED"
        if proof:
            self.record["rcc"]["firstSubmitSource"] = proof
            self.record["first_submit_hash_matches"] = proof["sha256"] in submitted_hashes
        observed = values.get("latestUserSha256")
        if observed:
            self.record["submitted_hash_matches"] = observed in submitted_hashes

    def finish(self, outcome):
        self.record.update(outcome=outcome, finished_at_unix_ns=time.time_ns())
        path = self.directory / f"{self.receipt_id}.json"
        temporary = path.with_suffix(".tmp")
        try:
            with temporary.open("x", encoding="utf-8") as output:
                json.dump(self.record, output, indent=2, allow_nan=False)
            temporary.replace(path)
        except OSError:
            return {"state": "WRITE_FAILED"}
        return {"state": "RECORDED", "receipt_id": self.receipt_id}
