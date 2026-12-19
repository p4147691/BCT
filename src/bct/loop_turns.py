"""Durable Manager turns for the public LOOP, driven by the existing Watch service."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time

from bct.core.models import OperationState, Outcome, PreconditionError, Principal
from bct.loop_recipe_contracts import LoopContractError
from bct.loop_evidence import (FILE_CONDITION_FIELDS, FILE_CONDITION_GUIDANCE, FILE_RUN_GUIDANCE,
                               file_pins, is_file_test_kind, receipt_matches)
from bct.loop_recipe_ledger import LoopRecipeLedger
from bct.loop_store import LoopStateError
from bct.loop_review_receipts import (
    RequestReviewError, available_receipts, issue, record_received_wake, record_watch_receipts,
    startup_receipts,
)
from bct.node_recovery import NodeRecoveryLedger, observe_node
from bct.project_outcome_contract import (candidate_test_receipt, normalize_contract,
                                          project_completion_is_current, project_row, save_project_contract)
from bct.send_delayed_message import (
    _rcc_submitted_text_sha256, loop_observed_send_binding, loop_observed_send_matches,
)
from bct.status_views import status_view


_ID = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
_UNCONFIRMED_SEND = "RCC_HOST_OUTCOME_UNVERIFIED:UNKNOWN:RELAY_EXACT_USER_TURN_NOT_CONFIRMED"

_SOLO_OBSERVATION_SECONDS = 3600
EVIDENCE_PLAN_PROTOCOL = "evidence-v1"
REQUEST_REVIEW_PROTOCOL = "evidence-v2"
_REQUEST_REVIEW_GUIDANCE = (
    "Before planning, reconcile objective.instruction_text, prior decision, outstanding findings and receipts. "
    "Before each decision compare the original request with the actual work and receipts. "
    "Set turn_decision.request_review to a list covering the original text in order. Split separate "
    "requests into separate entries. Each entry has source (exact excerpt, or use prior_index, 1-based "
    "in previous_turn.decision.request_review), state (verified, pending or "
    "unverified), finding (what the evidence shows), and requirements (matching test condition IDs). "
    "For a first reply, startup notice or later wake, link the exact matching keys from status.procedure_receipts "
    "in that entry's procedure_refs list. An exact prior_index can reuse its saved procedure_refs. "
    "A procedure-only entry uses requirements: [] and procedure_refs. "
    "For an entry covering both a procedure and a deliverable, link both. Compare the original reply before "
    "calling it an acknowledgment. A wake receipt proves arrival only. For completion every entry must be "
    "verified with a matching link and each deliverable must have its passing test. Correct any reporting "
    "gaps with existing evidence in the same turn. For autonomous continuation, reference either a newly "
    "proven original requirement or a novel, scoped observation and a changed next action. "
    "A repeated pass, an unrelated pass, or refreshed wording does not prove progress."
)

_PLAN_FIELDS = ("remaining", "steps", "verification", "reason")
_EXECUTION_PLAN_FIELDS = ("target", "inputs", "deliverables", "dependencies", "blockers")
_REVIEW_FIELDS = ("delivered", "verification", "unfinished")
_STAGE_FIELDS = ("goal", "work", "deliverable", "acceptance")
_PLAN_GUIDANCE = (
    "Review the original request, overall completion conditions, previous result and receipts. "
    "Before the first execution step, save a roadmap for the whole deliverable as stages: "
    "each has id, goal, work, deliverable, acceptance and depends_on (earlier stage IDs). "
    "Set active_stage_id to the stage this turn advances. Keep the same plan_id and stage IDs "
    "across turns, revising the saved plan as evidence changes. A stage can take multiple turns. "
    "Alongside remaining, steps, verification and reason, save target, inputs (paths, tools or receipts), "
    "deliverables, dependencies and blockers (write 'none' when absent). "
    "Choose ordered work that can advance the deliverable now. "
    "In action='decide', put turn_review inside turn_decision. Record delivered, verification and unfinished, "
    "including why and what to do next. "
    "If waiting on an external result, use wait with a meaningful delay; use blocked when no work can advance. "
    "Judge completion against the requested output and quality evidence, independently of turn or test counts."
)



def _text(value, limit=12000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise LoopContractError("LOOP_TEXT_REQUIRED_OR_TOO_LONG")
    return value.strip()


def _plan_roadmap(plan):
    stages = plan.get("stages")
    active = plan.get("active_stage_id")
    if not isinstance(stages, list) or not 1 <= len(stages) <= 24:
        raise LoopContractError("LOOP_PLAN_STAGES_REQUIRED")
    saved = []
    seen = set()
    for stage in stages:
        stage_id = stage.get("id") if isinstance(stage, dict) else None
        if not isinstance(stage_id, str) or not _ID.fullmatch(stage_id) or stage_id in seen:
            raise LoopContractError("LOOP_PLAN_STAGE_ID_INVALID")
        dependencies = stage.get("depends_on")
        if (not isinstance(dependencies, list) or
                any(not isinstance(item, str) or item not in seen for item in dependencies) or
                len(set(dependencies)) != len(dependencies)):
            raise LoopContractError("LOOP_PLAN_STAGE_DEPENDENCY_INVALID")
        saved.append({"id": stage_id, "depends_on": dependencies,
                      **{key: _text(stage.get(key), 2000) for key in _STAGE_FIELDS}})
        seen.add(stage_id)
    if not isinstance(active, str) or active not in seen:
        raise LoopContractError("LOOP_PLAN_ACTIVE_STAGE_INVALID")
    return {"stages": saved, "active_stage_id": active}


def _uses_evidence_plan(conditions):
    return bool(conditions) and all(
        isinstance(condition, dict) and condition.get("planning_protocol") in (EVIDENCE_PLAN_PROTOCOL, REQUEST_REVIEW_PROTOCOL)
        for condition in conditions.values()
    )


def _requires_request_review(conditions):
    return any(isinstance(c, dict) and c.get("planning_protocol") == REQUEST_REVIEW_PROTOCOL
               for c in conditions.values())


def _review_original_request(items, original, conditions, route, prior, procedure_receipts=None):
    procedure_receipts = procedure_receipts or {}
    invalid = "LOOP_ORIGINAL_REQUEST_REVIEW_REQUIRED"
    coverage = "LOOP_ORIGINAL_REQUEST_COVERAGE_INCOMPLETE"
    if not isinstance(items, list) or not 1 <= len(items) <= 128:
        raise RequestReviewError(invalid, [issue(None, "request_review", "nonempty_list_required")])
    remaining = " ".join(original.split())
    reviewed = []
    linked = set()
    prior_boundaries = set()
    position = 0
    for entry in prior:
        end = position + len("".join(entry["source"].split()))
        if entry["state"] != "verified":
            prior_boundaries.update((position, end))
        position = end
    position = 0
    boundaries = {0}
    gaps = []
    for ordinal, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise RequestReviewError(invalid, [issue(ordinal, "request_review", "object_required")])
        source = item.get("source")
        prior_refs = []
        if "prior_index" in item:
            index = item["prior_index"]
            if source is not None or type(index) is not int or not 1 <= index <= len(prior):
                raise RequestReviewError(invalid, [issue(ordinal, "prior_index", "invalid")])
            source = prior[index - 1]["source"]
            prior_refs = prior[index - 1].get("procedure_refs", [])
        if not isinstance(source, str) or not source.strip() or len(source) > 12000:
            raise RequestReviewError(invalid, [issue(ordinal, "source", "valid_excerpt_required")])
        excerpt = " ".join(_text(source).split())
        if not remaining.startswith(excerpt):
            raise RequestReviewError(coverage, [issue(ordinal, "source", "out_of_order_or_unmatched")])
        remaining = remaining[len(excerpt):].lstrip()
        position += len("".join(excerpt.split()))
        boundaries.add(position)
        state = item.get("state")
        keys = item.get("requirements")
        if state not in ("verified", "pending", "unverified"):
            raise RequestReviewError(invalid, [issue(ordinal, "state", "invalid")])
        if (not isinstance(keys, list) or any(not isinstance(k, str) or k not in conditions for k in keys)
                or len(keys) != len(set(keys))):
            raise RequestReviewError(invalid, [issue(ordinal, "requirements", "valid_condition_ids_required")])
        refs = item.get("procedure_refs", prior_refs)
        if (not isinstance(refs, list) or len(refs) > 32
                or any(not isinstance(ref, str) or ref not in procedure_receipts for ref in refs)
                or len(refs) != len(set(refs))):
            raise RequestReviewError(invalid, [issue(ordinal, "procedure_refs", "unbound_or_invalid_reference")])
        if route == "complete":
            if state != "verified":
                gaps.append(issue(ordinal, "state", "verified_required"))
            if not keys and not refs:
                gaps.append({**issue(ordinal, "requirements", "evidence_link_missing"),
                             "alternative_field": "procedure_refs"})
        finding = item.get("finding")
        if not isinstance(finding, str) or not finding.strip() or len(finding) > 2000:
            raise RequestReviewError(invalid, [issue(ordinal, "finding", "nonempty_finding_required")])
        reviewed.append({"source": excerpt, "state": state, "requirements": keys,
                         "finding": finding.strip(), **({"procedure_refs": refs} if refs else {})})
        linked.update(keys)
    if gaps:
        raise RequestReviewError("LOOP_ORIGINAL_REQUEST_GAPS_REMAIN", gaps)
    if remaining or not prior_boundaries <= boundaries:
        problem = "unreviewed_remainder" if remaining else "prior_entry_boundary_missing"
        raise RequestReviewError(coverage, [issue(len(items) + 1 if remaining else None, "source", problem)])
    if route == "complete" and linked != conditions.keys():
        raise RequestReviewError(coverage, [issue(n, "completion_conditions", "no_review_link")
                                            for n, k in enumerate(conditions, 1) if k not in linked])
    return reviewed


def _solo_observation_key(operation, evidence, conditions, roots):
    """Keep substantive, scope-bound evidence; ignore receipt IDs and timing."""
    capability = operation["capability"]
    if capability == "read":
        path, digest = evidence.get("path"), evidence.get("sha256")
        if isinstance(path, str) and path and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            normalize = lambda value: os.path.normcase(os.path.normpath(value))
            observed = normalize(path)
            keys = frozenset(key for key, condition in conditions.items()
                if isinstance(condition, dict) and
                any(normalize(os.path.join(root, leaf)) == observed
                    for root in roots for leaf in condition.get("source_files", {})))
            if keys:
                return keys, ("file", observed, digest)
    if (capability == "test" and evidence.get("status") == "FAIL"
            and type(evidence.get("returncode")) is int and evidence["returncode"] != 0):
        bound = {**evidence, "status": "PASS", "returncode": 0}
        keys = tuple(sorted(key for key, condition in conditions.items() if receipt_matches(condition, bound)))
        if keys:
            return frozenset(keys), ("pinned-test-failure", keys, evidence["returncode"])
    return None


def _solo_progress_delta(prior, fresh_passes, observations, conditions, pending_in_stage, next_instruction):
    previous_requirements = set()
    previous_observations = set()
    for record in prior:
        basis = record.get("solo_progress_basis") or {}
        previous_requirements.update(basis.get("requirements", ()))
        previous_observations.update(basis.get("observations", ()))
    requirements = sorted(
        key for key, condition in conditions.items() if key not in previous_requirements
        and any(receipt_matches(condition, evidence) for evidence in fresh_passes)
    )
    still_pending = pending_in_stage - previous_requirements - set(requirements)
    current_observations = {
        hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
        for outcome_ids, key in observations if outcome_ids & still_pending
    }
    last = next((row for row in prior if row.get("route") in {"continue", "wait"}), {})
    normalize = lambda text: " ".join(text.casefold().split())
    changed_instruction = normalize(next_instruction) != normalize(last.get("next_instruction") or "")
    return {"requirements": requirements,
            "observations": sorted(current_observations - previous_observations) if changed_instruction else []}


def _plan_refs(value, *, required=True):
    if (not isinstance(value, list) or len(value) > 32 or (required and not value)
            or any(not isinstance(ref, str) or not _ID.fullmatch(ref) for ref in value)
            or len(set(value)) != len(value)):
        raise LoopContractError("LOOP_PLAN_EVIDENCE_REFS_INVALID")
    return value


def _evidence_plan(value, conditions):
    roadmap = _plan_roadmap(value)
    covered = set()
    for raw, stage in zip(value["stages"], roadmap["stages"]):
        keys = raw.get("requirements")
        if (not isinstance(keys, list) or not keys
                or any(not isinstance(key, str) or key not in conditions for key in keys)
                or len(set(keys)) != len(keys)):
            raise LoopContractError("LOOP_PLAN_STAGE_REQUIREMENTS_INVALID")
        stage["requirements"] = keys
        covered.update(keys)
    if covered != conditions.keys():
        raise LoopContractError("LOOP_PLAN_REQUIREMENTS_INCOMPLETE")
    proof = value.get("stage_evidence", {})
    ids = {stage["id"] for stage in roadmap["stages"]}
    if not isinstance(proof, dict) or not proof.keys() <= ids:
        raise LoopContractError("LOOP_PLAN_STAGE_EVIDENCE_INVALID")
    for stage in roadmap["stages"]:
        if ((stage["id"] == roadmap["active_stage_id"] or stage["id"] in proof)
                and not set(stage["depends_on"]) <= proof.keys()):
            raise LoopContractError("LOOP_PLAN_PREREQUISITE_EVIDENCE_REQUIRED")
    roadmap["stage_evidence"] = {key: _plan_refs(refs) for key, refs in proof.items()}
    roadmap["protocol"] = next(iter(conditions.values()))["planning_protocol"]
    if "revision" in value:
        revision = value["revision"]
        if not isinstance(revision, dict):
            raise LoopContractError("LOOP_PLAN_REVISION_EVIDENCE_REQUIRED")
        roadmap["revision"] = {
            "observed": _text(revision.get("observed"), 2000),
            "next_action": _text(revision.get("next_action"), 2000),
            "operation_refs": _plan_refs(revision.get("operation_refs", []), required=False),
            "response_turn_key": _text(revision["response_turn_key"], 256)
            if revision.get("response_turn_key") else "",
        }
    return roadmap


class LoopTurns:
    def __init__(self, store, *, initialize=False):
        self.store = store
        if initialize:
            LoopRecipeLedger(store)

    def start(self, *, work, loop_id, task_id, context, overall_plan, conditions,
              replace_observed_first_watch=False, solo=False, initial_plan=None, project_contract=None):
        if type(solo) is not bool or (solo and context[3]) or (not solo and not context[3]):
            raise LoopContractError("LOOP_SOLO_TOPOLOGY_INVALID")
        if not _ID.fullmatch(loop_id) or not _ID.fullmatch(task_id):
            raise LoopContractError("LOOP_RUN_IDENTITY_REQUIRED")
        overall_plan, conditions_json = self.validate_plan(overall_plan, conditions)
        project_contract = normalize_contract(work, project_contract, conditions, solo, initial_plan is not None)
        if initial_plan is not None:
            if not solo or not _uses_evidence_plan(conditions):
                raise LoopContractError("LOOP_INITIAL_PLAN_REQUIRES_SOLO_EVIDENCE")
            initial_plan = self.normalize_initial_plan(initial_plan, conditions)
        now = time.time()
        with self.store.transaction() as db:
            self._check_owner(db, {"work_id": work.work_id,
                                   "owner_principal_id": work.owner_principal_id,
                                   "assignment_epoch": work.assignment_epoch})
            run = db.execute("SELECT * FROM loop_recipe_v2_runs WHERE loop_id=?", (loop_id,)).fetchone()
            if run:
                saved = self._objective(db, loop_id)
                actual = (saved["task_id"], saved["overall_plan"], saved["conditions_json"],
                          saved["assignment_epoch"], saved["owner_principal_id"])
                if (bool(saved["solo"]) != solo or run["work_id"] != work.work_id or tuple(saved[key] for key in (
                        "instruction_text", "direction_text", "manager_conversation_key",
                        "supervisor_conversation_key", "network_project_id",
                )) != context or actual != (
                        task_id, overall_plan, conditions_json, work.assignment_epoch,
                        work.owner_principal_id)):
                    raise LoopContractError("LOOP_RUN_ID_CONFLICT")
            else:
                if replace_observed_first_watch:
                    self._supersede_observed_first_watch(db, work, context[2], now)
                if db.execute("""SELECT 1 FROM loop_recipe_objectives o
                        JOIN loop_recipe_v2_contexts c USING(loop_id)
                        JOIN loop_recipe_v2_runs r USING(loop_id)
                        WHERE (c.manager_conversation_key=? AND r.state NOT IN ('COMPLETED','SUPERSEDED'))
                           OR c.network_project_id=? OR o.task_id=?""",
                              (context[2], context[4], task_id)).fetchone():
                    raise LoopContractError("LOOP_MANAGER_PROJECT_OR_TASK_ALREADY_BOUND")
                db.execute("INSERT INTO loop_recipe_v2_runs VALUES(?,?,?,0,'ACTIVE',?,?)",
                           (loop_id, work.work_id, "topology", now, now))
                db.execute("INSERT INTO loop_recipe_v2_contexts VALUES(?,?,?,?,?,?,?)",
                           (loop_id, *context, now))
                db.execute("""INSERT INTO loop_recipe_objectives
                        (loop_id,task_id,owner_principal_id,assignment_epoch,overall_plan,conditions_json)
                        VALUES(?,?,?,?,?,?)""", (loop_id, task_id, work.owner_principal_id,
                                                work.assignment_epoch, overall_plan, conditions_json))
                if solo:
                    db.execute("INSERT INTO loop_recipe_solo(loop_id) VALUES(?)",(loop_id,))
                if initial_plan is not None:
                    db.execute("INSERT INTO loop_recipe_detail_plans VALUES(?,?,1,1,'MANAGER',?)",
                               (loop_id, initial_plan["plan_id"], json.dumps(initial_plan["value"])))
            save_project_contract(db, work, loop_id, project_contract, created=run is None)
            if run and initial_plan is not None:
                first = db.execute("""SELECT plan_id,plan_json FROM loop_recipe_detail_plans
                    WHERE loop_id=? AND turn=1 AND revision=1 AND actor='MANAGER'""",
                    (loop_id,)).fetchone()
                if (first is None or first["plan_id"] != initial_plan["plan_id"]
                        or json.loads(first["plan_json"]) != initial_plan["value"]):
                    raise LoopContractError("LOOP_INITIAL_PLAN_CONFLICT")
        return self.status(loop_id)

    @staticmethod
    def normalize_initial_plan(value, conditions):
        if not isinstance(value, dict) or not isinstance(value.get("plan_id"), str) or not _ID.fullmatch(value["plan_id"]):
            raise LoopContractError("LOOP_INITIAL_PLAN_ID_REQUIRED")
        plan = _evidence_plan(value, conditions)
        if plan["stage_evidence"] or "revision" in plan:
            raise LoopContractError("LOOP_INITIAL_PLAN_MUST_PRECEDE_WORK")
        return {"plan_id": value["plan_id"], "value": plan}

    @staticmethod
    def _supersede_observed_first_watch(db, work, manager, now):
        # A first turn with no plan, decision, or outgoing send can relinquish
        # the Manager after observation or a confirmed late registration.
        db.execute("""UPDATE loop_recipe_v2_runs
            SET state='SUPERSEDED', revision=revision+1, updated_at=?
            WHERE state='BLOCKED' AND work_id=? AND loop_id IN (
                SELECT c.loop_id FROM loop_recipe_v2_contexts c
                JOIN loop_recipe_objectives o USING(loop_id)
                JOIN loop_recipe_turns t USING(loop_id)
                LEFT JOIN delayed_send_watches w ON w.task_id=t.watch_id AND w.generation=1
                    AND w.source_send_receipt=t.watch_operation_id
                JOIN operations op ON op.operation_id=t.watch_operation_id
                    AND op.work_id=? AND op.principal_id=o.owner_principal_id
                    AND op.assignment_epoch=o.assignment_epoch
                WHERE c.manager_conversation_key=? AND o.owner_principal_id=?
                  AND o.assignment_epoch=? AND o.completion_json IS NULL
                  AND t.turn=1 AND t.actor='MANAGER' AND t.conversation_key=?
                  AND t.state='BLOCKED' AND t.due_at IS NULL AND t.decision_json IS NULL
                  AND t.send_operation_id IS NULL AND op.state='FINISHED'
                  AND ((w.state='LOOP_OBSERVED' AND op.outcome='APPLIED'
                        AND t.response_turn_key<>'' AND t.response_sha256<>'')
                       OR (w.task_id IS NULL AND op.outcome='NOT_APPLIED'
                           AND op.error='DELAYED_PREARM_RESPONSE_ALREADY_TERMINAL'))
                  AND NOT EXISTS (SELECT 1 FROM loop_recipe_turns n WHERE n.loop_id=c.loop_id AND n.turn>1)
                  AND NOT EXISTS (SELECT 1 FROM loop_recipe_detail_plans p WHERE p.loop_id=c.loop_id)
                  AND NOT EXISTS (SELECT 1 FROM loop_recipe_v2_continuations n WHERE n.loop_id=c.loop_id)
            )""", (now, work.work_id, work.work_id, manager, work.owner_principal_id,
                   work.assignment_epoch, manager))

    def previous_manager_scope(self, work, manager):
        with self.store._readonly() as db:
            row = db.execute("""SELECT m.project_id FROM conversation_network_memberships m
                JOIN loop_recipe_v2_contexts c ON c.network_project_id=m.project_id
                    AND c.manager_conversation_key=m.conversation_key
                JOIN loop_recipe_v2_runs r USING(loop_id)
                JOIN loop_recipe_objectives o USING(loop_id)
                WHERE m.activity='ACTIVE' AND m.conversation_key=? AND r.work_id=?
                  AND r.state IN ('COMPLETED','SUPERSEDED')
                  AND o.owner_principal_id=? AND o.assignment_epoch=?""",
                             (manager, work.work_id, work.owner_principal_id,
                              work.assignment_epoch)).fetchone()
            return row["project_id"] if row else ""

    @staticmethod
    def validate_plan(overall_plan, conditions):
        overall_plan = _text(overall_plan)
        if (not conditions or len(conditions) > 64
                or any(not _ID.fullmatch(key) for key in conditions)):
            raise LoopContractError("LOOP_COMPLETION_CONDITIONS_REQUIRED")
        normalized = {}
        for key, value in conditions.items():
            if not isinstance(value, dict):
                normalized[key] = _text(value, 2000)
                continue
            if is_file_test_kind(value.get("test_kind")):
                fields = set(FILE_CONDITION_FIELDS)
                protocol = value.get("planning_protocol")
                if (value.keys() != fields and (value.keys() != fields | {"planning_protocol"}
                        or protocol not in (EVIDENCE_PLAN_PROTOCOL, REQUEST_REVIEW_PROTOCOL))):
                    raise LoopContractError("LOOP_CONDITION_TEST_BINDING_INVALID")
                try:
                    pins = file_pins(value["test_kind"], value["test_target"], value["source_files"])
                except (ValueError, TypeError) as exc:
                    raise LoopContractError("LOOP_CONDITION_TEST_BINDING_INVALID") from exc
                normalized[key] = {"description": _text(value["description"], 2000),
                    "test_kind": value["test_kind"], "test_target": value["test_target"], "source_files": pins}
                if protocol:
                    normalized[key]["planning_protocol"] = protocol
                continue
            fields = {"description", "test_target", "source_head"}
            protocol = value.get("planning_protocol")
            if (value.keys() != fields and
                    (value.keys() != fields | {"planning_protocol"} or protocol not in (EVIDENCE_PLAN_PROTOCOL, REQUEST_REVIEW_PROTOCOL))):
                raise LoopContractError("LOOP_CONDITION_TEST_BINDING_INVALID")
            target = _text(value["test_target"], 512)
            head = _text(value["source_head"], 64)
            if (not all(part.isidentifier() for part in target.split("."))
                    or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head)):
                raise LoopContractError("LOOP_CONDITION_TEST_BINDING_INVALID")
            normalized[key] = {"description": _text(value["description"], 2000),
                               "test_target": target, "source_head": head}
            if protocol:
                normalized[key]["planning_protocol"] = protocol
        conditions_json = json.dumps(normalized, sort_keys=True)
        return overall_plan, conditions_json

    @staticmethod
    def _objective(db, loop_id):
        row = db.execute("""SELECT o.*, c.instruction_text, c.direction_text,
                c.manager_conversation_key, c.supervisor_conversation_key, c.network_project_id,
                r.work_id, r.state AS run_state, r.current_block_id,
                EXISTS(SELECT 1 FROM loop_recipe_solo WHERE loop_id=o.loop_id) AS solo
                FROM loop_recipe_objectives o JOIN loop_recipe_v2_contexts c USING(loop_id)
                JOIN loop_recipe_v2_runs r USING(loop_id) WHERE o.loop_id=?""", (loop_id,)).fetchone()
        if row is None:
            raise LoopContractError("LOOP_PERSISTENT_OBJECTIVE_REQUIRED")
        return dict(row)

    @staticmethod
    def _current(db, loop_id):
        return db.execute("SELECT * FROM loop_recipe_turns WHERE loop_id=? ORDER BY turn DESC LIMIT 1",
                          (loop_id,)).fetchone()

    @staticmethod
    def _check_owner(db, objective):
        work = db.execute("SELECT owner_principal_id,assignment_epoch,state FROM works WHERE work_id=?",
                          (objective["work_id"],)).fetchone()
        if work is None or tuple(work) != (objective["owner_principal_id"],
                                            objective["assignment_epoch"], "ACTIVE"):
            raise LoopContractError("LOOP_WORK_OWNER_OR_EPOCH_CHANGED")

    def status(self, loop_id):
        with self.store._readonly() as db:
            objective = self._objective(db, loop_id)
            turn = self._current(db, loop_id)
            prior = (db.execute("SELECT * FROM loop_recipe_turns WHERE loop_id=? AND turn=?",
                                (loop_id, turn["source_turn"])).fetchone()
                     if turn and turn["source_turn"] is not None else None)
            plan = (db.execute("""SELECT * FROM loop_recipe_detail_plans
                                WHERE loop_id=? AND actor=? AND turn<=?
                                ORDER BY turn DESC, revision DESC LIMIT 1""",
                               (loop_id, turn["actor"], turn["turn"])).fetchone() if turn else None)
            progress = (db.execute("""SELECT * FROM loop_recipe_progress
                        WHERE loop_id=? AND turn=? AND plan_id=? AND plan_revision=?""",
                        (loop_id, plan["turn"], plan["plan_id"], plan["revision"])).fetchone()
                        if plan else None)
            previous_progress = (db.execute("""SELECT * FROM loop_recipe_progress
                        WHERE loop_id=? AND plan_id=? AND plan_revision<?
                        ORDER BY plan_revision DESC LIMIT 1""",
                        (loop_id, plan["plan_id"], plan["revision"])).fetchone()
                        if plan and progress is None else None)
            receipts = {}
            procedures = available_receipts(db, objective, turn)
            contract_record = project_row(db, objective["work_id"])
            supervisor_return_evidence = None
            for item in (turn, prior):
                if item is None:
                    continue
                watched = db.execute("""SELECT context_json FROM delayed_send_watches
                    WHERE task_id=? AND generation=1 AND source_send_receipt=?""",
                    (item["watch_id"], item["watch_operation_id"])).fetchone()
                item_context = json.loads(watched["context_json"]) if watched else {}
                if item["actor"] == "SUPERVISOR":
                    supervisor_return_evidence = (supervisor_return_evidence
                        or item_context.get("loop_supervisor_return_evidence"))
                for operation_id in (item["watch_operation_id"], item["send_operation_id"]):
                    if operation_id:
                        receipt = db.execute("""SELECT operation_id,state,outcome,error
                            FROM operations WHERE operation_id=? AND work_id=? AND principal_id=?""",
                            (operation_id, objective["work_id"], objective["owner_principal_id"])).fetchone()
                        if receipt:
                            receipts[operation_id] = dict(receipt)
                            if operation_id == item["send_operation_id"] and item_context.get("loop_observed_send"):
                                receipts[operation_id]["reconciliation"] = item_context["loop_observed_send"]
            if prior and prior["decision_json"] and _uses_evidence_plan(json.loads(objective["conditions_json"])):
                refs = json.loads(prior["decision_json"]).get("operation_refs", [])
                for ref in refs:
                    receipt = db.execute("""SELECT operation_id,capability,target,state,outcome,error
                        FROM operations WHERE operation_id=? AND work_id=? AND principal_id=?
                          AND assignment_epoch=?""",
                        (ref, objective["work_id"], objective["owner_principal_id"],
                         objective["assignment_epoch"])).fetchone()
                    if receipt and ref not in receipts:
                        receipts[ref] = dict(receipt)
            route_hold = (db.execute("SELECT * FROM loop_recipe_route_holds WHERE watch_id=?",
                                     (turn["watch_id"],)).fetchone()
                          if turn and turn["state"] == "PREPARING" else None)
            recovery = None
            response_wait = None
            if turn:
                watched = db.execute("""SELECT context_json FROM delayed_send_watches
                    WHERE task_id=? AND generation=1""", (turn["watch_id"],)).fetchone()
                context = json.loads(watched["context_json"] or "{}") if watched else {}
                if turn["state"] == "WATCHING" and context.get("solo_predecision_responses"):
                    response_wait = "FINAL_RESPONSE" if turn["decision_json"] else "TURN_DECISION"
                if context.get("recovery_needed"):
                    recovery = {"case_id": self.recovery_case_id(loop_id, turn["turn"]),
                                "signal": context["recovery_needed"],
                                "watch_operation_id": turn["watch_operation_id"],
                                "send_operation_id": turn["send_operation_id"],
                                "next_action": "RECHECK"}
                    latest = db.execute("""SELECT kind,result,evidence_json,created_at
                        FROM node_recovery_checks WHERE case_id=?
                        ORDER BY sequence DESC LIMIT 1""", (recovery["case_id"],)).fetchone()
                    if latest:
                        recovery["latest_check"] = {
                            "kind": latest["kind"], "result": latest["result"],
                            "created_at": latest["created_at"],
                            "evidence": json.loads(latest["evidence_json"]),
                        }
                        if latest["kind"] == "RECHECK":
                            recovery["next_action"] = (
                                "MANAGER_REVIEW" if latest["result"] == "CHECK"
                                else "WAIT_FOR_EXACT_RESPONSE"
                            )
        objective["completion_conditions"] = json.loads(objective.pop("conditions_json"))
        if contract_record and contract_record["loop_id"] == loop_id:
            objective["project_contract"] = json.loads(contract_record["contract_json"])
        objective["completion"] = json.loads(objective.pop("completion_json") or "null")
        if _uses_evidence_plan(objective["completion_conditions"]):
            verified = (objective["completion"] or {}).get("verified_conditions", {})
            objective["remaining_requirements"] = [
                key for key in objective["completion_conditions"] if key not in verified
            ]
        result = {"status": "OK", "objective": objective, "turn": self._turn_view(turn),
                  "planning_guidance": (_PLAN_GUIDANCE + " This Loop is solo. Do not hand off or create another node. "
                      + FILE_CONDITION_GUIDANCE +
                      "Complete with a fresh matching bct_test receipt for each condition. "
                      "If observation expires, resume this turn to read the same response again."
                      if objective["solo"] else _PLAN_GUIDANCE),
                  "previous_turn": self._turn_view(prior), "plan": dict(plan) if plan else None,
                  "progress": dict(progress) if progress else None,
                  "previous_plan_progress": dict(previous_progress) if previous_progress else None,
                  "receipts": receipts,
                  "node_recovery": recovery, "supervisor_return_evidence": supervisor_return_evidence}
        if route_hold:
            result["route_recovery"] = {
                "reason": route_hold["reason"],
                "checks": route_hold["checks"],
                "checked_at": route_hold["checked_at"],
                "next_action": ("RECHECK_ONCE" if turn["due_at"] is not None
                                else "WAIT_FOR_EXACT_OWNER_ROUTE"),
                "watch_operation_id": turn["watch_operation_id"],
                "send_operation_id": turn["send_operation_id"],
            }
        if response_wait:
            result["turn"]["waiting_for"] = response_wait
        if _uses_evidence_plan(objective["completion_conditions"]):
            result["planning_guidance"] = (
                "Read the original request, requirements and prior receipts. Do not execute until "
                "this turn is WATCHING and its saved plan is visible in status. If needed, call save_plan "
                "with top-level turn, conversation_key, plan_id and expected_revision, then check the "
                "returned plan.turn and plan.revision. Save one "
                "stage for a small request or ordered stages when needed. Link each stage's requirements "
                "to its deliverable and acceptance. Check material uncertainty first. On later turns keep the plan_id "
                "and every earlier stage ID. "
                "Save revision.observed, revision.next_action and operation_refs or the prior response_turn_key. "
                "Failed observations are valid revision evidence. Map each completed prerequisite stage ID "
                "in plan.stage_evidence to a list of APPLIED operation IDs. Call decide_continue with turn_decision.result, "
                "next_instruction and operation_refs. Call decide_complete with a result or artifact for "
                "each original requirement in condition_evidence and its exact passing test receipt."
            )
        if _requires_request_review(objective["completion_conditions"]):
            result["procedure_receipts"] = procedures
            result["planning_guidance"] += (
                " Run each required unittest with bct_test. Supply work_id and operation_id at the top level. "
                "Set arguments.kind to unittest, arguments.cwd to the clean repository root and arguments.targets "
                "to a list containing that condition's test_target. Compare the receipt's source_head with the "
                "condition's source_head. " + FILE_RUN_GUIDANCE + _REQUEST_REVIEW_GUIDANCE)
        if plan:
            result["plan"]["plan"] = json.loads(result["plan"].pop("plan_json"))
        return result

    @staticmethod
    def recovery_case_id(loop_id, turn):
        suffix = hashlib.sha256(f"{loop_id}:{turn}".encode()).hexdigest()[:24]
        return f"loop-node-{suffix}"

    @staticmethod
    def _turn_view(row):
        if row is None:
            return None
        value = dict(row)
        value["decision"] = json.loads(value.pop("decision_json") or "null")
        return value

    @staticmethod
    def _insert_turn(db, objective, *, turn, actor, instruction="", source_turn=None, delay=0, deliver=False):
        key = objective["manager_conversation_key" if actor == "MANAGER"
                        else "supervisor_conversation_key"]
        suffix = hashlib.sha256(f"{objective['loop_id']}:{turn}".encode()).hexdigest()[:32]
        watch_id = f"loop-watch-{suffix}"
        db.execute("""INSERT INTO loop_recipe_turns
            (loop_id,turn,actor,conversation_key,watch_id,watch_operation_id,send_operation_id,
             instruction,source_turn,state,due_at)
             VALUES(?,?,?,?,?,?,?,?,?,'PREPARING',?)""", (
            objective["loop_id"], turn, actor, key, watch_id, f"{watch_id}-op",
            f"loop-send-{suffix}" if deliver else None, instruction,
            source_turn, time.time() + delay,
        ))

    @staticmethod
    def _check_topology(db, objective):
        manager = objective["manager_conversation_key"]
        supervisor = objective["supervisor_conversation_key"]
        project = objective["network_project_id"]
        memberships = db.execute("""SELECT project_id,conversation_key
            FROM conversation_network_memberships WHERE activity='ACTIVE'
                AND (project_id=? OR conversation_key IN (?,?))""",
                                 (project, manager, supervisor)).fetchall()
        if [tuple(row) for row in memberships] != [(project, manager)]:
            raise LoopContractError("LOOP_MANAGER_ONLY_NETWORK_REQUIRED")

    def arm(self, loop_id, conversation_key, *, recovery_delay=0):
        with self.store.transaction() as db:
            objective = self._objective(db, loop_id)
            self._check_owner(db, objective)
            if objective["run_state"] == "SUPERSEDED":
                raise LoopContractError("LOOP_RUN_SUPERSEDED")
            if objective["manager_conversation_key"] != conversation_key:
                raise LoopContractError("LOOP_MANAGER_IDENTITY_MISMATCH")
            if self._current(db, loop_id) is None:
                self._check_topology(db, objective)
                if db.execute("SELECT 1 FROM loop_recipe_turns WHERE conversation_key=? AND due_at IS NOT NULL",
                              (conversation_key,)).fetchone():
                    raise LoopContractError("LOOP_CONVERSATION_ALREADY_WATCHED")
                self._insert_turn(db, objective, turn=1, actor="MANAGER", delay=recovery_delay)
        return self.status(loop_id)

    def _solo_receipts_clear(self, db, objective):
        if self.store.has_unresolved_unknown_claim(db, objective["work_id"], objective["assignment_epoch"]):
            raise LoopContractError("LOOP_SOLO_RECONCILIATION_REQUIRED")

    def resume(self, loop_id, turn, conversation_key, instruction):
        with self.store.transaction() as db:
            objective = self._objective(db, loop_id)
            self._check_owner(db, objective)
            if objective["run_state"] == "SUPERSEDED":
                raise LoopContractError("LOOP_RUN_SUPERSEDED")
            current = self._current(db, loop_id)
            if (objective["solo"] and current and current["turn"] == turn
                    and current["state"] == "PREPARING" and current["due_at"] is None
                    and current["conversation_key"] == conversation_key == objective["manager_conversation_key"]
                    and db.execute("SELECT 1 FROM loop_recipe_route_holds WHERE watch_id=?",
                                   (current["watch_id"],)).fetchone()):
                if instruction:
                    raise LoopContractError("LOOP_ROUTE_RECHECK_REQUIRES_EMPTY_INSTRUCTION")
                self._check_topology(db, objective)
                self._solo_receipts_clear(db, objective)
                if db.execute("SELECT 1 FROM loop_recipe_turns WHERE conversation_key=? AND due_at IS NOT NULL",
                              (conversation_key,)).fetchone():
                    raise LoopContractError("LOOP_CONVERSATION_ALREADY_WATCHED")
                db.execute("UPDATE loop_recipe_turns SET due_at=? WHERE watch_id=?", (time.time(), current["watch_id"]))
            elif (not current or current["turn"] != turn or current["state"] not in {"BLOCKED", "MEASUREMENT_UNVERIFIED"}
                    or conversation_key != objective["manager_conversation_key"]):
                raise LoopContractError("LOOP_BLOCKED_MANAGER_RESUME_REQUIRED")
            else:
                self._resume_observed(db, loop_id, turn, conversation_key, _text(instruction, 2000), objective, current)
        return self.status(loop_id)

    def _resume_observed(self, db, loop_id, turn, conversation_key, instruction, objective, current):
        self._check_topology(db, objective)
        if db.execute("SELECT 1 FROM loop_recipe_turns WHERE conversation_key=? AND due_at IS NOT NULL",
                      (conversation_key,)).fetchone():
            raise LoopContractError("LOOP_CONVERSATION_ALREADY_WATCHED")
        if current["state"] == "MEASUREMENT_UNVERIFIED":
            self._solo_receipts_clear(db, objective)
            now = time.time()
            if not db.execute("""UPDATE delayed_send_watches
                SET context_json=json_set(context_json,'$.loop_observation_deadline',?)
                WHERE task_id=? AND generation=1 AND state='WATCHING' AND source_send_receipt=?""",
                (now + _SOLO_OBSERVATION_SECONDS, current["watch_id"],
                 current["watch_operation_id"])).rowcount:
                raise LoopContractError("LOOP_WATCH_RECEIPT_MISMATCH")
            db.execute("UPDATE loop_recipe_turns SET state='WATCHING',due_at=? WHERE watch_id=?",
                       (now, current["watch_id"]))
            db.execute("""UPDATE loop_recipe_v2_runs SET state='ACTIVE',current_block_id='plan',
                revision=revision+1,updated_at=? WHERE loop_id=?""", (now, loop_id))
        else:
            if objective["solo"]:
                # Only an observed policy stop is resumable this way. An unconfirmed
                # outgoing effect must follow its original receipt recovery path.
                if not current["response_turn_key"] or not current["response_sha256"]:
                    raise LoopContractError("LOOP_SOLO_RECONCILIATION_REQUIRED")
                self._solo_receipts_clear(db, objective)
                db.execute("UPDATE loop_recipe_solo SET last_manual_resume=? WHERE loop_id=?",(turn,loop_id))
            self._insert_turn(db, objective, turn=turn + 1, actor="MANAGER",
                              source_turn=turn, instruction=instruction, deliver=True)
            db.execute("""UPDATE loop_recipe_v2_runs SET state='WAITING',
                current_block_id='resume',revision=revision+1,updated_at=? WHERE loop_id=?""",
                (time.time(), loop_id))

    def _working_turn(self, db, loop_id, turn, conversation_key):
        objective = self._objective(db, loop_id)
        self._check_owner(db, objective)
        current = self._current(db, loop_id)
        if (current is not None and current["turn"] == turn
                and current["conversation_key"] == conversation_key and current["state"] == "PREPARING"):
            raise LoopContractError("LOOP_TURN_PREPARING")
        if (current is None or current["turn"] != turn or current["conversation_key"] != conversation_key
                or current["state"] != "WATCHING" or current["decision_json"]):
            raise LoopContractError("LOOP_TURN_NOT_CURRENT_OR_READY")
        return objective, current

    def save_plan(self, loop_id, turn, conversation_key, *, plan_id, expected_revision, plan):
        if not isinstance(plan_id, str) or not _ID.fullmatch(plan_id):
            raise LoopContractError("LOOP_PLAN_ID_INVALID")
        if not isinstance(plan, dict):
            raise LoopContractError("LOOP_PLAN_OBJECT_REQUIRED")
        if "project_contract" in plan:
            raise LoopContractError("LOOP_PROJECT_CONTRACT_IMMUTABLE")
        with self.store.transaction() as db:
            objective, current = self._working_turn(db, loop_id, turn, conversation_key)
            conditions = json.loads(objective["conditions_json"])
            if _uses_evidence_plan(conditions):
                plan = _evidence_plan(plan, conditions)
                self._check_plan_evidence(db, objective, current, plan_id, plan)
            else:
                fields = _PLAN_FIELDS
                roadmap = _plan_roadmap(plan) if "stages" in plan or "active_stage_id" in plan else {}
                if roadmap or any(key in plan for key in _EXECUTION_PLAN_FIELDS):
                    fields += _EXECUTION_PLAN_FIELDS
                plan = {key: _text(plan.get(key), 12000 if key in _PLAN_FIELDS else 4000)
                        for key in fields} | roadmap
            previous = db.execute("""SELECT actor,revision,plan_json FROM loop_recipe_detail_plans
                WHERE loop_id=? AND plan_id=? ORDER BY revision DESC LIMIT 1""",
                (loop_id, plan_id)).fetchone()
            if ((previous["revision"] if previous else 0) != expected_revision
                    or previous and previous["actor"] != current["actor"]):
                raise LoopContractError("LOOP_PLAN_REVISION_STALE")
            prior_stages = json.loads(previous["plan_json"]).get("stages", []) if previous else []
            if not {stage["id"] for stage in prior_stages}.issubset(
                    stage["id"] for stage in plan.get("stages", [])):
                raise LoopContractError("LOOP_PLAN_STAGE_HISTORY_REQUIRED")
            db.execute("INSERT INTO loop_recipe_detail_plans VALUES(?,?,?,?,?,?)",
                       (loop_id, plan_id, expected_revision + 1, turn, current["actor"], json.dumps(plan)))
        return self.status(loop_id)

    @staticmethod
    def _check_plan_evidence(db, objective, current, plan_id, plan):
        def receipt(ref):
            row = db.execute("""SELECT outcome,created_at FROM operations WHERE operation_id=?
                AND work_id=? AND principal_id=? AND assignment_epoch=? AND state='FINISHED'""",
                (ref, objective["work_id"], objective["owner_principal_id"],
                 objective["assignment_epoch"])).fetchone()
            if row is None:
                raise LoopContractError("LOOP_PLAN_EVIDENCE_RECEIPT_REQUIRED")
            return row

        stage_receipts = {ref: receipt(ref) for refs in plan["stage_evidence"].values() for ref in refs}
        if any(item["outcome"] != "APPLIED" for item in stage_receipts.values()):
            raise LoopContractError("LOOP_PLAN_STAGE_EVIDENCE_NOT_APPLIED")
        prior = db.execute("""SELECT plan_id FROM loop_recipe_detail_plans WHERE loop_id=?
            AND actor=? AND turn<=? ORDER BY turn DESC, revision DESC LIMIT 1""",
            (objective["loop_id"], current["actor"], current["turn"])).fetchone()
        if prior and prior["plan_id"] != plan_id:
            raise LoopContractError("LOOP_PLAN_HISTORY_ID_REQUIRED")
        if current["turn"] == 1 and "revision" not in plan:
            return
        revision = plan.get("revision")
        if not revision:
            raise LoopContractError("LOOP_PLAN_REVISION_EVIDENCE_REQUIRED")
        source = db.execute("""SELECT t.response_turn_key,o.created_at FROM loop_recipe_turns t
            LEFT JOIN operations o ON o.operation_id=t.watch_operation_id
            WHERE t.loop_id=? AND t.turn=?""",
            (objective["loop_id"], current["source_turn"] or current["turn"])).fetchone()
        rows = [receipt(ref) for ref in revision["operation_refs"]]
        if (source is None or source["created_at"] is None
                or any(row["created_at"] < source["created_at"] for row in rows)
                or (revision["response_turn_key"] and revision["response_turn_key"] != source["response_turn_key"])
                or not (rows or revision["response_turn_key"])):
            raise LoopContractError("LOOP_PLAN_REVISION_EVIDENCE_MISMATCH")

    def record_progress(self, loop_id, turn, conversation_key, *, plan_id, revision, progress):
        completed, total = progress.get("completed"), progress.get("total")
        if type(completed) is not int or type(total) is not int or not 0 <= completed <= total or total < 1:
            raise LoopContractError("LOOP_PROGRESS_INVALID")
        evidence = _text(progress.get("evidence"), 4000)
        with self.store.transaction() as db:
            self._working_turn(db, loop_id, turn, conversation_key)
            plan = db.execute("""SELECT plan_id,revision FROM loop_recipe_detail_plans
                    WHERE loop_id=? AND turn=? ORDER BY rowid DESC LIMIT 1""",
                              (loop_id, turn)).fetchone()
            if not plan or tuple(plan) != (plan_id, revision):
                raise LoopContractError("LOOP_PLAN_REVISION_STALE")
            db.execute("""INSERT INTO loop_recipe_progress VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(loop_id,turn,plan_id,plan_revision)
                       DO UPDATE SET completed=excluded.completed,total=excluded.total,evidence=excluded.evidence""",
                       (loop_id, turn, plan_id, revision, completed, total, evidence))
        return self.status(loop_id)

    def decide(self, loop_id, turn, conversation_key, *, decision):
        route = decision.get("route")
        if not isinstance(route, str) or route not in {"continue", "wait", "handoff", "return", "blocked", "complete"}:
            raise LoopContractError("LOOP_DECISION_INVALID")
        summary = _text(decision.get("result"), 4000)
        next_instruction = _text(decision.get("next_instruction"), 2000) if route != "complete" else ""
        condition_evidence = decision.get("condition_evidence") or {}
        operation_refs = decision.get("operation_refs") or []
        required_capabilities = decision.get("required_capabilities") or []
        if (not isinstance(required_capabilities, list) or len(required_capabilities) > 16
                or any(not isinstance(capability, str) or not _ID.fullmatch(capability)
                       for capability in required_capabilities)
                or required_capabilities and route != "handoff"):
            raise LoopContractError("LOOP_SUPERVISOR_REQUIREMENTS_INVALID")
        delay = decision.get("delay_seconds", 0)
        if type(delay) is not int or not 0 <= delay <= 3600 or (route == "wait" and delay < 2):
            raise LoopContractError("LOOP_WAIT_DELAY_INVALID")
        if not isinstance(condition_evidence, dict) or not isinstance(operation_refs, list):
            raise LoopContractError("LOOP_EVIDENCE_INVALID")
        if len(operation_refs) > 32 or len(condition_evidence) > 64:
            raise LoopContractError("LOOP_EVIDENCE_LIMIT")
        condition_evidence = {k: _text(v, 2000) for k, v in condition_evidence.items()}
        for ref in operation_refs:
            _text(ref, 80)
        with self.store.transaction() as db:
            objective, current = self._working_turn(db, loop_id, turn, conversation_key)
            manager = current["actor"] == "MANAGER"
            solo = bool(objective["solo"])
            if solo:
                self._check_topology(db, objective)
                if route in {"continue", "wait", "complete"}:
                    self._solo_receipts_clear(db, objective)
                if not manager or route in {"handoff", "return"}:
                    raise LoopContractError("LOOP_SOLO_MANAGER_ONLY")
            if (route in {"handoff", "complete"} and not manager) or (route == "return" and manager):
                raise LoopContractError("LOOP_DECISION_ACTOR_MISMATCH")
            plan = db.execute("""SELECT plan_id,revision,plan_json FROM loop_recipe_detail_plans
                    WHERE loop_id=? AND turn=? AND actor=?
                    ORDER BY rowid DESC LIMIT 1""", (loop_id, turn, current["actor"])).fetchone()
            if plan is None and route not in {"blocked", "wait"}:
                raise LoopContractError("LOOP_DETAIL_PLAN_REQUIRED")
            conditions = json.loads(objective["conditions_json"])
            contract_record = project_row(db, objective["work_id"])
            project_contract = json.loads(contract_record["contract_json"]) if contract_record else None
            request_review = None
            if solo and _requires_request_review(conditions):
                prior = db.execute("SELECT decision_json FROM loop_recipe_turns WHERE loop_id=? AND turn=?",
                                   (loop_id, current["source_turn"])).fetchone()
                previous_review = json.loads(prior[0] or "{}").get("request_review", []) if prior else []
                procedures = available_receipts(db, objective, current)
                request_review = _review_original_request(decision.get("request_review"), objective["instruction_text"],
                                                          conditions, route, previous_review, procedures)
            turn_review = decision.get("turn_review")
            if turn_review is not None or (plan and "target" in json.loads(plan["plan_json"])):
                if not isinstance(turn_review, dict):
                    raise LoopContractError("LOOP_TURN_REVIEW_REQUIRED")
                turn_review = {key: _text(turn_review.get(key), 4000) for key in _REVIEW_FIELDS}
            capabilities = set()
            passed = {}
            observed = []
            roots = ()
            pending_in_stage = set()
            if request_review is not None and route in {"continue", "wait"}:
                roots = ([project_contract["candidate_root"]] if project_contract else
                         json.loads(db.execute("SELECT roots_json FROM works WHERE work_id=?",
                                               (objective["work_id"],)).fetchone()[0]))
                roadmap = json.loads(plan["plan_json"]) if plan else {}
                active = next((stage for stage in roadmap.get("stages", ())
                               if stage["id"] == roadmap.get("active_stage_id")), {})
                pending_in_stage = set(active.get("requirements", ())) & {
                    requirement for entry in request_review if entry["state"] != "verified"
                    for requirement in entry["requirements"]
                }
            for ref in operation_refs:
                operation = db.execute("""SELECT capability,created_at,evidence_json,target FROM operations
                        WHERE operation_id=? AND work_id=? AND principal_id=? AND assignment_epoch=?
                          AND state='FINISHED' AND outcome='APPLIED'""",
                                       (ref, objective["work_id"], objective["owner_principal_id"],
                                        objective["assignment_epoch"])).fetchone()
                if not operation:
                    raise LoopContractError("LOOP_APPLIED_OPERATION_REQUIRED")
                capabilities.add((operation["capability"], operation["created_at"]))
                if solo:
                    evidence = json.loads(operation["evidence_json"] or "{}")
                    if pending_in_stage:
                        observation_key = _solo_observation_key(operation, evidence, conditions, roots)
                        if observation_key:
                            observed.append((operation["created_at"], observation_key))
                if solo and operation["capability"] == "test":
                    kind = evidence.get("kind")
                    allowed = (kind == "unittest" and any(not isinstance(c, dict) or
                               c.get("test_kind", "unittest") == kind for c in conditions.values())) or (
                               is_file_test_kind(kind) and any(isinstance(c, dict) and
                               c.get("test_kind") == kind for c in conditions.values()))
                    if (allowed and evidence.get("status") == "PASS" and evidence.get("returncode") == 0
                            and candidate_test_receipt(project_contract, operation, evidence)):
                        passed[ref] = (operation["created_at"], evidence)
            if route == "return":
                handoff = db.execute("""SELECT turn,decision_json FROM loop_recipe_turns
                    WHERE loop_id=? AND turn<? AND actor='MANAGER'
                    ORDER BY turn DESC LIMIT 1""", (loop_id, turn)).fetchone()
                expected = json.loads(handoff["decision_json"]) if handoff else {}
                if expected.get("route") != "handoff":
                    raise LoopContractError("LOOP_SUPERVISOR_HANDOFF_REQUIRED")
                sent = db.execute("""SELECT o.created_at FROM loop_recipe_turns t
                    JOIN operations o ON o.operation_id=t.send_operation_id
                    JOIN delayed_send_watches w ON w.task_id=t.watch_id AND w.generation=1
                        AND w.source_send_receipt=t.watch_operation_id
                    WHERE t.loop_id=? AND t.turn=? AND o.state='FINISHED'
                    AND (o.outcome='APPLIED' OR (o.outcome='UNKNOWN' AND o.error=?
                        AND json_extract(w.context_json,'$.loop_observed_send.operation_id')=o.operation_id))""",
                                  (loop_id, handoff["turn"] + 1, _UNCONFIRMED_SEND)).fetchone()
                if sent is None:
                    raise LoopContractError("LOOP_SUPERVISOR_HANDOFF_RECEIPT_REQUIRED")
                verified = {capability for capability, created_at in capabilities if created_at >= sent[0]}
                if not set(expected.get("required_capabilities", ())).issubset(verified):
                    raise LoopContractError("LOOP_SUPERVISOR_OPERATION_EVIDENCE_INCOMPLETE")
            progress_basis = None
            blocked_reason = None
            if solo:
                watch = db.execute("SELECT created_at FROM operations WHERE operation_id=? AND work_id=? AND state='FINISHED' AND outcome='APPLIED'",
                                   (current["watch_operation_id"],objective["work_id"])).fetchone()
                fresh = bool(watch and any(created >= watch["created_at"] for created, _ in passed.values()))
                if route=="complete" and not fresh:
                    raise LoopContractError("LOOP_SOLO_FRESH_PASS_REQUIRED")
                if request_review is not None and route in {"continue", "wait"}:
                    prior_decisions = [json.loads(row[0] or "{}") for row in db.execute(
                        """SELECT decision_json FROM loop_recipe_turns WHERE loop_id=? AND turn<?
                           ORDER BY turn DESC""", (loop_id, turn))]
                    progress_basis = _solo_progress_delta(
                        prior_decisions,
                        [evidence for created, evidence in passed.values() if watch and created >= watch["created_at"]],
                        [key for created, key in observed if watch and created >= watch["created_at"]],
                        conditions, pending_in_stage, next_instruction)
                    fresh = any(progress_basis.values())
                    # Older callers can make their first follow-up after Watch registration
                    # before any receipt exists. It does not reset the no-progress budget.
                    first_watch_only = turn == 1 and not operation_refs and not prior_decisions
                    if not fresh and not first_watch_only:
                        route = "blocked"
                        blocked_reason = "LOOP_SOLO_OUTCOME_PROGRESS_REQUIRED"
                        summary = ("No newly verified requirement or new observation tied to a pending "
                                   "requirement and changed next action. Stopped without scheduling another turn.")
                        next_instruction = (
                            "Review the original request and saved evidence. Proceed only from newly verified progress "
                            "or an observation tied to a pending requirement and a changed approach."
                        )
                if route in {"continue","wait"}:
                    last = db.execute("SELECT last_manual_resume FROM loop_recipe_solo WHERE loop_id=?",(loop_id,)).fetchone()[0]
                    previous = db.execute("SELECT decision_json FROM loop_recipe_turns WHERE loop_id=? AND turn>? AND turn<? ORDER BY turn DESC LIMIT 2",(loop_id,last,turn)).fetchall()
                    no_progress = not fresh and sum(bool(json.loads(row[0] or "{}").get("solo_no_progress")) for row in previous)>=2
                    if no_progress or turn-last>=20:
                        route="blocked"
                        next_instruction="Review the saved evidence, then explicitly resume without replaying unresolved effects."
            if route == "complete":
                source = db.execute("SELECT * FROM loop_recipe_turns WHERE loop_id=? AND turn=?",
                                    (loop_id, current["source_turn"])).fetchone()
                if not solo and (source is None or source["actor"] != "SUPERVISOR"
                        or not source["response_turn_key"] or not source["response_sha256"]
                        or json.loads(source["decision_json"])["route"] != "return"):
                    raise LoopContractError("LOOP_SUPERVISOR_RETURN_REQUIRED")
                if condition_evidence.keys() != conditions.keys():
                    missing = [issue(n, "condition_evidence", "missing") for n, key in enumerate(conditions, 1)
                               if key not in condition_evidence]
                    raise RequestReviewError("LOOP_COMPLETION_EVIDENCE_INCOMPLETE",
                                             missing or [issue(None, "condition_evidence", "unexpected_key")])
                verified_conditions = {}
                if solo:
                    for key, condition in conditions.items():
                        for ref, (created, evidence) in passed.items():
                            if created >= watch["created_at"] and receipt_matches(condition, evidence):
                                verified_conditions[key] = ref
                                break
                    if verified_conditions.keys() != conditions.keys():
                        raise RequestReviewError("LOOP_SOLO_CONDITION_TEST_REQUIRED",
                            [issue(n, "operation_refs", "matching_test_receipt_missing")
                             for n, key in enumerate(conditions, 1) if key not in verified_conditions])
                if contract_record and not project_completion_is_current(
                        db, contract_record, {"verified_conditions": verified_conditions}):
                    raise LoopContractError("LOOP_PROJECT_CANDIDATE_EVIDENCE_CHANGED")
            value = {"route": route, "result": summary, "next_instruction": next_instruction,
                     "condition_evidence": condition_evidence, "operation_refs": operation_refs,
                     "plan": {key: plan[key] for key in ("plan_id", "revision")} if plan else None,
                     "delay_seconds": delay, "required_capabilities": required_capabilities}
            if solo and route == "complete":
                value["verified_conditions"] = verified_conditions
            if solo:
                value["solo_no_progress"] = not fresh
            if progress_basis is not None:
                value["solo_progress_basis"] = progress_basis
            if blocked_reason:
                value["blocked_reason"] = blocked_reason
            if turn_review is not None:
                value["turn_review"] = turn_review
            if request_review is not None:
                value["request_review"] = request_review
                if procedures:
                    value["procedure_receipts"] = procedures
            if plan:
                stage_id = json.loads(plan["plan_json"]).get("active_stage_id")
                if stage_id:
                    value["active_stage_id"] = stage_id
            db.execute("UPDATE loop_recipe_turns SET decision_json=? WHERE loop_id=? AND turn=?",
                       (json.dumps(value), loop_id, turn))
        return self.status(loop_id)

    def due(self, limit=4):
        with self.store._readonly() as db:
            return [dict(row) for row in db.execute("""SELECT * FROM loop_recipe_turns
                WHERE due_at<=? ORDER BY due_at,watch_id LIMIT ?""", (time.time(), limit))]

    def hold_exact_route(self, row, reason):
        now = time.time()
        with self.store.transaction() as db:
            objective = self._objective(db, row["loop_id"])
            self._check_owner(db, objective)
            current = self._current(db, row["loop_id"])
            if (not current or current["state"] != "PREPARING" or current["due_at"] is None
                    or any(current[key] != row[key] for key in ("watch_id", "due_at"))):
                return "STALE"
            existing = db.execute("SELECT checks FROM loop_recipe_route_holds WHERE watch_id=?",
                                  (row["watch_id"],)).fetchone()
            checks = existing["checks"] + 1 if existing else 1
            db.execute("""INSERT INTO loop_recipe_route_holds(watch_id,reason,checks,checked_at)
                VALUES(?,?,?,?) ON CONFLICT(watch_id) DO UPDATE SET reason=excluded.reason,
                checks=excluded.checks,checked_at=excluded.checked_at""",
                       (row["watch_id"], reason, checks, now))
            db.execute("UPDATE loop_recipe_turns SET due_at=? WHERE watch_id=?",
                       (now + 15 if checks == 1 else None, row["watch_id"]))
        return reason

    def update(self, row, state, delay=None):
        now = time.time()
        with self.store.transaction() as db:
            changed = db.execute("""UPDATE loop_recipe_turns SET state=?,due_at=?
                          WHERE watch_id=? AND state=? AND due_at=?""",
                       (state, now + delay if delay is not None else None,
                        row["watch_id"], row["state"], row["due_at"])).rowcount
            if changed and state == "WATCHING" and row["state"] != "WATCHING":
                db.execute("""UPDATE delayed_send_watches
                    SET context_json=json_set(context_json,'$.loop_observation_deadline',?)
                    WHERE task_id=? AND generation=1 AND state='WATCHING' AND source_send_receipt=?
                      AND EXISTS (SELECT 1 FROM loop_recipe_solo WHERE loop_id=?)""",
                    (now + _SOLO_OBSERVATION_SECONDS, row["watch_id"], row["watch_operation_id"],
                     row["loop_id"]))
            if changed and state == "BLOCKED":
                db.execute("""UPDATE delayed_send_watches SET state='LOOP_BLOCKED'
                    WHERE task_id=? AND generation=1 AND state='WATCHING' AND source_send_receipt=?""",
                           (row["watch_id"], row["watch_operation_id"]))
            if changed and state != row["state"]:
                run_state = {"WATCHING": "ACTIVE", "UNKNOWN": "RECONCILING"}.get(state, state)
                block = "plan" if state == "WATCHING" else "resume"
                db.execute("""UPDATE loop_recipe_v2_runs SET state=?,current_block_id=?,
                    revision=revision+1,updated_at=? WHERE loop_id=?""",
                    (run_state, block, now, row["loop_id"]))

    @staticmethod
    def _wait_for_reviewed_response(db, sampled, current, turn_key, digest, turn_count):
        # ChatGPT can show a finished-looking reply while a tool call still
        # awaits consent. Only use a fresh reply read after the decision commit.
        binding = (current["watch_id"], current["watch_operation_id"])
        watch = db.execute("""SELECT json_extract(context_json,'$.solo_predecision_responses')
            FROM delayed_send_watches WHERE task_id=? AND generation=1
            AND state='WATCHING' AND source_send_receipt=?""", binding).fetchone()
        if watch is None:
            raise LoopContractError("LOOP_WATCH_RECEIPT_MISMATCH")
        seen = json.loads(watch[0] or "[]")
        decided_at_read = (sampled["decision_json"] is not None
                           and sampled["decision_json"] == current["decision_json"])
        # A renderer may keep the wrapper key when appending the final assistant
        # unit. A different digest alone could be an edit of the pending unit.
        fresh_response = all(
            digest != old_sha and (
                turn_key != old_key or
                (type(turn_count) is int and type(old_count) is int and turn_count > old_count)
            )
            for old_key, old_sha, old_count in seen
        )
        if decided_at_read and fresh_response:
            return None
        sample = [turn_key, digest, turn_count]
        if not decided_at_read and sample not in seen:
            seen.append(sample)
            db.execute("""UPDATE delayed_send_watches SET
                context_json=json_set(context_json,'$.solo_predecision_responses',json(?))
                WHERE task_id=? AND generation=1 AND state='WATCHING' AND source_send_receipt=?""",
                       (json.dumps(seen), *binding))
        # The Watch keeps its original deadline and polling cadence.
        db.execute("UPDATE loop_recipe_turns SET due_at=? WHERE watch_id=?",
                   (time.time() + 4, current["watch_id"]))
        return "WAITING_FOR_FINAL_RESPONSE" if current["decision_json"] else "WAITING_FOR_TURN_DECISION"

    def observe(self, row, *, turn_key, digest, turn_count=None, supervisor_return_evidence=None):
        with self.store.transaction() as db:
            objective = self._objective(db, row["loop_id"])
            self._check_owner(db, objective)
            current = self._current(db, row["loop_id"])
            if (current["watch_id"] != row["watch_id"] or current["state"] != "WATCHING"
                    or current["due_at"] != row["due_at"]):
                return "STALE"
            if objective["solo"] and _requires_request_review(json.loads(objective["conditions_json"])):
                waiting = self._wait_for_reviewed_response(db, row, current, turn_key, digest, turn_count)
                if waiting is not None:
                    return waiting
            decision = json.loads(current["decision_json"] or "null")
            route = decision["route"] if decision else "blocked"
            if objective["solo"] and route == "complete" and not decision.get("verified_conditions"):
                route = "blocked"
            contract_record = project_row(db, objective["work_id"])
            if contract_record and route == "complete" and not project_completion_is_current(db, contract_record, decision):
                route = "blocked"
                decision.update(route="blocked", blocked_reason="LOOP_PROJECT_CANDIDATE_EVIDENCE_CHANGED",
                                result="Candidate files changed after verification; completion was not recorded.")
                db.execute("UPDATE loop_recipe_turns SET decision_json=? WHERE watch_id=?",
                           (json.dumps(decision), row["watch_id"]))
            if supervisor_return_evidence is not None:
                if current["actor"] != "SUPERVISOR" or route != "return":
                    raise LoopContractError("LOOP_SUPERVISOR_RETURN_REQUIRED")
                if not db.execute("""UPDATE delayed_send_watches SET
                    context_json=json_set(context_json,'$.loop_supervisor_return_evidence',json(?))
                    WHERE task_id=? AND generation=1 AND state='WATCHING'
                      AND source_send_receipt=?""",
                    (json.dumps(supervisor_return_evidence), row["watch_id"],
                     row["watch_operation_id"])).rowcount:
                    raise LoopContractError("LOOP_WATCH_RECEIPT_MISMATCH")
            if (objective["solo"] and route in {"continue", "wait", "complete"}
                    and self.store.has_unresolved_unknown_claim(
                        db, objective["work_id"], objective["assignment_epoch"])):
                route = "blocked"
                decision["blocked_reason"] = "LOOP_SOLO_RECONCILIATION_REQUIRED"
                db.execute("UPDATE loop_recipe_turns SET decision_json=? WHERE watch_id=?",
                           (json.dumps(decision), row["watch_id"]))
            state = "BLOCKED" if route == "blocked" else "OBSERVED"
            db.execute("""UPDATE loop_recipe_turns SET state=?,due_at=NULL,response_turn_key=?,
                           response_sha256=? WHERE watch_id=?""", (state, turn_key, digest, row["watch_id"]))
            db.execute("""UPDATE delayed_send_watches SET state='LOOP_OBSERVED'
                          WHERE task_id=? AND generation=1 AND state='WATCHING'
                            AND source_send_receipt=?""", (row["watch_id"], row["watch_operation_id"]))
            if route == "complete":
                decision["receipt"] = {"watch_id": row["watch_id"], "response_turn_key": turn_key,
                                       "response_sha256": digest, "turn": row["turn"]}
                db.execute("UPDATE loop_recipe_objectives SET completion_json=? WHERE loop_id=?",
                           (json.dumps(decision), row["loop_id"]))
                db.execute("""UPDATE loop_recipe_v2_runs SET state='COMPLETED',
                          current_block_id='complete',revision=revision+1,updated_at=? WHERE loop_id=?""",
                           (time.time(), row["loop_id"]))
            elif route == "blocked":
                db.execute("""UPDATE loop_recipe_v2_runs SET state='BLOCKED',
                    current_block_id='resume',revision=revision+1,updated_at=? WHERE loop_id=?""",
                    (time.time(), row["loop_id"]))
            else:
                actor = {"handoff": "SUPERVISOR", "return": "MANAGER"}.get(route, row["actor"])
                busy = db.execute("SELECT 1 FROM loop_recipe_turns WHERE conversation_key=? AND due_at IS NOT NULL",
                                  (objective["manager_conversation_key" if actor == "MANAGER"
                                             else "supervisor_conversation_key"],)).fetchone()
                if busy:
                    # Keep the source receipt and retry the atomic transition on the existing cadence.
                    raise LoopContractError("LOOP_TARGET_BUSY")
                instruction = decision["next_instruction"]
                if supervisor_return_evidence is not None:
                    instruction += "\nAfter recording your decision, write a final reply in this chat."
                self._insert_turn(db, objective, turn=row["turn"] + 1, actor=actor,
                                  instruction=instruction, source_turn=row["turn"],
                                  delay=decision["delay_seconds"], deliver=True)
                db.execute("""UPDATE loop_recipe_v2_runs SET state='WAITING',
                    current_block_id='resume',revision=revision+1,updated_at=? WHERE loop_id=?""",
                    (time.time(), row["loop_id"]))
            return "OBSERVED"

    def reconcile_observed_send(self, row, watch, observed):
        context = watch["context"]
        operation_id = row["send_operation_id"]
        resource = f"rcc-instance:{context['instance_id']}:direct-tab:{context['watched_tab_id']}"
        evidence = {
            "kind": "LOOP_EXACT_USER_TURN_OBSERVED", "operation_id": operation_id,
            "watch_operation_id": row["watch_operation_id"], "turn": row["turn"],
            "conversation_key": row["conversation_key"], "instance_id": context["instance_id"],
            "session_id": context["watched_session_id"], "tab_id": context["watched_tab_id"],
            "window_id": context["watched_window_id"], "source_user_turn_key": observed["latestUserTurnKey"],
            "source_user_sha256": observed["latestUserSha256"], "observed_at_ms": observed["observedAt"],
        }
        with self.store.transaction() as db:
            objective = self._objective(db, row["loop_id"])
            self._check_owner(db, objective)
            current = self._current(db, row["loop_id"])
            if (current["watch_id"] != row["watch_id"] or current["state"] != "PREPARING"
                    or current["send_operation_id"] != operation_id):
                return False
            persisted = db.execute("""SELECT context_json FROM delayed_send_watches
                WHERE task_id=? AND generation=1 AND source_send_receipt=? AND state='WATCHING'""",
                (row["watch_id"], row["watch_operation_id"])).fetchone()
            if not persisted or json.loads(persisted["context_json"]) != context:
                return False
            original = db.execute("""SELECT 1 FROM operations WHERE operation_id=? AND work_id=?
                AND principal_id=? AND assignment_epoch=? AND capability='browser' AND target=?
                AND state='FINISHED' AND outcome='UNKNOWN' AND error=?""",
                (operation_id, objective["work_id"], objective["owner_principal_id"],
                 objective["assignment_epoch"], context["instance_id"], _UNCONFIRMED_SEND)).fetchone()
            dispatch = db.execute("""SELECT created_at FROM operation_effect_stages
                WHERE operation_id=? AND stage='DISPATCH_INTENT'""", (operation_id,)).fetchall()
            claims = db.execute("""SELECT resource_key FROM resource_claims
                WHERE operation_id=? AND work_id=? AND assignment_epoch=? AND unresolved=1""",
                (operation_id, objective["work_id"], objective["assignment_epoch"])).fetchall()
            if (not original or len(dispatch) != 1 or len(claims) != 1
                    or claims[0]["resource_key"] != resource
                    or evidence["observed_at_ms"] < dispatch[0]["created_at"] * 1000):
                return False
            db.execute("""UPDATE delayed_send_watches SET
                context_json=json_set(context_json,'$.loop_observed_send',json(?))
                WHERE task_id=? AND generation=1""", (json.dumps(evidence), row["watch_id"]))
            db.execute("""UPDATE resource_claims SET unresolved=0
                WHERE operation_id=? AND resource_key=?""", (operation_id, resource))
            self.store._event(db, "LOOP_SEND_RECONCILED", operation_id, evidence)
        return True

class LoopTurnRunner:
    def __init__(self, service, turns, snapshot):
        self.service = service
        self.turns = turns
        self.snapshot = snapshot
        self.node_recovery = NodeRecoveryLedger(turns.store)

    def _original(self, work, operation_id):
        try:
            return self.turns.store.get_operation_for(
                operation_id=operation_id, work_id=work.work_id,
                principal_id=work.owner_principal_id,
            )
        except KeyError:
            return None

    def _execute(self, work, operation_id, arguments, *, epoch, **guards):
        principal = Principal(work.owner_principal_id, "loop-turn", frozenset({"browser"}))
        return self.service.operations.run(principal=principal, work_id=work.work_id,
                                           operation_id=operation_id, capability="browser",
                                           arguments=arguments, expected_assignment_epoch=epoch, **guards)

    def run_once(self, *, limit=4):
        events = []
        for row in self.turns.due(limit):
            try:
                result = self.run_turn(row)
            except (KeyError, ValueError) as exc:
                if str(exc) == "LOOP_WORK_OWNER_OR_EPOCH_CHANGED":
                    self.turns.update(row, "BLOCKED")
                else:
                    self.turns.update(row, row["state"], 15)
                result = type(exc).__name__
            except Exception as exc:
                self.turns.update(row, row["state"], 15)
                result = type(exc).__name__
            events.append({"watch_id": row["watch_id"], "state": result})
        return events

    def run_turn(self, row):
        with self.turns.store._readonly() as db:
            objective = self.turns._objective(db, row["loop_id"])
            self.turns._check_owner(db, objective)
            current = self.turns._current(db, row["loop_id"])
            if current is None or any(current[key] != row[key] for key in ("watch_id", "state", "due_at")):
                return "STALE"
        if row["state"] == "PREPARING":
            return self._prepare(row, objective)
        watch = self._watch_binding(row, objective)
        if watch["state"] != "WATCHING":
            self.turns.update(row, "UNKNOWN" if watch["state"] == "UNKNOWN" else "BLOCKED")
            return watch["state"]
        if objective["solo"] and row["state"] == "WATCHING":
            deadline = watch["context"].get("loop_observation_deadline")
            if deadline is None:
                with self.turns.store._readonly() as db:
                    receipt = db.execute("SELECT created_at FROM operations WHERE operation_id=?",
                                         (row["watch_operation_id"],)).fetchone()
                if receipt:
                    deadline = receipt["created_at"] + _SOLO_OBSERVATION_SECONDS
            if deadline is not None and time.time() >= deadline:
                self.turns.update(row, "MEASUREMENT_UNVERIFIED")
                return "MEASUREMENT_UNVERIFIED"
        # Reuse the delayed Watch's exact RCC stop observation, then persist
        # CHECK/RECHECK on the existing node-recovery ledger. Neither step sends
        # a message, reloads a tab, or replaces the Manager.
        recovery = self.service._recover_if_stopped(watch)
        if recovery.get("status") in {"RECOVERY_NEEDED", "RECOVERY_ALREADY_REPORTED"} \
                or watch["context"].get("recovery_needed"):
            self._check_recovery(row, objective)
        if (objective["solo"] and row["send_operation_id"]
                and all(watch["context"].get("watched_" + key) for key in ("session_id", "tab_id", "window_id"))
                and not watch["context"].get("solo_procedure_receipts")):
            def received(observation):
                record_received_wake(self.turns.store, row, watch, observation)
            observed = self.service._response_for(watch, on_verified_wake=received)
        else:
            observed = self.service._response_for(watch)
        if observed and observed["response_complete"] and observed["input_ready"]:
            return self.turns.observe(
                current, turn_key=observed["response_turn_key"], digest=observed["response_sha256"],
                turn_count=observed.get("response_turn_count"))
        evidence = self._supervisor_return_evidence(current, watch, objective)
        if evidence:
            digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
            return self.turns.observe(current, turn_key=evidence["turn_key"], digest=digest,
                                      supervisor_return_evidence=evidence)
        self.turns.update(row, "WATCHING", 4)
        return "WATCHING"

    def _supervisor_return_evidence(self, turn, watch, objective):
        decision = json.loads(turn["decision_json"] or "{}")
        if turn["actor"] != "SUPERVISOR" or decision.get("route") != "return":
            return None
        context = watch["context"]
        send_id = turn["send_operation_id"]
        source_sha = context.get("source_user_sha256") or ""
        conversation = turn["conversation_key"]
        instance = context["instance_id"]
        if (not send_id or context.get("source_proof_kind") != "BCT_PLANNED_SOURCE_SEND"
                or not re.fullmatch(r"[a-f0-9]{64}", source_sha)
                or context.get("source_send_sha256") != source_sha):
            return None
        work = self.turns.store.get_work(objective["work_id"])
        receipt = self._original(work, send_id)
        if not receipt or receipt.state != OperationState.FINISHED:
            return None
        direct = (receipt.outcome == Outcome.APPLIED
                  and all(receipt.evidence.get(key) == value for key, value in {
                    "command": "send-to-tab", "host_request_id": send_id,
                    "instance_id": instance, "conversation_key": conversation,
                    "source_message_sha256": source_sha,
                }.items()))
        attachment = loop_observed_send_binding(context) if receipt.outcome == Outcome.UNKNOWN else None
        if not direct and not attachment:
            return None
        observed = (self.service.latest(instance_id=instance, conversation_key=conversation,
                                        expected_attachment=attachment)
                    if attachment else self.service.latest(instance_id=instance, conversation_key=conversation))
        if attachment and not loop_observed_send_matches(context, observed):
            return None
        turn_key = observed.get("completedLatestUserTurnKey")
        user_turn_key = observed.get("latestUserTurnKey")
        if (observed.get("ok") is not True or observed.get("conversationKey") != conversation
                or observed.get("generating") is not False
                or not isinstance(turn_key, str) or not turn_key.strip()
                or not isinstance(user_turn_key, str) or not user_turn_key.strip()
                or observed.get("latestUserSha256") != source_sha
                or observed.get("latestUserTextOccurrenceCount") != 1):
            return None
        return {"kind": "RCC_COMPLETED_TURN_WITH_SAVED_SUPERVISOR_RETURN",
                "conversation_key": conversation, "turn_key": turn_key,
                "source_user_turn_key": user_turn_key, "source_user_sha256": source_sha,
                "send_operation_id": send_id, "watch_operation_id": turn["watch_operation_id"],
                "decision_sha256": hashlib.sha256(turn["decision_json"].encode()).hexdigest()}

    def _check_recovery(self, row, objective):
        work = self.turns.store.get_work(objective["work_id"])
        case_id = self.turns.recovery_case_id(row["loop_id"], row["turn"])
        previous = self.node_recovery.get(work=work, case_id=case_id)
        latest = previous.get("latest_check") if previous else None
        # One automatic CHECK and one RECHECK are enough to identify a stable
        # failure. Further recovery remains an explicit Manager/operator choice.
        if latest and (latest["kind"] == "RECHECK"
                       or time.time() - latest["created_at"] < 4):
            return
        snapshot = self.snapshot()
        view = status_view(snapshot if "monitor" in snapshot else {"monitor": snapshot}, "node")
        evidence = observe_node(view, row["conversation_key"])
        self.node_recovery.check(
            work=work, case_id=case_id, task_id=objective["task_id"],
            conversation_key=row["conversation_key"], evidence=evidence,
            kind="RECHECK" if latest else "CHECK",
        )

    def _watch_binding(self, row, objective):
        watch = self.service.ledger.get(row["watch_id"], 1)
        if not watch or watch["source_send_receipt"] != row["watch_operation_id"]:
            raise LoopContractError("LOOP_WATCH_RECEIPT_MISMATCH")
        watch["context"] = json.loads(watch.pop("context_json"))
        context = watch["context"]
        if (watch["conversation_key"] != row["conversation_key"]
                or context["work_id"] != objective["work_id"]
                or context["assignment_epoch"] != objective["assignment_epoch"]
                or context["principal_id"] != objective["owner_principal_id"]
                or context.get("execution_path") != "LOOP"
                or context.get("source_send_operation_id") != (row["send_operation_id"] or None)):
            raise LoopContractError("LOOP_WATCH_BINDING_MISMATCH")
        return watch

    def register_initial_watch(self, loop_id, target):
        with self.turns.store._readonly() as db:
            objective = self.turns._objective(db, loop_id)
            self.turns._check_owner(db, objective)
            row = self.turns._current(db, loop_id)
        if (row and row["turn"] == 1 and row["state"] == "PREPARING"
                and row["actor"] == "MANAGER" and not row["send_operation_id"]
                and row["conversation_key"] == target["conversation_key"]):
            return self._prepare(row, objective, initial_target=target)
        return "LOOP_FIRST_WATCH_NOT_PREPARING"

    def _prepare(self, row, objective, *, initial_target=None):
        from bct.loop_self_dispatch import LoopSelfDispatcher

        work = self.turns.store.get_work(objective["work_id"])
        conversation = row["conversation_key"]
        watch = self._original(work, row["watch_operation_id"])
        if watch and self._check_receipt(row, watch) != "APPLIED":
            return "WATCH_RECEIPT_PENDING_OR_HELD"
        send_id = row["send_operation_id"]
        sent = self._original(work, send_id) if send_id else None
        if sent or (watch and not send_id):
            if not watch:
                raise LoopContractError("LOOP_WATCH_RECEIPT_MISMATCH")
            binding = self._watch_binding(row, objective)
            if sent and sent.outcome == Outcome.UNKNOWN and sent.error == _UNCONFIRMED_SEND:
                if not self._reconcile_unknown_send(row, binding):
                    self.turns.update(row, "PREPARING", 15)
                    return "SEND_RECEIPT_PENDING_OR_HELD"
            elif sent and self._check_receipt(row, sent) != "APPLIED":
                return "SEND_RECEIPT_PENDING_OR_HELD"
            if not self._verify_initial_source(row, objective, binding):
                return "LOOP_INITIAL_USER_INSTRUCTION_MISMATCH"
            self.turns.update(row, "WATCHING", 0)
            return "WATCHING"
        with self.turns.store._readonly() as db:
            self.turns._check_topology(db, objective)
            if (send_id and objective["solo"] and self.turns.store.has_unresolved_unknown_claim(
                    db, objective["work_id"], objective["assignment_epoch"])):
                self.turns.update(row, "PREPARING", 15)
                return "LOOP_SOLO_RECONCILIATION_REQUIRED"
        NodeRecoveryLedger(self.turns.store).assert_send_allowed(
            work_id=work.work_id, conversation_key=conversation,
        )
        # The route comes from fresh RCC state, independently of advisory Node Info.
        try:
            target = initial_target or LoopSelfDispatcher.exact_route(
                self.snapshot(), conversation, require_idle=bool(send_id),
            )
        except LoopStateError as exc:
            if objective["solo"]:
                return self.turns.hold_exact_route(row, str(exc))
            raise
        message = ""
        if row["send_operation_id"]:
            message = (
                f"LOOP {row['loop_id']} | Work {work.work_id} | Task {objective['task_id']} "
                f"| Turn {row['turn']} | Role {row['actor']}\n"
                f"Read bct_loop_recipe(action='status', loop_id='{row['loop_id']}') first. "
                "Compare this turn's instruction, the original request, overall plan and "
                "completion conditions with the previous turn's result and receipts. "
                "Follow planning_guidance from status. Keep the same plan_id across turns for "
                "the same deliverable. Execute an actionable step, compare the actual output to "
                "the plan, and save a decision following planning_guidance before ending your response. "
                "For save_plan and decide, supply the current turn and your conversation key "
                "from status. If the turn is still PREPARING, reread status once it is WATCHING.\n\n"
                + row["instruction"]
            )
        arguments = {
            "command": "send-delayed-message", "task_id": row["watch_id"],
            "instance_id": target["instance_id"], "conversation_key": conversation,
            "manager_conversation_key": conversation, "manager_instance_id": target["instance_id"],
            "execution_path": "LOOP", "exclusive_conversation_watch": True,
            "watched_session_id": target["session_id"], "watched_tab_id": target["tab_id"],
            "watched_window_id": target["window_id"],
        }
        if message:
            arguments.update(planned_send_operation_id=row["send_operation_id"], planned_send_text=message)
        if watch is None:
            watch = self._execute(work, row["watch_operation_id"], arguments,
                                  epoch=objective["assignment_epoch"])
            if self._check_receipt(row, watch) != "APPLIED":
                return "WATCH_RECEIPT_PENDING_OR_HELD"
        stored_watch = self._watch_binding(row, objective)
        if stored_watch["state"] != "WATCHING":
            raise LoopContractError("LOOP_WATCH_RECEIPT_MISMATCH")
        if not self._verify_initial_source(row, objective, stored_watch):
            return "LOOP_INITIAL_USER_INSTRUCTION_MISMATCH"
        if message:
            context = stored_watch["context"]
            if context.get("source_send_sha256") != _rcc_submitted_text_sha256(message):
                raise LoopContractError("LOOP_WATCH_PAYLOAD_MISMATCH")
            if any(context.get("watched_" + field) != target[field]
                   for field in ("session_id", "tab_id", "window_id")):
                raise LoopContractError("LOOP_WATCH_ATTACHMENT_CHANGED")
            try:
                sent = self._execute(work, send_id, {
                    "command": "send-message", **target, "text": message,
                }, epoch=objective["assignment_epoch"],
                    require_clear_unknown_claims=bool(objective["solo"]))
            except PreconditionError as exc:
                if str(exc) != "LOOP_SOLO_RECONCILIATION_REQUIRED":
                    raise
                self.turns.update(row, "PREPARING", 15)
                return str(exc)
            if self._check_receipt(row, sent) != "APPLIED":
                return "SEND_RECEIPT_PENDING_OR_HELD"
        self.turns.update(row, "WATCHING", 0)
        return "WATCHING"

    def _reconcile_unknown_send(self, row, watch):
        if watch["state"] != "WATCHING":
            return False
        ctx = watch["context"]
        if loop_observed_send_binding(ctx):
            return True
        attachment = (ctx.get("watched_session_id"), ctx.get("watched_tab_id"),
                      ctx.get("watched_window_id"))
        source = ctx.get("source_send_sha256") or ""
        if (not all(attachment) or ctx.get("source_proof_kind") != "BCT_PLANNED_SOURCE_SEND"
                or not re.fullmatch(r"[a-f0-9]{64}", source)
                or source != ctx.get("source_user_sha256") or source == ctx.get("baseline_user_sha")):
            return False
        observed = self.service.latest(instance_id=ctx["instance_id"],
                                       conversation_key=row["conversation_key"],
                                       expected_attachment=attachment)
        user_key = observed.get("latestUserTurnKey")
        if (observed.get("ok") is not True or observed.get("conversationKey") != row["conversation_key"]
                or (observed.get("tabId"), observed.get("windowId")) != attachment[1:]
                or observed.get("latestUserSha256") != source
                or type(observed.get("latestUserTextOccurrenceCount")) is not int
                or observed["latestUserTextOccurrenceCount"] != 1
                or not isinstance(user_key, str) or not user_key.strip()
                or type(observed.get("observedAt")) is not int):
            return False
        return self.turns.reconcile_observed_send(row, watch, observed)

    def _verify_initial_source(self, row, objective, watch):
        if row["turn"] != 1:
            if row["source_turn"] != 1 or row["send_operation_id"]:
                return True
            with self.turns.store._readonly() as db:
                previous = db.execute("""SELECT response_turn_key FROM loop_recipe_turns
                                       WHERE loop_id=? AND turn=1""", (row["loop_id"],)).fetchone()
            if previous and previous["response_turn_key"]:
                return True
        context = watch["context"]
        if (context.get("source_proof_kind") == "RCC_PREARM_USER_TURN"
                and context.get("source_user_turn_key")
                and context.get("source_user_sha256")
                    == _rcc_submitted_text_sha256(objective["instruction_text"])):
            return True
        recovery = getattr(getattr(self.service, "browser_feature", None), "solo_start_recovery", None)
        if recovery and objective["solo"]:
            work = self.turns.store.get_work(objective["work_id"])
            resumed = recovery.for_instruction(work, objective["instruction_text"])
            if resumed and recovery.watch_matches(resumed, context):
                record_watch_receipts(self.turns.store, row, startup_receipts(resumed))
                return True
        self.turns.update(row, "BLOCKED")
        return False

    def _check_receipt(self, row, receipt):
        if receipt.outcome == Outcome.APPLIED:
            return "APPLIED"
        if receipt.outcome in {Outcome.FAILED, Outcome.NOT_APPLIED}:
            self.turns.update(row, "BLOCKED")
        else:
            self.turns.update(row, row["state"], 15)
        return "HELD"
