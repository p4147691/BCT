"""Same-Loop procedural observations available to the original-request review."""
import json
import re

from bct.loop_recipe_contracts import LoopContractError
from bct.send_delayed_message import _rcc_submitted_text_sha256


class RequestReviewError(LoopContractError):
    def __init__(self, reason, issues):
        super().__init__(reason)
        self.issues = issues


def issue(index, field, problem):
    return {"item_index": index, "field": field, "problem": problem}


def record_watch_receipts(store, turn, receipts):
    """One producer per Watch. A repeated or stale read cannot replace its first proof."""
    with store.transaction() as db:
        db.execute("""UPDATE delayed_send_watches SET
            context_json=json_set(context_json,'$.solo_procedure_receipts',json(?))
            WHERE task_id=? AND generation=1 AND source_send_receipt=?
              AND conversation_key=? AND state='WATCHING'
              AND json_type(context_json,'$.solo_procedure_receipts') IS NULL
              AND EXISTS (SELECT 1 FROM operations op WHERE op.operation_id=? AND op.capability='browser'
                  AND op.work_id=json_extract(context_json,'$.work_id')
                  AND op.principal_id=json_extract(context_json,'$.principal_id')
                  AND op.assignment_epoch=json_extract(context_json,'$.assignment_epoch')
                  AND op.state='FINISHED' AND op.outcome='APPLIED')""",
            (json.dumps(receipts), turn["watch_id"], turn["watch_operation_id"], turn["conversation_key"],
             turn["send_operation_id"] or turn["watch_operation_id"]))


def startup_receipts(resumed):
    """Called after both terminal reads, the applied startup send and its first Watch match."""
    return {
        resumed["confirmed_read"]: {
            "kind": "initial_response", "first_read_id": resumed["terminal_read"],
            "user_turn_key": resumed["original_key"], "response_sha256": resumed["response_sha"],
            "observed_at_ms": resumed["terminal_at"],
        },
        resumed["operation_id"]: {
            "kind": "startup_wake", "user_turn_key": resumed["trigger_key"],
            "source_sha256": resumed["wake_sha"],
        },
    }


def record_received_wake(store, turn, watch, observed):
    """The Watch reader already matched the response source and the applied send receipt."""
    ctx = watch["context"]
    read_id = observed.get("requestId")
    user_key = observed.get("latestUserTurnKey")
    stamp = observed.get("observedAt")
    if (observed.get("type") != "host:result"
            or not re.fullmatch(r"delayed-read-[a-f0-9]{24}", str(read_id))
            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}:0:user", str(user_key))
            or type(stamp) is not int or stamp <= 0
            or observed.get("conversationKey") != turn["conversation_key"]
            or (observed.get("tabId"), observed.get("windowId")) != (ctx["watched_tab_id"], ctx["watched_window_id"])
            or any(type(observed.get(k)) is not int or observed[k] != 1 for k in
                   ("latestUserTextOccurrenceCount", "responseSourceUserTextOccurrenceCount"))):
        return
    record_watch_receipts(store, turn, {turn["send_operation_id"]: {
        "kind": "turn_wake", "read_id": read_id, "user_turn_key": user_key,
        "source_sha256": observed["latestUserSha256"], "observed_at_ms": stamp,
    }})


def available_receipts(db, objective, turn):
    if not turn or not objective["solo"]:
        return {}
    result = {}
    for row in db.execute("""SELECT t.turn, t.watch_id, t.response_turn_key, t.response_sha256, w.context_json
            FROM loop_recipe_turns t
            JOIN delayed_send_watches w ON w.task_id=t.watch_id AND w.generation=1
                AND w.source_send_receipt=t.watch_operation_id AND w.conversation_key=t.conversation_key
            WHERE t.loop_id=? AND t.turn<=? AND t.actor='MANAGER' AND t.conversation_key=?
              AND (json_type(w.context_json,'$.solo_procedure_receipts')='object'
                   OR (t.turn=1 AND t.state='OBSERVED' AND w.state='LOOP_OBSERVED'))
            ORDER BY t.turn""", (objective["loop_id"], turn["turn"], objective["manager_conversation_key"])):
        ctx = json.loads(row["context_json"])
        if (ctx.get("work_id"), ctx.get("principal_id"), ctx.get("assignment_epoch")) != (
                objective["work_id"], objective["owner_principal_id"], objective["assignment_epoch"]):
            continue
        receipts = ctx.get("solo_procedure_receipts", {})
        if (not receipts and row["turn"] == 1 and row["response_turn_key"] and row["response_sha256"]
                and ctx.get("source_proof_kind") == "RCC_PREARM_USER_TURN" and ctx.get("source_user_turn_key")
                and ctx.get("source_user_sha256") == _rcc_submitted_text_sha256(objective["instruction_text"])):
            receipts = {row["watch_id"]: {"kind": "initial_response", "user_turn_key": ctx["source_user_turn_key"],
                                          "response_turn_key": row["response_turn_key"], "response_sha256": row["response_sha256"]}}
        for ref, evidence in receipts.items():
            result[ref] = {**evidence, "turn": row["turn"]}
    return result
