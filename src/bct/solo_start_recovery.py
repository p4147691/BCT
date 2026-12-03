"""One independently owned wake before a solo Loop has a first plan or Watch."""
import hmac
import json
import re
import secrets
import time

from bct.core.models import Principal
from bct.node_recovery import NodeRecoveryLedger
from bct.loop_recipe_contracts import LoopContractError
from bct.loop_self_dispatch import LoopSelfDispatcher
from bct.send_delayed_message import _rcc_submitted_text_sha256 as digest


TURN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:0:user")
TARGET_FIELDS = ("instance_id", "session_id", "tab_id", "window_id", "conversation_key")


def recovery_message(ticket, version=1):
    app = "처음 선택한 앱에서 작업 정보를 확인하고" if version == 2 else "비공개 앱에서 프로젝트 정보를 읽고"
    return (
        f"BCT 시작 복구 알림 · 복구번호 {ticket}\n"
        f"이 대화의 첫 사용자 요청을 이어가 주세요. {app} "
        "prepare_solo에 첫 사용자 요청 원문과 이 알림의 복구번호(continuation_id)를 전달해 주세요. "
        "안내에 따라 첫 계획과 Watch를 저장하고 1턴 작업과 다음 지시를 기록해 주세요."
    )


class SoloStartRecovery:
    """Has no public tool. Only a trusted intake/observer can reserve a delivery."""

    def __init__(self, store, *, expected_app_id=None, message_version=1):
        self.store = store
        self.expected_app_id = expected_app_id
        self.message_version = message_version
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS solo_start_wakes (
                work_id TEXT NOT NULL, owner TEXT NOT NULL, epoch INTEGER NOT NULL,
                target TEXT NOT NULL, original_key TEXT NOT NULL, original_sha TEXT NOT NULL,
                terminal_read TEXT NOT NULL, confirmed_read TEXT NOT NULL,
                terminal_at INTEGER NOT NULL, response_sha TEXT NOT NULL,
                operation_id TEXT NOT NULL UNIQUE, ticket TEXT NOT NULL, wake_sha TEXT NOT NULL,
                trigger_key TEXT, expires INTEGER NOT NULL,
                PRIMARY KEY (work_id, epoch))""")
            if "app_intake" not in {r[1] for r in db.execute("PRAGMA table_info(solo_start_wakes)")}:
                db.execute("ALTER TABLE solo_start_wakes ADD COLUMN app_intake TEXT")
            if "trigger_rendered_sha" not in {r[1] for r in db.execute("PRAGMA table_info(solo_start_wakes)")}:
                db.execute("ALTER TABLE solo_start_wakes ADD COLUMN trigger_rendered_sha TEXT")
            if "message_version" not in {r[1] for r in db.execute("PRAGMA table_info(solo_start_wakes)")}:
                db.execute("ALTER TABLE solo_start_wakes ADD COLUMN message_version INTEGER NOT NULL DEFAULT 1")

    def record(self, work):
        with self.store._readonly() as db:
            row = db.execute("SELECT * FROM solo_start_wakes WHERE work_id=? AND epoch=? AND owner=?",
                             (work.work_id, work.assignment_epoch, work.owner_principal_id)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def target(row):
        return json.loads(row["target"])

    @staticmethod
    def origin(row):
        origin = {"turnKey": row["original_key"], "sha256": row["original_sha"]}
        if row.get("app_intake"):
            intake = json.loads(row["app_intake"])
            origin.update(captureId=intake["captureId"], appId=intake["appId"])
        return origin

    def verified_intake(self, reply, target, sha, submitted):
        if self.expected_app_id is None:
            return None
        record = reply.get("soloSubmission") or {}
        status = record.get("status", "PROJECTION_MISSING")
        if status != "BOUND":
            code = status if isinstance(status,str) and re.fullmatch(r"[A-Z0-9_]{1,64}",status) else "INVALID_STATUS"
            raise LoopContractError("SOLO_WAKE_INTAKE_" + code)
        if not re.fullmatch(r"[a-f0-9]{32}", str(record.get("captureId"))) or record.get("schema") != 1:
            raise LoopContractError("SOLO_WAKE_INTAKE_RECEIPT_INVALID")
        for field, expected, code in (
            ("appId", self.expected_app_id, "APP_CHANGED"), ("sha256", sha, "ORIGINAL_HASH_MISMATCH"),
            ("turnKey", reply.get("latestUserTurnKey"), "ORIGINAL_KEY_CHANGED"),
            ("conversationKey", target["conversation_key"], "CONVERSATION_CHANGED"),
            ("tabId",target["tab_id"],"TAB_CHANGED"), ("windowId",target["window_id"],"WINDOW_CHANGED"),
        ):
            if record.get(field) != expected:
                raise LoopContractError("SOLO_WAKE_INTAKE_" + code)
        at = record.get("submittedAt")
        if type(at) is not int or not submitted <= at <= reply["observedAt"]:
            raise LoopContractError("SOLO_WAKE_INTAKE_SUBMIT_TIME_INVALID")
        return {k:record[k] for k in ("captureId","appId","sha256","turnKey","submittedAt","conversationKey","tabId","windowId")}

    @staticmethod
    def _terminal(reply, target, sha, submitted, now):
        key = reply.get("latestUserTurnKey")
        count = reply.get("latestUserTextOccurrenceCount")
        response_count = reply.get("responseSourceUserTextOccurrenceCount")
        stamp = reply.get("observedAt")
        if not (reply.get("type") == "host:result" and reply.get("ok") is True
                and re.fullmatch(r"delayed-read-[0-9a-f]{24}", str(reply.get("requestId")))
                and reply.get("conversationKey") == target["conversation_key"]
                and type(reply.get("tabId")) is int and reply["tabId"] == target["tab_id"]
                and type(reply.get("windowId")) is int and reply["windowId"] == target["window_id"]
                and type(stamp) is int and max(submitted, now-15_000) <= stamp <= now+2_000
                and reply.get("observationState") == "TERMINAL" and reply.get("terminal") is True
                and reply.get("inputReady") is True and reply.get("generating") is False
                and type(count) is int and count == 1 and TURN.fullmatch(str(key))
                and reply.get("latestUserSha256") == sha
                and reply.get("responseSourceUserTurnKey") == key and reply.get("responseSourceUserSha256") == sha
                and type(response_count) is int and response_count == 1
                and key.partition(":")[0] == reply.get("completedLatestUserTurnKey") == reply.get("responseTurnKey")
                and re.fullmatch(r"[0-9a-f]{64}", str(reply.get("responseSha256")))
                and type(reply.get("responseLength")) is int and reply["responseLength"] > 0):
            raise LoopContractError("SOLO_START_TERMINAL_UNVERIFIED")
        return key, reply["responseSha256"]

    def observe_before_first_watch(self, work, target, original_sha, submitted, snapshot, read, operations):
        """One scheduler tick. The acceptance client only supplies the bound intake and RCC transport."""
        if self.record(work):
            return None
        now = int(time.time() * 1000)
        if type(submitted) is not int or not submitted <= now < submitted + 600_000:
            raise LoopContractError("SOLO_START_RESERVATION_EXPIRED")
        route = LoopSelfDispatcher.source_observation_attachment(snapshot(), target["conversation_key"])
        if route != target:
            raise LoopContractError("SOLO_START_DELIVERY_TARGET_CHANGED")
        first = read(target)
        if not first.get("ok"):
            return None
        count = first.get("latestUserTextOccurrenceCount")
        if type(count) is int and count > 1:
            raise LoopContractError("PRIVATE_SOURCE_NOT_UNIQUE")
        if count == 1 and first.get("latestUserSha256") and first["latestUserSha256"] != original_sha:
            raise LoopContractError("PRIVATE_SOURCE_RENDERED_HASH_MISMATCH")
        if not (first.get("terminal") is True and count == 1 and first.get("inputReady") is True):
            return None
        if LoopSelfDispatcher.exact_route(snapshot(), target["conversation_key"]) != target:
            raise LoopContractError("SOLO_START_DELIVERY_TARGET_CHANGED")
        second = read(target)
        delivery = self.dispatch(work, target, original_sha, submitted, first, second, operations)
        return {**delivery, "original_read": first["requestId"], "confirmed_read": second["requestId"],
                "original_key": first["latestUserTurnKey"]}

    def dispatch(self, work, target, original_sha, submitted, first, confirm, operations, *, now_ms=None):
        now = int(time.time()*1000) if now_ms is None else now_ms
        if not (type(submitted) is int and submitted <= now < submitted + 600_000
                and re.fullmatch(r"[0-9a-f]{64}", original_sha)):
            raise LoopContractError("SOLO_START_RESERVATION_EXPIRED")
        target = {field:target[field] for field in TARGET_FIELDS}
        key, response_sha = self._terminal(first, target, original_sha, submitted, now)
        if (self._terminal(confirm, target, original_sha, submitted, now) != (key,response_sha)
                or first["requestId"] == confirm["requestId"] or first["observedAt"] > confirm["observedAt"]):
            raise LoopContractError("SOLO_START_TERMINAL_CHANGED")
        intake = self.verified_intake(first, target, original_sha, submitted)
        if self.verified_intake(confirm, target, original_sha, submitted) != intake:
            raise LoopContractError("SOLO_WAKE_INTAKE_RECEIPT_CHANGED")
        NodeRecoveryLedger(self.store).assert_send_allowed(work_id=work.work_id, conversation_key=target["conversation_key"])
        op = "loop-send-" + secrets.token_hex(16)
        ticket = secrets.token_hex(16)
        text = recovery_message(ticket, self.message_version)
        with self.store.transaction() as db:
            existing = db.execute("SELECT operation_id FROM solo_start_wakes WHERE work_id=? AND epoch=?",
                                  (work.work_id,work.assignment_epoch)).fetchone()
            if existing:
                return {"status":"ALREADY_RESERVED","operation_id":existing[0]}
            owned = db.execute("SELECT owner_principal_id,assignment_epoch,state FROM works WHERE work_id=?",
                               (work.work_id,)).fetchone()
            if not owned or tuple(owned)!=(work.owner_principal_id,work.assignment_epoch,"ACTIVE"):
                raise LoopContractError("SOLO_START_WORK_CHANGED")
            if (db.execute("SELECT 1 FROM loop_recipe_v2_runs WHERE work_id=?", (work.work_id,)).fetchone()
                    or db.execute("SELECT 1 FROM delayed_send_watches WHERE json_extract(context_json,'$.work_id')=? AND conversation_key=?",
                                  (work.work_id,target["conversation_key"])).fetchone()
                    or self.store.has_unresolved_unknown_claim(db,work.work_id,work.assignment_epoch)):
                raise LoopContractError("SOLO_START_ALREADY_OWNED_OR_UNRESOLVED")
            db.execute("""INSERT INTO solo_start_wakes
                       (work_id,owner,epoch,target,original_key,original_sha,terminal_read,confirmed_read,
                        terminal_at,response_sha,operation_id,ticket,wake_sha,expires,app_intake,message_version)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (work.work_id,work.owner_principal_id,work.assignment_epoch,json.dumps(target,sort_keys=True),
                        key,original_sha,first["requestId"],confirm["requestId"],confirm["observedAt"],response_sha,
                        op,ticket,digest(text),submitted+600_000,json.dumps(intake) if intake else None,self.message_version))
        # The reservation survives a crash before or after dispatch. A second
        # observer only reconciles the exact Operation and never clicks again.
        receipt = operations.run(principal=Principal(work.owner_principal_id,"solo-start-recovery",frozenset({"browser"})),
            work_id=work.work_id, operation_id=op, capability="browser",
            arguments={"command":"send-message",**target,"text":text}, expected_assignment_epoch=work.assignment_epoch,
            require_clear_unknown_claims=True)
        return {"status":receipt.outcome.value if receipt.outcome else receipt.state.value,"operation_id":op,"error":receipt.error}

    def applied(self, work):
        row = self.record(work)
        if not row:
            return None
        with self.store._readonly() as db:
            receipt = db.execute("""SELECT state,outcome,evidence_json FROM operations
                WHERE operation_id=? AND work_id=? AND principal_id=? AND assignment_epoch=? AND capability='browser'""",
                (row["operation_id"], work.work_id, work.owner_principal_id, work.assignment_epoch)).fetchone()
        if not receipt or (receipt["state"], receipt["outcome"]) != ("FINISHED", "APPLIED"):
            raise LoopContractError("SOLO_START_DISPATCH_UNCONFIRMED")
        ev = json.loads(receipt["evidence_json"])
        target = self.target(row)
        if (ev.get("command") != "send-to-tab"
                or ev.get("host_request_id") != row["operation_id"] or ev.get("host_state") != "SUBMITTED"
                or ev.get("source_message_sha256") != row["wake_sha"]
                or ev.get("instance_id") != target["instance_id"] or ev.get("conversation_key") != target["conversation_key"]):
            raise LoopContractError("SOLO_START_DISPATCH_UNCONFIRMED")
        return row

    def for_instruction(self, work, instruction):
        row = self.applied(work)
        if row and digest(instruction) != row["original_sha"]:
            raise LoopContractError("SOLO_START_ORIGINAL_INSTRUCTION_REQUIRED")
        return row

    def remember_trigger(self, row, target, turn_key, rendered_sha=None):
        if (self.target(row) != {k:target[k] for k in TARGET_FIELDS} or not TURN.fullmatch(str(turn_key))
                or turn_key == row["original_key"]):
            raise LoopContractError("SOLO_START_WAKE_TURN_UNVERIFIED")
        with self.store.transaction() as db:
            rendered_sha = rendered_sha or row["wake_sha"]
            if db.execute("""UPDATE solo_start_wakes SET trigger_key=?, trigger_rendered_sha=? WHERE operation_id=?
                          AND (trigger_key IS NULL OR trigger_key=?)
                          AND (trigger_rendered_sha IS NULL OR trigger_rendered_sha=?)""",
                          (turn_key,rendered_sha,row["operation_id"],turn_key,rendered_sha)).rowcount != 1:
                raise LoopContractError("SOLO_START_WAKE_TURN_CHANGED")

    def origin_for_send(self, operation_id, extra, text, instance_id, first_watch=None):
        work = self.store.get_work(extra["workId"])
        row = self.record(work)
        if not row or (not first_watch and operation_id != row["operation_id"]):
            return None
        target = self.target(row)
        if instance_id != target["instance_id"]:
            raise LoopContractError("SOLO_START_DELIVERY_TARGET_CHANGED")
        if (extra.get("sessionId"),extra.get("tabId"),extra.get("windowId"),extra.get("conversationKey")) != (
                target["session_id"],target["tab_id"],target["window_id"],target["conversation_key"]):
            raise LoopContractError("SOLO_START_DELIVERY_TARGET_CHANGED")
        if first_watch:
            self.applied(work)
            if not self.watch_matches(row, first_watch):
                raise LoopContractError("SOLO_START_WATCH_SOURCE_CHANGED")
        elif digest(text) != row["wake_sha"] or int(time.time()*1000) >= row["expires"]:
            raise LoopContractError("SOLO_START_DELIVERY_CHANGED")
        return self.origin(row)

    def watch_matches(self, row, ctx):
        target = self.target(row)
        return bool(row["trigger_key"] and ctx.get("source_proof_kind")=="RCC_PREARM_USER_TURN"
                    and ctx.get("work_id")==row["work_id"] and ctx.get("assignment_epoch")==row["epoch"]
                    and ctx.get("source_user_turn_key")==row["trigger_key"]
                    and ctx.get("source_user_sha256")==(row.get("trigger_rendered_sha") or row["wake_sha"])
                    and all(ctx.get("watched_"+k)==target[k] for k in ("session_id","tab_id","window_id"))
                    and ctx.get("instance_id")==target["instance_id"] and ctx.get("conversation_key")==target["conversation_key"])

    @staticmethod
    def check_ticket(row, supplied):
        if not isinstance(supplied,str) or not supplied.isascii() or not hmac.compare_digest(row["ticket"],supplied):
            raise LoopContractError("SOLO_START_WAKE_TICKET_REQUIRED")
