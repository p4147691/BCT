"""Durable, same-conversation intake for the packaged solo Loop observer."""
import json
import os
import re
import secrets
import time

from .loop_recipe_contracts import LoopContractError
from .loop_self_dispatch import LoopSelfDispatcher
from .loop_store import LoopStateError
from .solo_start_recovery import TURN, SoloStartRecovery, digest, recovery_message
from .status_views import status_view


def _now():
    return int(time.time() * 1000)


def _line(token):
    return "BCT 단독 루프 접수 " + token


class SoloStartIntake:
    """An owned Work and the native first submission must agree before any send."""

    def __init__(self, store, app_id, app_name):
        if not re.fullmatch(r"asdk_app_[a-f0-9]{32}", app_id or "") or not re.fullmatch(
                r"[\w .-]{1,80}", app_name or ""):
            raise ValueError("SOLO_START_APP_IDENTITY_INVALID")
        self.store = store
        self.app_id = app_id
        self.app_name = app_name
        self.recovery = SoloStartRecovery(store, expected_app_id=app_id, message_version=2)
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS solo_start_intakes (
                work_id TEXT NOT NULL, epoch INTEGER NOT NULL, owner TEXT NOT NULL,
                app_id TEXT NOT NULL, original_sha TEXT NOT NULL, rendered_shas TEXT NOT NULL,
                ack TEXT NOT NULL UNIQUE, accepted_at INTEGER NOT NULL, next_read INTEGER NOT NULL,
                state TEXT NOT NULL, reason TEXT, request_id TEXT, observed_at INTEGER,
                PRIMARY KEY(work_id,epoch))""")

    @classmethod
    def configured(cls, store):
        app_id = os.environ.get("BCT_SOLO_APP_ID")
        name = os.environ.get("BCT_SOLO_APP_NAME")
        if app_id is None and name is None:
            app_id, name = "asdk_app_6ac3a06ea58c819195b90feb131b6da5", "BCT Control"
        return cls(store, app_id, name)

    def instruction(self, text):
        # Only the selected app's official leading link is UI decoration.
        mention = r"^\[\$[^\]\r\n]+\]\(app://" + re.escape(self.app_id) + r"\)\s+"
        return re.sub(mention, "", text.strip(), count=1)

    def hashes(self, text):
        return {digest(text), *(digest(self.app_name + sep + text) for sep in ("", " ", "\n", "\n\n"))}

    def accept(self, work, instruction):
        body = self.instruction(instruction)
        if not 0 < len(body) <= 12000:
            raise LoopContractError("LOOP_PREPARE_INSTRUCTION_REQUIRED")
        sha, token, at = digest(body), secrets.token_hex(16), _now()
        with self.store.transaction() as db:
            if self.store.has_unresolved_unknown_claim(db, work.work_id, work.assignment_epoch):
                raise LoopContractError("SOLO_START_ALREADY_OWNED_OR_UNRESOLVED")
            if db.execute("SELECT 1 FROM loop_recipe_v2_runs WHERE work_id=?", (work.work_id,)).fetchone():
                raise LoopContractError("SOLO_START_ALREADY_OWNED_OR_UNRESOLVED")
            previous = db.execute("SELECT * FROM solo_start_intakes WHERE work_id=? AND epoch=?",
                                  (work.work_id, work.assignment_epoch)).fetchone()
            if previous:
                if (previous["owner"], previous["app_id"], previous["original_sha"]) != (
                        work.owner_principal_id, self.app_id, sha):
                    raise LoopContractError("SOLO_INTAKE_ALREADY_BOUND")
                return {"status": "ALREADY_ACCEPTED", "state": previous["state"],
                        "effects": "NO_SECOND_RESERVATION"}
            db.execute("""INSERT INTO solo_start_intakes
                       (work_id,epoch,owner,app_id,original_sha,rendered_shas,ack,accepted_at,next_read,state)
                       VALUES (?,?,?,?,?,?,?,?,?,'WAITING')""",
                       (work.work_id, work.assignment_epoch, work.owner_principal_id, self.app_id,
                        sha, json.dumps(sorted(self.hashes(body))), token, at, at))
        return {"status": "ACCEPTED", "display_line": _line(token),
                "next_action": "End this first response with display_line as the entire plain-text final answer. "
                               "Core will verify the original submission and that completed reply in the same chat, "
                               "then wake this chat. On that wake pass its continuation_id to prepare_solo."}

    @staticmethod
    def _read(service, target):
        return service.latest(instance_id=target["instance_id"], conversation_key=target["conversation_key"],
                              expected_attachment=tuple(target[k] for k in ("session_id", "tab_id", "window_id")),
                              capture_first_submit=True, verify_solo_progress=True)

    def _original(self, reply, target, row):
        origin = reply.get("soloSubmission") or {}
        if origin.get("appId") != self.app_id or origin.get("sha256") != row["original_sha"]:
            return None
        if reply.get("responseSha256") != digest(_line(row["ack"])) or reply.get("terminal") is not True:
            return None
        at = origin.get("submittedAt")
        if type(at) is not int or not row["accepted_at"] - 600_000 <= at <= row["accepted_at"] + 2000:
            return None
        self.recovery.verified_intake(reply, target, row["original_sha"], at)
        if reply.get("latestUserTextOccurrenceCount") != 1:
            raise LoopContractError("SOLO_START_ORIGINAL_NOT_UNIQUE")
        rendered = reply.get("latestUserSha256")
        if (rendered not in json.loads(row["rendered_shas"])
                or reply.get("responseSourceUserSha256") != rendered):
            raise LoopContractError("SOLO_START_RENDERED_SOURCE_CHANGED")
        # The source keys/counts and the native BOUND capture are checked in
        # addition to both rendered hashes. Never rewrite the transport receipt.
        return dict(reply, latestUserSha256=row["original_sha"], responseSourceUserSha256=row["original_sha"])

    def _update(self, row, state, reason, reply=None):
        reply = reply or {}
        request = reply.get("requestId")
        with self.store.transaction() as db:
            db.execute("""UPDATE solo_start_intakes SET state=?, reason=?, next_read=?,
                          request_id=COALESCE(?,request_id), observed_at=COALESCE(?,observed_at)
                          WHERE work_id=? AND epoch=? AND state='WAITING'""",
                       (state, reason, _now()+3000,
                        request if re.fullmatch(r"delayed-read-[a-f0-9]{24}", str(request)) else None,
                        reply.get("observedAt") if type(reply.get("observedAt")) is int else None,
                        row["work_id"], row["epoch"]))

    def _observe(self, row, snapshot, service, operations, enabled):
        work = self.store.get_work(row["work_id"])
        if (work.owner_principal_id, work.assignment_epoch, self.app_id) != (row["owner"], row["epoch"], row["app_id"]):
            return self._update(row, "HELD", "SOLO_START_WORK_OR_APP_CHANGED")
        reserved = self.recovery.record(work)
        if reserved:
            return self._update(row, "RESERVED", "SOLO_START_EXISTING_RESERVATION")
        if _now() >= row["accepted_at"] + 600_000:
            return self._update(row, "EXPIRED", row["reason"] or "SOLO_START_DEADLINE")
        view = snapshot()
        nodes = status_view(view, "node").get("current_nodes", {})
        if nodes.get("observation", {}).get("state") != "FRESH" or nodes.get("unavailable_instances", 0):
            return self._update(row, "WAITING", "SOLO_START_ROSTER_UNAVAILABLE")
        keys = {n["conversation_uuid"] for n in nodes.get("items", []) if n.get("status") == "CONFIRMED"
                and n.get("source") == "RCC_FRESH" and n.get("conversation_uuid")}
        if len(keys) > 24:
            return self._update(row, "WAITING", "SOLO_START_ROSTER_LIMIT")
        matches = []
        last = None
        reason = "SOLO_START_ORIGINAL_PENDING"
        for key in sorted(keys):
            if not enabled():
                return
            try:
                target = LoopSelfDispatcher.source_observation_attachment(view, key)
                reply = self._read(service, target)
            except (LoopStateError, ValueError, OSError, RuntimeError):
                continue
            origin = reply.get("soloSubmission") or {}
            if origin.get("appId") == self.app_id and origin.get("sha256") == row["original_sha"]:
                last, reason = reply, "SOLO_START_TERMINAL_RECEIPT_PENDING"
                if reply.get("terminal") is True and reply.get("responseSha256") != digest(_line(row["ack"])):
                    reason = "SOLO_START_COMPLETED_REPLY_HASH_MISMATCH"
            try:
                proof = self._original(reply, target, row)
            except LoopContractError as exc:
                self._update(row, "WAITING", str(exc), reply)
                return
            if proof:
                matches.append((target, proof))
        if not matches:
            return self._update(row, "WAITING", reason, last)
        if len(matches) != 1:
            return self._update(row, "HELD", "SOLO_START_AMBIGUOUS_RECEIPT")
        target, first = matches[0]
        if LoopSelfDispatcher.exact_route(snapshot(), target["conversation_key"]) != target:
            return self._update(row, "WAITING", "SOLO_START_DELIVERY_TARGET_CHANGED", first)
        confirm = self._read(service, target)
        second = self._original(confirm, target, row)
        if not second:
            return self._update(row, "WAITING", "SOLO_START_TERMINAL_CHANGED", confirm)
        if not enabled():
            return
        result = self.recovery.dispatch(work, target, row["original_sha"], first["soloSubmission"]["submittedAt"],
                                        first, second, operations)
        self._update(row, "RESERVED", result["status"], second)

    def poll(self, snapshot, service, operations, *, enabled=lambda: True):
        with self.store._readonly() as db:
            rows = db.execute("""SELECT * FROM solo_start_intakes WHERE state='WAITING' AND next_read<=?
                                  ORDER BY next_read LIMIT 2""", (_now(),)).fetchall()
        for row in rows:
            try:
                self._observe(row, snapshot, service, operations, enabled)
            except (LoopContractError, LoopStateError) as exc:
                code = str(exc)
                self._update(row, "WAITING", code if re.fullmatch(r"[A-Z0-9_]{1,80}", code) else "SOLO_START_PROOF_PENDING")
            except Exception as exc:
                self._update(row, "WAITING", "SOLO_START_READ_" + type(exc).__name__)

    def wake_turn(self, row, snapshot, service):
        target = self.recovery.target(row)
        message = recovery_message(row["ticket"], row["message_version"])
        if LoopSelfDispatcher.source_observation_attachment(snapshot(), target["conversation_key"]) != target:
            raise LoopContractError("SOLO_START_DELIVERY_TARGET_CHANGED")
        reply = self._read(service, target)
        key, rendered = reply.get("latestUserTurnKey"), reply.get("latestUserSha256")
        observed = reply.get("observedAt")
        if not (reply.get("type") == "host:result" and reply.get("ok") is True
                and re.fullmatch(r"delayed-read-[0-9a-f]{24}", str(reply.get("requestId")))
                and reply.get("conversationKey") == target["conversation_key"]
                and (reply.get("tabId"), reply.get("windowId")) == (target["tab_id"], target["window_id"])
                and type(observed) is int and max(row["terminal_at"], _now()-15000) <= observed <= _now()+2000
                and type(reply.get("latestUserTextOccurrenceCount")) is int and reply["latestUserTextOccurrenceCount"] == 1
                and TURN.fullmatch(str(key)) and key != row["original_key"]
                and rendered in self.hashes(message)
                and reply.get("generating") is True and reply.get("terminal") is False
                and reply.get("completedLatestUserTurnKey") == ""):
            raise LoopContractError("SOLO_START_WAKE_TURN_PENDING")
        self.recovery.remember_trigger(row, target, key, rendered)
        proof = {"request_id": reply["requestId"], "observed_at": observed,
                 "user_turn_key": key, "user_sha256": rendered, "user_text_count": 1}
        return target, message, key, proof
