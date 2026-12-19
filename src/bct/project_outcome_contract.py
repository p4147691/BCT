"""Opt-in project admission fence for the declarative solo workflow."""
import hashlib
import json
import re
from pathlib import Path

from .core.models import AuthorizationError
from .loop_recipe_contracts import LoopContractError


def normalize_contract(work, value, conditions, solo, has_initial_plan):
    if value is None:
        return None
    if (not solo or not has_initial_plan or not isinstance(value, dict)
            or not {"candidate_root", "protected_requirements", "outcome_requirements"} <= value.keys()
            or set(value) - {"candidate_root", "experiment_root", "protected_requirements", "outcome_requirements"}
            or len(work.roots) != 1):
        raise LoopContractError("LOOP_PROJECT_CONTRACT_INVALID")
    def root(name):
        raw = value.get(name)
        if raw is None and name == "experiment_root":
            return None
        if (not isinstance(raw, str) or not raw or len(raw) > 200
                or any(not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}", part)
                       or part.endswith(".") for part in raw.split("/"))):
            raise LoopContractError("LOOP_PROJECT_ROOT_INVALID")
        anchor = Path(work.roots[0]).resolve()
        lexical = anchor / raw
        resolved = lexical.resolve()
        if resolved != lexical or not resolved.is_relative_to(anchor) or resolved == anchor:
            raise LoopContractError("LOOP_PROJECT_ROOT_INVALID")
        return str(resolved)
    candidate, experiment = root("candidate_root"), root("experiment_root")
    if experiment and (Path(experiment).is_relative_to(candidate) or Path(candidate).is_relative_to(experiment)):
        raise LoopContractError("LOOP_PROJECT_EXPERIMENT_MUST_BE_ISOLATED")
    def partition(name):
        ids = value.get(name)
        if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) or i not in conditions for i in ids)
                or len(ids) != len(set(ids))):
            raise LoopContractError("LOOP_PROJECT_REQUIREMENTS_INVALID")
        return sorted(ids)
    protected, outcome = partition("protected_requirements"), partition("outcome_requirements")
    if (set(protected) & set(outcome) or set(protected + outcome) != conditions.keys()
            or any(not isinstance(c, dict) or c.get("test_kind") != "file_sha256" for c in conditions.values())
            or len({c.get("test_target") for c in conditions.values()}) != len(conditions)):
        raise LoopContractError("LOOP_PROJECT_REQUIREMENTS_INVALID")
    return {"candidate_root": candidate, "experiment_root": experiment,
            "protected_requirements": protected, "outcome_requirements": outcome}


def project_row(db, work_id):
    if not db.execute("SELECT 1 FROM loop_project_contracts WHERE work_id=?", (work_id,)).fetchone():
        return None
    return db.execute("""SELECT p.*, r.state AS run_state, c.manager_conversation_key, c.network_project_id
        FROM loop_project_contracts p JOIN loop_recipe_v2_runs r USING(loop_id)
        JOIN loop_recipe_v2_contexts c USING(loop_id) WHERE p.work_id=?""", (work_id,)).fetchone()


def save_project_contract(db, work, loop_id, contract, *, created):
    row = project_row(db, work.work_id)
    if row:
        if row["loop_id"] != loop_id or json.loads(row["contract_json"]) != contract:
            raise LoopContractError("LOOP_PROJECT_CONTRACT_IMMUTABLE")
        return
    if contract is None:
        return
    if not created or db.execute("""SELECT 1 FROM operations
            WHERE work_id=? AND (state<>'FINISHED' OR outcome='UNKNOWN')""", (work.work_id,)).fetchone():
        raise LoopContractError("LOOP_PROJECT_CONTRACT_REQUIRES_NEW_QUIET_WORK")
    if db.execute("SELECT 1 FROM loop_recipe_v2_runs WHERE work_id=? AND loop_id<>?",
                  (work.work_id, loop_id)).fetchone():
        raise LoopContractError("LOOP_PROJECT_CONTRACT_REQUIRES_NEW_QUIET_WORK")
    db.execute("INSERT INTO loop_project_contracts VALUES (?,?,?,?,?)",
               (work.work_id, loop_id, work.owner_principal_id, work.assignment_epoch, json.dumps(contract)))


def _within(path, roots):
    if not isinstance(path, (str, Path)) or not path:
        return False
    try:
        lexical = Path(path)
        actual = lexical.resolve()
        return lexical.is_absolute() and any(actual.is_relative_to(root) for root in roots)
    except (OSError, ValueError):
        return False


def grant_project_operation(db, work_id, principal_id, epoch, auth_source, operation_id, capability, arguments):
    row = project_row(db, work_id)
    if row is None:
        return
    if (principal_id, epoch) != (row["owner_principal_id"], row["assignment_epoch"]):
        raise AuthorizationError("LOOP_PROJECT_OWNER_OR_EPOCH_CHANGED")
    args = arguments or {}
    contract = json.loads(row["contract_json"])
    roots = [Path(contract[key]) for key in ("candidate_root", "experiment_root") if contract[key]]
    if capability == "read" and args.get("operation", "file") == "file" and _within(args.get("path"), roots):
        return
    if capability == "write" and _within(args.get("path"), roots):
        turn = db.execute("""SELECT state, decision_json FROM loop_recipe_turns WHERE loop_id=?
                          ORDER BY turn DESC LIMIT 1""", (row["loop_id"],)).fetchone()
        if (row["run_state"] not in {"COMPLETED", "SUPERSEDED"}
                and turn and turn["state"] == "WATCHING"
                and json.loads(turn["decision_json"] or "{}").get("route") != "complete"):
            return
    if capability == "test" and args.get("kind") == "file_sha256":
        cwd, targets = args.get("cwd"), args.get("targets")
        pins = args.get("source_files")
        if (_within(cwd, roots) and isinstance(targets, list) and len(targets) == 1
                and isinstance(targets[0], str) and isinstance(pins, dict) and set(pins) == set(targets)):
            scoped = [r for r in roots if _within(cwd, [r])]
            if _within(Path(cwd) / targets[0], scoped):
                return
    # The normal Loop-owned control plane is separate from project work effects.
    # Its exact existing reservation IDs and conversation binding cannot be widened by an app event.
    if capability == "browser" and auth_source == "loop-turn":
        turn = db.execute("""SELECT * FROM loop_recipe_turns WHERE loop_id=? AND state='PREPARING'
                      AND (watch_operation_id=? OR send_operation_id=?)""",
                      (row["loop_id"], operation_id, operation_id)).fetchone()
        if turn and args.get("conversation_key") == row["manager_conversation_key"]:
            if (operation_id == turn["watch_operation_id"] and args.get("command") == "send-delayed-message"
                    and args.get("task_id") == turn["watch_id"] and args.get("execution_path") == "LOOP"):
                return
            if operation_id == turn["send_operation_id"] and args.get("command") == "send-message":
                return
    if capability == "conversation_network_update" and row["loop_id"].startswith("loop-run-"):
        suffix = row["loop_id"][len("loop-run-"):]
        if (operation_id == f"loop-project-op-{suffix}" and args.get("operation") == "project-upsert"
                and args.get("project_id") == row["network_project_id"]):
            return
        if (operation_id == f"loop-manager-op-{suffix}" and args.get("operation") == "membership-assign"
                and (args.get("project_id") or args.get("project")) == row["network_project_id"]
                and args.get("conversation_key") == row["manager_conversation_key"]
                and args.get("role_tags") == ["Manager"]):
            return
    raise AuthorizationError("LOOP_PROJECT_EFFECT_NOT_ALLOWED")


def candidate_test_receipt(contract, operation, evidence, *, check_current=False):
    if contract is None:
        return True
    try:
        candidate = Path(contract["candidate_root"])
        if Path(operation["target"]).resolve() != candidate:
            return False
        if not check_current:
            return True
        pins = evidence.get("source_files")
        if not isinstance(pins, dict) or len(pins) != 1:
            return False
        leaf, expected = next(iter(pins.items()))
        path = (candidate / leaf).resolve()
        if not path.is_relative_to(candidate) or path.stat().st_size > 64 * 1024 * 1024:
            return False
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == expected
    except (OSError, ValueError):
        return False


def project_completion_is_current(db, row, decision):
    contract = json.loads(row["contract_json"])
    if db.execute("""SELECT 1 FROM operations WHERE work_id=? AND capability='write'
                     AND (state<>'FINISHED' OR outcome='UNKNOWN')""", (row["work_id"],)).fetchone():
        return False
    proofs = decision.get("verified_conditions") or {}
    if set(proofs) != set(contract["protected_requirements"] + contract["outcome_requirements"]):
        return False
    for operation_id in proofs.values():
        operation = db.execute("""SELECT target,evidence_json FROM operations WHERE operation_id=?
                     AND work_id=? AND principal_id=? AND assignment_epoch=? AND capability='test'
                     AND state='FINISHED' AND outcome='APPLIED'""",
                     (operation_id, row["work_id"], row["owner_principal_id"], row["assignment_epoch"])).fetchone()
        if not operation or not candidate_test_receipt(
                contract, operation, json.loads(operation["evidence_json"]), check_current=True):
            return False
    return True
