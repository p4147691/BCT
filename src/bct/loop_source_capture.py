"""Body-free local evidence for solo source discovery and first-plan input."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from bct.integrations.rcc import RelayEffectUnknown, RelayUnavailable, observation_error_code
from bct.loop_solo_origin import peer_access_denied, retained_first_submit
from bct.trace_timing import TRACE_ID


_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_TURN = rf"(?:{_UUID}(?::[0-9]{{1,8}}:(?:user|assistant))?|(?:conversation-turn|fallback-turn|turn)-[0-9]{{1,8}})"
_ATTACHMENT = ("instance_id", "session_id", "window_id", "tab_id")
_LATEST_READ_ERRORS = (
    "READ_LATEST_ASSISTANT_IDENTITY_INVALID", "READ_LATEST_ASSISTANT_IDENTITY_MISMATCH",
    "READ_LATEST_ASSISTANT_CONVERSATION_MISMATCH", "READ_LATEST_ASSISTANT_TOO_LARGE",
    "READ_LATEST_ASSISTANT_UNAVAILABLE", "READ_LATEST_ASSISTANT_FAILED",
    "READ_LATEST_ASSISTANT_PANE_UNVERIFIED", "READ_LATEST_ASSISTANT_PANE_CHANGED",
)
_CANDIDATE_ERRORS = (
    "LOOP_NODE_OBSERVATION_STALE", "LOOP_NODE_NOT_EXACT_IDLE", "LOOP_RCC_TARGET_NOT_UNIQUE",
    "LOOP_RCC_ATTACHMENT_MISMATCH", "LOOP_RCC_ID_INVALID", "LOOP_RCC_TAB_INVALID",
    "DELAYED_TARGET_NOT_EXACT", "DELAYED_TARGET_SESSION_MISMATCH", "DELAYED_TARGET_TAB_MISMATCH",
    "DELAYED_TARGET_WINDOW_MISMATCH", "RCC_TARGET_REFERENCE_STATE_INVALID",
    "RCC_TARGET_REFERENCE_STATE_UNAVAILABLE", "RCC_PAGE_ACCESS_DENIED", "RCC_READ_NO_ENVELOPE",
    *_LATEST_READ_ERRORS,
)


def _identifier(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _write_receipt(directory, record):
    receipt_id = record["receipt_id"]
    path = directory / f"{receipt_id}.json"
    temporary = path.with_suffix(".tmp")
    try:
        directory.mkdir(exist_ok=True)
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(record, output, indent=2, allow_nan=False)
        temporary.replace(path)
    except OSError:
        return {"state": "WRITE_FAILED"}
    return {"state": "RECORDED", "receipt_id": receipt_id}


def record_solo_start_missing(state_path, missing_fields):
    record = {"action": "start_solo", "receipt_id": uuid.uuid4().hex, "mcp_trace_id": TRACE_ID.get(),
              "observed_at_unix_ns": time.time_ns(), "missing_fields": missing_fields}
    receipt = _write_receipt(Path(state_path).parent / "solo-start-input", record)
    return {**receipt, "missing_fields": missing_fields}


def record_completion_rejection(state_path, action, turn, reason, issues):
    record = {"action": action, "receipt_id": uuid.uuid4().hex, "mcp_trace_id": TRACE_ID.get(),
              "observed_at_unix_ns": time.time_ns(), "turn": turn if type(turn) is int else None,
              "reason": reason, "issues": issues}
    receipt = _write_receipt(Path(state_path).parent / "solo-completion-review", record)
    return {**receipt, "issues": issues}


def entry_run_suffix(work_id, conversation_key, turn_key, source_sha):
    payload = json.dumps([work_id, conversation_key, turn_key, source_sha])
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def first_reply_segments_time(reply, target, turn_key, user_sha):
    """Anchor an ongoing multi-segment response to one visible first user turn."""
    if (reply.get("ok") is True and reply.get("terminal") is False and reply.get("observationState") == "IN_PROGRESS"
            and reply.get("completedLatestUserTurnKey") == "" and reply.get("conversationKey") == target["conversation_key"]
            and type(reply.get("tabId")) is int and reply["tabId"] == target["tab_id"]
            and type(reply.get("windowId")) is int and reply["windowId"] == target["window_id"]
            and _identifier(turn_key, _UUID + r":0:user") and _identifier(user_sha, r"[a-f0-9]{64}")
            and reply.get("latestUserTurnKey") == reply.get("responseSourceUserTurnKey") == turn_key
            and reply.get("latestUserSha256") == reply.get("responseSourceUserSha256") == user_sha
            and all(type(reply.get(name)) is int and reply[name] == 1 for name in (
                "latestUserTextOccurrenceCount", "responseSourceUserTextOccurrenceCount"))
            and type(reply.get("responseTurnCount")) is int and reply["responseTurnCount"] > 1
            and _identifier(reply.get("responseTurnKey"), _UUID) and _identifier(reply.get("responseSha256"), r"[a-f0-9]{64}")
            and type(reply.get("observedAt")) is int and reply["observedAt"] > 0):
        return reply["observedAt"]
    return None


def empty_first_reply_segments(context):
    """Legacy Watch: exact ongoing user wrapper, with no assistant body yet.

    No historical timestamp/segment marker is invented. Only an empty baseline
    bound to the first user unit of the same UUID wrapper is eligible.
    """
    key = context.get("baseline_key")
    return (context.get("execution_path") == "LOOP"
            and context.get("source_proof_kind") == "RCC_PREARM_USER_TURN"
            and not context.get("source_send_operation_id")
            and context.get("baseline_generating") is True
            and context.get("baseline_sha") == ""
            and type(context.get("baseline_count")) is int and context["baseline_count"] > 1
            and _identifier(key, _UUID)
            and context.get("source_user_turn_key") == key + ":0:user"
            and _identifier(context.get("source_user_sha256"), r"[a-f0-9]{64}")
            and _identifier(context.get("watched_session_id"), r"[a-f0-9]{32}")
            and all(type(context.get(k)) is int and context[k] > 0 for k in
                    ("watched_tab_id", "watched_window_id")))


def terminal_after_empty_segments(reply, context):
    """Fresh exact-attachment read, same first user and wrapper, nonempty reply."""
    key = context["baseline_key"]
    sha = context["source_user_sha256"]
    return (empty_first_reply_segments(context)
            and reply.get("ok") is True
            and reply.get("observationState") == "TERMINAL"
            and reply.get("terminal") is True and reply.get("inputReady") is True
            and reply.get("generating") is False
            and reply.get("responseTurnKey") == reply.get("completedLatestUserTurnKey") == key
            and reply.get("latestUserTurnKey") == reply.get("responseSourceUserTurnKey") == key + ":0:user"
            and reply.get("latestUserSha256") == reply.get("responseSourceUserSha256") == sha
            and all(type(reply.get(k)) is int and reply[k] == 1 for k in
                    ("latestUserTextOccurrenceCount", "responseSourceUserTextOccurrenceCount"))
            and type(reply.get("responseTurnCount")) is int
            and 0 < reply["responseTurnCount"] < context["baseline_count"]
            and type(reply.get("observedAt")) is int and reply["observedAt"] > 0
            and _identifier(reply.get("responseSha256"), r"[a-f0-9]{64}")
            and isinstance(reply.get("responseText"), str) and bool(reply["responseText"].strip()))


def terminal_after_segments(reply, count, baseline_sha, observed_at):
    """Only called on the same attachment after rechecking both source keys, hashes and counts."""
    return (0 < reply["responseTurnCount"] <= count and reply.get("observationState") == "TERMINAL"
            and type(reply.get("observedAt")) is int and reply["observedAt"] > observed_at
            and _identifier(reply.get("responseTurnKey"), _UUID) and _identifier(reply.get("responseSha256"), r"[a-f0-9]{64}")
            and reply["responseSha256"] != baseline_sha)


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
    result = {key: marker[key] for key in ("observationId", "submittedAt", "sha256", "turnKey")}
    if "priorTurnKey" in marker:
        prior = marker["priorTurnKey"]
        if not _identifier(prior, rf"{_UUID}:0:user") or (turn and turn != prior):
            return None
        result["priorTurnKey"] = prior
    return result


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

    def candidate_read_error(self, position, error):
        """Keep one fixed error code from the actual candidate read, without peer identifiers."""
        if (isinstance(error, Exception) and str(error) == "RCC_TARGET_REFERENCE_STATE_UNAVAILABLE"
                and isinstance(error.__cause__, (RelayUnavailable, RelayEffectUnknown))):
            error = error.__cause__
        reason = str(error)
        code = observation_error_code(reason)
        if code is None:
            if reason in _CANDIDATE_ERRORS:
                code = reason
            elif isinstance(error, (RelayUnavailable, RelayEffectUnknown)):
                code = "RCC_TRANSPORT_ERROR"
            else:
                code = "RCC_READ_ERROR_UNCLASSIFIED"
        self.record.setdefault("candidate_read_errors", []).append({
            "position": position, "code": code, "observed_at_unix_ns": time.time_ns(),
        })

    def candidate_reply(self, position, reply, expected_key):
        if not reply:
            return
        if not isinstance(reply, dict):
            self.candidate_read_error(position, "RCC_READ_ERROR_UNCLASSIFIED")
            return
        if reply.get("ok") is not True:
            error = reply.get("error")
            if peer_access_denied(reply):
                error = "RCC_PAGE_ACCESS_DENIED"
            elif error not in _LATEST_READ_ERRORS:
                error = "RCC_READ_ERROR_UNCLASSIFIED"
            self.candidate_read_error(position, error)
        elif reply.get("conversationKey") != expected_key:
            self.candidate_read_error(position, "READ_LATEST_ASSISTANT_CONVERSATION_MISMATCH")

    def roster_read(self, phase, roster, unavailable, decision, view_error=None):
        """Record this call's projection, including a failed lookup before any tab was read."""
        observation = roster.get("observation") or {}
        state = observation.get("state")
        failures = {}
        for row in unavailable:
            probe = row.get("state")
            error = row.get("error")
            if probe not in ("OPEN", "UNKNOWN", "UNAVAILABLE", "PROBE_TIMEOUT", "PROBE_ERROR"):
                probe = "OTHER"
            if error not in ("PROBE_IN_PROGRESS", "PROBE_DEFERRED", "TimeoutError", "RelayUnavailable",
                             "RelayEffectUnknown", "ValueError", "OSError"):
                error = "OTHER" if error else "UNREPORTED"
            key = (probe, error, row.get("cached") is True, observation_error_code(row.get("error_code")) or "")
            failures[key] = failures.get(key, 0) + 1
        entry = {"phase": phase, "observed_at_unix_ns": time.time_ns(), "decision": decision,
                 "observation_state": state if state in ("FRESH", "UNAVAILABLE", "NOT_OBSERVED", "STALE") else None,
                 "errors": [{"state": s, "error": e, "cached": cached, "code": code or None, "count": count}
                            for (s, e, cached, code), count in sorted(failures.items())]}
        for name, source in (("reported_instance_count", observation), ("fresh_instance_count", observation),
                             ("unavailable_instances", roster)):
            value = source.get(name)
            entry[name] = value if type(value) is int and value >= 0 else None
        if view_error:
            entry["view_error"] = view_error if view_error in (
                "CURRENT_NODES_UNAVAILABLE", "MONITOR_SNAPSHOT_UNAVAILABLE", "STATUS_PROVIDER_ERROR",
                "LOOP_FRESH_STATUS_REQUIRED") else "OTHER"
        self.record.setdefault("roster_reads", []).append(entry)
        return entry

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
        code = observation_error_code(str(exc))
        if code or str(exc) == "DELAYED_TARGET_NOT_EXACT":
            self.record["read_error"] = code or "DELAYED_TARGET_NOT_EXACT"

    def received(self, response, submitted_hashes):
        # Only host:result envelopes have passed the transport's request ID check.
        self.record["read_finished_at_unix_ns"] = time.time_ns()
        if not response:
            self.record["read_state"] = "NO_ENVELOPE"
            return
        self.record["read_state"] = "RETURNED"
        values = {}
        invalid = []
        source_fields = ()
        count_fields = ()
        if self.record["action"] == "start_solo_source_confirmation":
            source_fields = (("responseSourceUserTurnKey", _TURN), ("responseSourceUserSha256", r"[0-9a-f]{64}"),
                             ("visibleSoloProgressSha256", r"[0-9a-f]{64}"))
            count_fields = (("responseSourceUserTextOccurrenceCount", int),)
        for key, pattern in (
            ("requestId", r"delayed-read-[0-9a-f]{24}"), ("conversationKey", _UUID),
            ("latestUserTurnKey", _TURN), ("completedLatestUserTurnKey", _TURN),
            ("responseTurnKey", _TURN), ("latestUserSha256", r"[0-9a-f]{64}"), *source_fields,
        ):
            if key not in response:
                continue
            value = response[key]
            if value is None or value == "" or _identifier(value, pattern):
                values[key] = value
            else:
                invalid.append(key)
        for key, kind in (("ok", bool), ("tabId", int), ("windowId", int), ("observedAt", int),
                          ("latestUserTextOccurrenceCount", int), ("terminal", bool), *count_fields):
            if key in response:
                if response[key] is None or type(response[key]) is kind:
                    values[key] = response[key]
                else:
                    invalid.append(key)
        for key, allowed in (("observationState", ("EMPTY", "IN_PROGRESS", "TERMINAL", "NOT_APPLIED", "UNKNOWN")),
                             ("firstSubmitReleaseReason", ("EXPIRED", "ROUTE_CHANGED", "TERMINAL", "TERMINAL_TURN_STATE",
                               "TERMINAL_REPLY_ACTION", "PENDING_LIMIT",
                               "EXTRA_USER_NODE", "TURN_CONTINUITY_CHANGED", "TEXT_UNAVAILABLE", "HASH_CONFLICT",
                               "CONVERSATION_PANE_UNVERIFIED", "CONVERSATION_PANE_CHANGED",
                               "HASH_UNAVAILABLE", "UNSEEN_USER_REMOVED", "SECOND_SUBMIT", "PAGE_HIDDEN")),
                             ("firstSubmitObservation", ("UNARMED", "ARMED", "PROVISIONAL", "AWAITING_REPLACEMENT", "KEY_OBSERVED", "BOUND", "RELEASED"))):
            if key in response:
                if response[key] is None or response[key] in allowed:
                    values[key] = response[key]
                else:
                    invalid.append(key)
        if "error" in response:
            error = response["error"]
            if error is None or error in _LATEST_READ_ERRORS:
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
        return _write_receipt(self.directory, self.record)
