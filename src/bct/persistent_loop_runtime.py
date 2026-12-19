"""Loop-only runtime ports and external-effect coordinator.

The coordinator composes existing BCT browser operations without changing
their implementations.  Durable Loop state is always staged before Watch or
message effects.  A repeated continuation ID returns its existing state and
never replays either effect.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable, Coroutine

from bct.core.models import PreconditionError, Principal
from bct.loop_recipe_contracts import LoopContractError
from bct.loop_evidence import file_pins, is_file_test_kind
from bct.loop_review_receipts import RequestReviewError, issue
from bct.loop_recipe_flow import LinkKind
from bct.loop_self_dispatch import LoopSelfDispatcher
from bct.loop_solo_origin import SoloOrigins, peer_access_denied
from bct.loop_solo_start import SOLO_START_GUIDANCE, missing_solo_start_fields
from bct.loop_source_capture import (SoloSourceCapture, entry_run_suffix, record_completion_rejection, record_solo_start_missing, replacement_observation,
                                     retained_first_submit, unready_peer_user_hash)
from bct.loop_store import LoopStateError
from bct.persistent_loop_commands import PersistentLoopCommands
from bct.loop_turns import EVIDENCE_PLAN_PROTOCOL, REQUEST_REVIEW_PROTOCOL, LoopTurnRunner, LoopTurns
from bct.send_delayed_message import SendDelayedMessageService, _rcc_submitted_text_sha256


CapabilityExecutor = Callable[..., Coroutine[Any, Any, dict[str, Any]]]

LOOP_OUTPUT_CONTRACT = (
    "[LOOP NEXT LINK]\n"
    "End with exactly one route: NEXT TASK — SELF: <one next instruction> "
    "or NEXT TASK — MANAGER: <return result>. In this Loop, MANAGER means the "
    "other bound endpoint (A to Supervisor, or Supervisor to A)."
)

# The existing conversation-network contract reserves the exact ``Supervisor``
# tag for one unassigned global Chain supervisor.  A persistent Loop owns a
# separate, scoped endpoint, so its advisory Node Info tag must also be
# separate.  This keeps the existing Chain role rules unchanged while allowing
# each Loop network to contain its own supervisor endpoint.
LOOP_SUPERVISOR_ROLE = "Loop Supervisor"

_UUID = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")
_SOLO_REPLACEMENT_WAIT = 20.0
_SOLO_REPLACEMENT_INTERVAL = 1.5
_SOLO_ROSTER_WAIT = 2.0
_SOLO_ROSTER_RECHECKS = 2


def loop_delivery_text(text: str) -> tuple[str, bool]:
    body = str(text or "").strip()
    if not body:
        raise LoopContractError("LOOP_HANDOFF_TEXT_REQUIRED")
    if "NEXT TASK — SELF:" in body and "NEXT TASK — MANAGER:" in body:
        return body, False
    return body + "\n\n" + LOOP_OUTPUT_CONTRACT, True


@dataclass(frozen=True)
class PersistentLoopRuntime:
    bct: Any
    principal: Principal
    status_provider: Callable[[], dict[str, Any]] | None
    make_executor: Callable[[str], CapabilityExecutor]
    solo_origins: SoloOrigins = field(default_factory=SoloOrigins, repr=False, compare=False)


class PersistentLoopCoordinator:
    """Join the state-only Loop kernel to unchanged BCT Watch/transport."""

    _DELIVERED = {"SELF_SENT", "RETURNED_TO_MANAGER", "COLLECTED_BY_SUPERVISOR"}
    _NOT_APPLIED = {"MANAGER_DECISION_REQUIRED", "CANCELLED", "SUPERSEDED"}

    def __init__(self, runtime: PersistentLoopRuntime):
        self.runtime = runtime
        self.commands = PersistentLoopCommands(
            runtime.bct.store, principal_id=runtime.principal.principal_id,
        )

    def _receipt(self, *, work: Any, operation_id: str,
                 capability: str) -> dict[str, Any] | None:
        """Read one exact owned receipt before considering an external effect."""
        from bct.core.models import ConflictError
        try:
            metadata = self.runtime.bct.store.get_operation_metadata_for(
                operation_id=operation_id, work_id=work.work_id,
                principal_id=work.owner_principal_id,
            )
            if metadata.get("capability") != capability:
                raise LoopContractError("LOOP_SUPERVISOR_RECEIPT_CAPABILITY_MISMATCH")
            value = self.runtime.bct.store.get_operation_for(
                operation_id=operation_id, work_id=work.work_id,
                principal_id=work.owner_principal_id,
            ).as_dict()
            value["duplicate"] = True
            return value
        except KeyError:
            return None
        except ConflictError as exc:
            raise LoopContractError("LOOP_SUPERVISOR_RECEIPT_FOREIGN") from exc

    def verify_topology_endpoints(self, manager_conversation_key: str,
                                  supervisor_conversation_key: str) -> dict[str, Any]:
        """Verify exact live A/S identities before a new Loop is recorded."""
        if self.runtime.status_provider is None:
            raise LoopContractError("LOOP_FRESH_STATUS_REQUIRED")
        from bct.node_recovery import observe_node
        from bct.status_views import status_view
        node_view = status_view(self.runtime.status_provider(), "node")
        manager = observe_node(node_view, manager_conversation_key)
        if manager.get("result") != "OK":
            raise LoopContractError("LOOP_MANAGER_IDENTITY_UNVERIFIED")
        supervisor = observe_node(node_view, supervisor_conversation_key)
        if supervisor.get("result") != "OK":
            raise LoopContractError("LOOP_SUPERVISOR_PREPARATION_REQUIRED")
        return {"manager": manager, "supervisor": supervisor,
                "effects": "NONE_READ_ONLY"}

    async def _start_roster(self, *, solo=False, capture=None, phase="initial"):
        from bct.monitor_runtime import wait_for_rcc_probes
        from bct.status_views import status_view

        if not self.runtime.status_provider:
            if capture:
                capture.roster_read(phase, {}, [], "REJECTED", "LOOP_FRESH_STATUS_REQUIRED")
            raise LoopContractError("LOOP_FRESH_STATUS_REQUIRED")
        cohort = None
        clock = asyncio.get_running_loop()
        # A second reader may win the pipe again after the first finishes.
        # Only the new full snapshot is eligible for source discovery.
        for attempt in range(_SOLO_ROSTER_RECHECKS + 1):
            try:
                snapshot = await asyncio.to_thread(self.runtime.status_provider)
            except Exception:
                if capture:
                    capture.roster_read(phase, {}, [], "REJECTED", "STATUS_PROVIDER_ERROR")
                raise
            view = status_view(snapshot, "node")
            roster = view.get("current_nodes", {})
            rcc = status_view(snapshot, "rcc").get("rcc")
            rows = rcc.get("instances") if isinstance(rcc, dict) else None
            instances = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
            unavailable = [row for row in instances if row.get("state") != "OPEN" or row.get("cached") is True]
            sessions = {row["instance_id"]: row.get("session_id") for row in instances
                        if isinstance(row.get("instance_id"), str) and row["instance_id"]}
            identified = isinstance(rows, list) and len(sessions) == len(rows)
            observation = roster.get("observation") or {}
            fresh = observation.get("state") == "FRESH"
            missing = roster.get("unavailable_instances")
            complete_inventory = (identified and observation.get("reported_instance_count") == len(instances)
                                  and observation.get("fresh_instance_count") == len(instances) - len(unavailable))
            if cohort is not None and (not identified or sessions.keys() != cohort.keys()
                    or any(session and sessions.get(key) != session for key, session in cohort.items())):
                decision = "INSTANCE_OR_SESSION_CHANGED"
            elif (fresh and not unavailable and (cohort is None or complete_inventory)
                  and (type(missing) is int and missing == 0 or missing is None and cohort is None)):
                decision = "ACCEPTED"
            elif (solo and attempt < _SOLO_ROSTER_RECHECKS and complete_inventory
                  and observation.get("state") in ("FRESH", "UNAVAILABLE")
                  and type(missing) is int and missing == len(unavailable) > 0
                  and all(row.get("cached") is True and row.get("error") == "PROBE_IN_PROGRESS"
                          for row in unavailable)):
                decision = "WAIT_FOR_PROBE"
            else:
                decision = "REJECTED"
            entry = capture.roster_read(phase, roster, unavailable, decision, view.get("reason")) if capture else None
            if decision == "ACCEPTED":
                break
            if decision != "WAIT_FOR_PROBE":
                raise LoopContractError("LOOP_START_SOURCE_UNAVAILABLE")
            if cohort is None:
                deadline = clock.time() + _SOLO_ROSTER_WAIT
            cohort = sessions
            remaining = deadline - clock.time()
            finished = remaining > 0 and await asyncio.to_thread(
                wait_for_rcc_probes, {row["instance_id"] for row in unavailable}, remaining)
            if entry is not None:
                entry["overlap_wait_finished"] = finished
            if not finished:
                raise LoopContractError("LOOP_START_SOURCE_UNAVAILABLE")
        keys = {node.get("conversation_uuid") for node in roster.get("items", [])
                if node.get("status") == "CONFIRMED" and node.get("source") == "RCC_FRESH"
                and not node.get("connection", {}).get("disconnected", True)
                and _UUID.fullmatch(node.get("conversation_uuid") or "")}
        if len(keys) > 24:
            raise LoopContractError("LOOP_START_SOURCE_TOO_MANY_CHATS")
        return snapshot, keys

    async def resolve_start_manager(self, instruction: str, *, capture=None, solo=False,
                                    confirmation_work=None, origin=None) -> tuple[dict, str, str]:
        """Bind one live RCC user turn by exact text, independent of tab focus."""
        from bct.integrations.rcc import RelayEffectUnknown, RelayUnavailable

        snapshot, keys = await self._start_roster(solo=solo, capture=capture)
        operations = self.runtime.bct.operations
        service = SendDelayedMessageService(
            store=self.runtime.bct.store, operations=operations,
            browser_feature=operations._features["browser"],
        )
        app_link = r"^\[\$bct-control\]\\?\(app\\?://asdk_app_6ac3a06ea58c819195b90feb131b6da5\\?\)\s+"
        app_name = r"^@?BCT Control\s+"
        body = re.sub(f"{app_link}|{app_name}", "", instruction, count=1)
        body = body.replace("\r\n", "\n").replace("\r", "\n")
        # The ChatGPT app mention is a label in the RCC DOM. Inline code loses
        # its delimiters and RCC's block walk can add a newline at paragraphs.
        rendered = re.sub(r"(?<!`)`([^`\n]+)`(?!`)", r"\1", body)
        paragraphs = re.sub(r"(?<!\n)\n\n(?!\n)", "\n\n\n", rendered)
        candidates = (instruction, body, "BCT Control " + body, rendered,
                      "BCT Control " + rendered, paragraphs, "BCT Control " + paragraphs)
        texts = {_rcc_submitted_text_sha256(value): value for value in candidates}
        rejections = []
        nonmatching_observations = 0
        waiting = {}

        def read_exact(key, pinned_target=None, position=None):
            capture_target = False
            exclusion_only = False
            on_read_error = partial(capture.candidate_read_error, position) if capture and position is not None else None
            try:
                try:
                    target = LoopSelfDispatcher.exact_route(snapshot, key, require_idle=False)
                except LoopStateError as exc:
                    if not solo or pinned_target is not None or str(exc) != "LOOP_NODE_NOT_EXACT_IDLE":
                        raise
                    exclusion_only = True
                    target = LoopSelfDispatcher.source_observation_attachment(snapshot, key)
                    if capture:
                        capture.scan_event(position, "READ_UNREADY_ATTACHMENT")
                if pinned_target is not None and target != pinned_target:
                    raise LoopContractError("LOOP_START_SOURCE_REPLACEMENT_CHANGED")
                verify_progress = origin is not None and key == origin.target["conversation_key"]
                if verify_progress and target != origin.target:
                    raise LoopContractError("LOOP_SOLO_ORIGIN_CHANGED")
                capture_target = capture is not None and capture.begin_read(target)
                observed = service.latest(
                    instance_id=target["instance_id"], conversation_key=key,
                    expected_attachment=(target["session_id"], target["tab_id"], target["window_id"]),
                    **({"capture_first_submit": True} if capture_target else {}),
                    **({"verify_solo_progress": True} if verify_progress else {}),
                    **({"on_read_error": on_read_error} if on_read_error else {}),
                )
                if on_read_error:
                    capture.candidate_reply(position, observed, key)
                if capture_target:
                    capture.received(observed, texts)
            except LoopContractError:
                raise
            except (LoopStateError, PreconditionError, RelayUnavailable, RelayEffectUnknown, ValueError) as exc:
                if on_read_error:
                    on_read_error(exc)
                if capture_target:
                    capture.read_failed(exc)
                if exclusion_only:
                    raise LoopContractError("LOOP_START_SOURCE_COMPETITOR_UNVERIFIED") from None
                raise LoopContractError("LOOP_START_SOURCE_UNAVAILABLE") from None
            if exclusion_only:
                if peer_access_denied(observed):
                    raise LoopContractError("LOOP_START_SOURCE_PEER_ACCESS_DENIED")
                peer_sha = unready_peer_user_hash(observed, target)
                if peer_sha is None:
                    raise LoopContractError("LOOP_START_SOURCE_COMPETITOR_UNVERIFIED")
                if peer_sha in texts:
                    raise LoopContractError("LOOP_START_SOURCE_READINESS_UNVERIFIED")
                if capture:
                    capture.scan_event(position, "EXCLUDED_DIFFERENT_USER_TURN")
                return target, None
            if observed.get("ok") is not True or observed.get("conversationKey") != key:
                raise LoopContractError("LOOP_START_SOURCE_UNAVAILABLE")
            return target, observed

        def read(key, expected=None, position=None):
            nonlocal nonmatching_observations
            target, observed = read_exact(key, expected[0] if expected else None, position)
            if observed is None:
                nonmatching_observations += 1
                return None
            if origin and key == origin.target["conversation_key"] and not origin.witnessed(target, observed):
                raise LoopContractError("LOOP_SOLO_ORIGIN_LINE_NOT_OBSERVED")
            marker = replacement_observation(observed, target) if solo else None
            if expected:
                if not marker or any(marker[k] != expected[1][k] for k in ("submittedAt", "sha256", "observationId")):
                    raise LoopContractError("LOOP_START_SOURCE_REPLACEMENT_CHANGED")
            if solo and (proof := retained_first_submit(observed, key)):
                source = texts.get(proof["sha256"])
                if source and (not expected or (proof["sha256"], proof["submittedAt"]) ==
                               (marker["sha256"], marker["submittedAt"])):
                    return target, source, proof["turnKey"]
            if marker and not marker["turnKey"] and marker["sha256"] in texts:
                waiting[key] = (target, marker)
                return None
            if expected:
                return target, texts[marker["sha256"]], marker["turnKey"]
            source = texts.get(observed.get("latestUserSha256"))
            if source:
                turn_key = observed.get("latestUserTurnKey")
                count = observed.get("latestUserTextOccurrenceCount")
                completed = observed.get("completedLatestUserTurnKey")
                if completed:
                    reason = "LOOP_START_SOURCE_ALREADY_COMPLETED"
                elif not isinstance(turn_key, str) or not turn_key.strip():
                    reason = "LOOP_START_SOURCE_TURN_KEY_UNAVAILABLE"
                elif type(count) is not int or count < 1:
                    reason = "LOOP_START_SOURCE_OCCURRENCE_UNAVAILABLE"
                elif count != 1:
                    reason = "LOOP_START_SOURCE_NOT_UNIQUE"
                else:
                    return target, source, turn_key
                rejections.append({"reason": reason, "conversation_key": key,
                                   "latest_user_turn_key": turn_key if isinstance(turn_key, str) else None,
                                   "matching_user_units": count if type(count) is int else None,
                                   "completed_latest_user_turn_key": completed if isinstance(completed, str) else None})
            else:
                observed_sha = observed.get("latestUserSha256")
                if isinstance(observed_sha, str) and re.fullmatch(r"[a-f0-9]{64}", observed_sha):
                    nonmatching_observations += 1
            return None

        def read_candidates(pinned=None):
            # The native RCC host serves one pipe request at a time.
            matches = []
            uncertain_peer = False
            denied_peer = False
            for position, key in enumerate(sorted(keys), start=1):
                try:
                    match = read(key, (pinned or {}).get(key), position)
                except LoopContractError as exc:
                    if capture:
                        capture.scan_event(position, str(exc))
                    if str(exc) == "LOOP_START_SOURCE_READINESS_UNVERIFIED":
                        rejections.append({"reason": str(exc), "conversation_key": key})
                    elif str(exc) == "LOOP_START_SOURCE_COMPETITOR_UNVERIFIED":
                        uncertain_peer = True
                    elif str(exc) == "LOOP_START_SOURCE_PEER_ACCESS_DENIED":
                        denied_peer = True
                    else:
                        raise
                else:
                    if match:
                        matches.append(match)
            if uncertain_peer:
                raise LoopContractError("LOOP_START_SOURCE_COMPETITOR_UNVERIFIED")
            if denied_peer and not origin:
                if confirmation_work and not rejections and len(matches) + len(waiting) == 1:
                    if matches:
                        route, source, turn = matches[0]
                        sha = _rcc_submitted_text_sha256(source)
                    else:
                        route, marker = next(iter(waiting.values()))
                        turn, sha = marker.get("priorTurnKey", ""), marker["sha256"]
                    raise SoloOriginRequired(self.runtime.solo_origins.issue(confirmation_work, route, turn, sha))
                raise LoopContractError("LOOP_START_SOURCE_COMPETITOR_UNVERIFIED")
            return matches

        if origin:
            key = origin.target["conversation_key"]
            if key not in keys or origin.source_sha not in texts:
                raise LoopContractError("LOOP_SOLO_ORIGIN_CHANGED")
            clock = asyncio.get_running_loop()
            deadline = clock.time() + _SOLO_REPLACEMENT_WAIT
            while True:
                target, observed = await asyncio.to_thread(read_exact, key, origin.target)
                if origin.witnessed(target, observed):
                    break
                delay = deadline - clock.time()
                if delay <= 0:
                    raise LoopContractError("LOOP_SOLO_ORIGIN_LINE_NOT_OBSERVED")
                await asyncio.sleep(min(_SOLO_REPLACEMENT_INTERVAL, delay))
            # A competitor, attachment or visible source may have changed during rendering.
            snapshot, keys = await self._start_roster(solo=solo, capture=capture, phase="source_confirmation")
            if key not in keys:
                raise LoopContractError("LOOP_SOLO_ORIGIN_CHANGED")
        matches = await asyncio.to_thread(read_candidates)
        if waiting:
            if matches or rejections or len(waiting) != 1:
                raise LoopContractError("LOOP_START_SOURCE_AMBIGUOUS")
            key, expected = next(iter(waiting.items()))
            clock = asyncio.get_running_loop()
            deadline = clock.time() + _SOLO_REPLACEMENT_WAIT
            while True:
                await asyncio.sleep(min(_SOLO_REPLACEMENT_INTERVAL, max(0, deadline - clock.time())))
                if clock.time() >= deadline:
                    raise LoopContractError("LOOP_START_SOURCE_REPLACEMENT_TIMEOUT")
                resolved = await asyncio.to_thread(read, key, expected)
                if resolved:
                    break
            if clock.time() >= deadline:
                raise LoopContractError("LOOP_START_SOURCE_REPLACEMENT_TIMEOUT")
            # A different chat may have become eligible during the wait.
            snapshot, keys = await self._start_roster(solo=solo, capture=capture, phase="replacement")
            if key not in keys:
                raise LoopContractError("LOOP_START_SOURCE_REPLACEMENT_CHANGED")
            waiting.clear()
            nonmatching_observations = 0
            matches = await asyncio.to_thread(read_candidates, {key: expected})
            if resolved not in matches:
                raise LoopContractError("LOOP_START_SOURCE_REPLACEMENT_CHANGED")
            if waiting:
                raise LoopContractError("LOOP_START_SOURCE_AMBIGUOUS")
        if len(matches) != 1 or rejections:
            reasons = {item["reason"] for item in rejections}
            if not matches and len(reasons) == 1:
                reason = reasons.pop()
            else:
                reason = "LOOP_START_SOURCE_AMBIGUOUS" if matches or rejections else "LOOP_START_SOURCE_NOT_FOUND"
            raise LoopSourceError(reason, rejections, len(matches),
                                  {"submitted_sha256": list(texts), "nonmatching_observation_count": nonmatching_observations}
                                  if reason == "LOOP_START_SOURCE_NOT_FOUND" else None)
        if origin and (matches[0][0] != origin.target or matches[0][2] != origin.turn_key
                       or _rcc_submitted_text_sha256(matches[0][1]) != origin.source_sha):
            raise LoopContractError("LOOP_SOLO_ORIGIN_CHANGED")
        if origin:
            target, observed = await asyncio.to_thread(read_exact, origin.target["conversation_key"], origin.target)
            if not origin.witnessed(target, observed):
                raise LoopContractError("LOOP_SOLO_ORIGIN_LINE_NOT_OBSERVED")
        return matches[0]

    async def prepare_start(self, *, work_id, instruction, solo=False, capture_source=False, origin=None,
                            wake_ticket=None, verify_entry=False):
        work = self.commands._owned_work(work_id)
        if not instruction.strip() or len(instruction.strip()) > 12000:
            raise LoopContractError("LOOP_PREPARE_INSTRUCTION_REQUIRED")
        capture = SoloSourceCapture.armed(self.runtime.bct.store.path, work_id) if capture_source else None
        if capture and origin:
            capture.record["action"] = "start_solo_source_confirmation"
        recovery = getattr(self.runtime.bct, "solo_start_recovery", None) if solo else None
        intake = getattr(self.runtime.bct, "solo_start_intake", None) if solo else None
        if intake:
            instruction = intake.instruction(instruction)
        resumed = recovery.for_instruction(work, instruction.strip()) if recovery else None
        observed_instruction = instruction.strip()
        wake_observation = None
        if resumed:
            from bct.solo_start_recovery import recovery_message
            observed_instruction = recovery_message(resumed["ticket"], resumed.get("message_version", 1))
        try:
            if resumed and intake:
                if verify_entry:
                    if not resumed["trigger_key"]:
                        raise LoopContractError("SOLO_START_WAKE_PREPARE_REQUIRED")
                else:
                    recovery.check_ticket(resumed, wake_ticket)
                ops = self.runtime.bct.operations
                service = SendDelayedMessageService(store=self.runtime.bct.store, operations=ops,
                                                     browser_feature=ops._features["browser"])
                for attempt in range(4):
                    try:
                        manager, source, turn_key, wake_observation = await asyncio.to_thread(
                            intake.wake_turn, resumed, self.runtime.status_provider, service)
                        break
                    except LoopContractError as exc:
                        if str(exc) != "SOLO_START_WAKE_TURN_PENDING" or attempt == 3:
                            raise
                        await asyncio.sleep(1)
            else:
                manager, source, turn_key = await self.resolve_start_manager(
                    observed_instruction, capture=capture, solo=solo, origin=origin,
                    confirmation_work=work if solo and capture_source and not origin else None)
        except SoloOriginRequired as pending:
            result = {**pending.result, "work_id": work_id}
            if capture:
                result["source_capture"] = capture.finish(result["status"])
            return result
        except LoopContractError as exc:
            if capture:
                exc.source_capture = capture.finish(str(exc))
            raise
        except Exception:
            if capture:
                capture.finish("UNEXPECTED_ERROR")
            raise
        source_sha = _rcc_submitted_text_sha256(source)
        payload = [1, work.work_id, work.owner_principal_id, work.assignment_epoch,
                   manager, turn_key, source_sha]
        if resumed:
            if source_sha != resumed["wake_sha"]:
                raise LoopContractError("SOLO_START_WAKE_HASH_CHANGED")
            if not intake:
                recovery.remember_trigger(resumed, manager, turn_key)
            trigger = {"operation_id": resumed["operation_id"], "turn_key": turn_key, "sha256": source_sha}
            if wake_observation:
                trigger["observation"] = wake_observation
            source, turn_key, source_sha = instruction.strip(), resumed["original_key"], resumed["original_sha"]
            payload.extend([resumed["operation_id"], turn_key, source_sha])
        if solo:
            payload.append("solo")
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]
        result = {"status": "PREPARED", "effects": "NONE_READ_ONLY", "work_id": work_id,
                "entry_context_id": "loop-entry-" + digest, "manager": manager, "solo": solo,
                "instruction_text": source, "source_user_turn_key": turn_key,
                "source_user_sha256": source_sha}
        if resumed:
            result["startup_wake"] = trigger
        if solo:
            result["next_action"] = SOLO_START_GUIDANCE
        if capture:
            if origin:
                capture.record["origin_line_verified"] = True
            result["source_capture"] = capture.finish("PREPARED")
        return result

    async def start_from_chat(self, *, work_id, instruction, direction, overall_plan, conditions,
                              entry_context_id="", solo=False, initial_plan=None, project_contract=None):
        work = self.commands._owned_work(work_id)
        if solo and not entry_context_id:
            raise LoopContractError("LOOP_SOLO_PREPARE_REQUIRED")
        if not all((instruction.strip(), direction.strip(), overall_plan.strip(), conditions)):
            raise LoopContractError("LOOP_START_PLAN_REQUIRED")
        if max(len(instruction.strip()), len(direction.strip())) > 12000:
            raise LoopContractError("LOOP_CONTEXT_TOO_LONG")
        LoopTurns.validate_plan(overall_plan, conditions)
        from bct.project_outcome_contract import normalize_contract
        normalize_contract(work, project_contract, conditions, solo, initial_plan is not None)
        if initial_plan is not None:
            LoopTurns.normalize_initial_plan(initial_plan, conditions)
        confirmation = None
        trigger = None
        if entry_context_id:
            origin = None
            if solo and re.fullmatch(r"loop-origin-[a-f0-9]{32}", entry_context_id):
                origin = self.runtime.solo_origins.get(work, entry_context_id)
            elif not re.fullmatch(r"loop-entry-[a-f0-9]{32}", entry_context_id):
                raise LoopContractError("LOOP_PREPARED_SOURCE_CHANGED")
            prepared = await self.prepare_start(work_id=work_id, instruction=instruction, solo=solo,
                                                origin=origin, capture_source=origin is not None, verify_entry=True)
            if not origin and not hmac.compare_digest(entry_context_id, prepared["entry_context_id"]):
                raise LoopContractError("LOOP_PREPARED_SOURCE_CHANGED")
            manager, source, turn_key = (prepared["manager"], prepared["instruction_text"],
                                         prepared["source_user_turn_key"])
            trigger = prepared.get("startup_wake")
            if origin:
                self.runtime.solo_origins.get(self.commands._owned_work(work_id), entry_context_id)
                confirmation = {"status": "VERIFIED", "source_user_turn_key": turn_key,
                                "source_user_sha256": prepared["source_user_sha256"],
                                "entry_context_id": prepared["entry_context_id"]}
                if "source_capture" in prepared:
                    confirmation["source_capture"] = prepared["source_capture"]
        else:
            manager, source, turn_key = await self.resolve_start_manager(instruction.strip())
        if len(source) > 12000:
            raise LoopContractError("LOOP_CONTEXT_TOO_LONG")
        manager_key = manager["conversation_key"]
        suffix = entry_run_suffix(work_id, manager_key,
                                  trigger["turn_key"] if trigger else turn_key,
                                  trigger.get("observation", {}).get("user_sha256", trigger["sha256"])
                                  if trigger else _rcc_submitted_text_sha256(source))
        loop_id, task_id, project_id = (f"loop-{kind}-{suffix}" for kind in ("run", "task", "project"))
        turns = LoopTurns(self.runtime.bct.store)
        saved = await asyncio.to_thread(self.commands.status, loop_id=loop_id)
        if saved.get("context"):
            supervisor_key = saved["context"]["supervisor_conversation_key"]
            if solo and all(isinstance(c, dict) and c.get("planning_protocol") == REQUEST_REVIEW_PROTOCOL
                            for c in conditions.values()):
                existing = turns.status(loop_id)["objective"]["completion_conditions"]
                if existing and all(isinstance(c, dict) and c.get("planning_protocol") == EVIDENCE_PLAN_PROTOCOL
                                    for c in existing.values()):
                    conditions = {k: {**c, "planning_protocol": EVIDENCE_PLAN_PROTOCOL} for k, c in conditions.items()}
        elif solo:
            supervisor_key = ""
        else:
            with self.runtime.bct.store._readonly() as db:
                pending = db.execute("""SELECT 1 FROM loop_recipe_supervisor_preparations
                    WHERE work_id=? AND network_project_id=?""", (work_id, project_id)).fetchone()
            discovery = None
            if not pending:
                discovery = await asyncio.to_thread(
                    self.discover_supervisor, manager_key, verified_active_manager=True,
                )
            if pending or discovery["status"] == "SUPERVISOR_NOT_FOUND":
                discovery = await self.prepare_supervisor(
                    work_id=work_id, manager_conversation_key=manager_key,
                    network_project_id=project_id, instance_id=manager["instance_id"],
                    create_operation_id=f"loop-s-create-{suffix}",
                    send_operation_id=f"loop-s-send-{suffix}",
                    watch_operation_id=f"loop-s-watch-{suffix}",
                    register_operation_id=f"loop-s-register-{suffix}",
                    task_id=f"loop-s-task-{suffix}",
                    bootstrap_text="You are the BCT LOOP Supervisor. Verify the Manager's work "
                                   "against its stored completion conditions when asked. Reply READY.",
                    display_name="LOOP Supervisor", scope_name="LOOP",
                    window_id=manager["window_id"], verified_active_manager=True,
                )
            if discovery["status"] != "READY":
                return discovery
            supervisor_key = discovery["supervisor_conversation_key"]
        context = self.commands.ledger.context_values(
            source, direction, manager_key, supervisor_key, project_id, solo=solo,
        )
        started = await asyncio.to_thread(
            turns.start, work=work, loop_id=loop_id, task_id=task_id, context=context,
            overall_plan=overall_plan, conditions=conditions,
            replace_observed_first_watch=bool(entry_context_id) and not solo, solo=solo,
            initial_plan=initial_plan, project_contract=project_contract,
        )
        if started["turn"] is None:
            topology = await self.configure_topology(
                loop_id=loop_id, project_operation_id=f"loop-project-op-{suffix}",
                manager_operation_id=f"loop-manager-op-{suffix}", supervisor_operation_id="",
                display_name="LOOP " + suffix[:8],
                expected_manager_scope_id=await asyncio.to_thread(
                    turns.previous_manager_scope, work, manager_key,
                ),
            )
            if topology["status"] != "READY":
                return {**topology, "loop_id": loop_id}
            # Persist the turn first, with a fallback deadline for Core recovery.
            await asyncio.to_thread(turns.arm, loop_id, manager_key, recovery_delay=30)
        operations = self.runtime.bct.operations
        runner = LoopTurnRunner(SendDelayedMessageService(
            store=self.runtime.bct.store, operations=operations,
            browser_feature=operations._features["browser"],
        ), turns, self.runtime.status_provider)
        result = await asyncio.to_thread(runner.register_initial_watch, loop_id, manager)
        status = await asyncio.to_thread(turns.status, loop_id)
        if confirmation:
            status["source_confirmation"] = confirmation
        turn = status["turn"]
        receipt = status["receipts"].get(turn["watch_operation_id"], {})
        if turn["turn"] == 1 and turn["state"] == "WATCHING" and receipt.get("outcome") == "APPLIED":
            return status
        return {**status, "status": "FIRST_WATCH_UNCONFIRMED",
                "reason": receipt.get("error") or result}

    def _attachment(self, *, instance_id: str = "", tab_id: int = 0,
                    conversation_key: str = "") -> dict[str, Any] | None:
        """Resolve one fresh RCC attachment without choosing a fallback node."""
        if self.runtime.status_provider is None:
            raise LoopContractError("LOOP_FRESH_STATUS_REQUIRED")
        from bct.status_views import status_view
        rcc = status_view(self.runtime.status_provider(), "rcc").get("rcc", {})
        matches: list[dict[str, Any]] = []
        for instance in rcc.get("instances", []):
            if (instance.get("state") != "OPEN" or instance.get("cached") is True
                    or instance_id and instance.get("instance_id") != instance_id):
                continue
            session_id = str(instance.get("session_id") or "")
            if not re.fullmatch(r"[a-f0-9]{32}", session_id):
                continue
            for tab in instance.get("tabs", []):
                key = str(tab.get("conversation_key") or "").lower()
                if (tab_id and tab.get("tab_id") != tab_id
                        or conversation_key and key != conversation_key.lower()
                        or type(tab.get("window_id")) is not int):
                    continue
                matches.append({
                    "instance_id": str(instance.get("instance_id") or ""),
                    "session_id": session_id, "tab_id": int(tab["tab_id"]),
                    "window_id": int(tab["window_id"]), "conversation_key": key,
                })
        return matches[0] if len(matches) == 1 else None

    def discover_supervisor(
        self, manager_conversation_key: str, *, verified_active_manager: bool = False,
    ) -> dict[str, Any]:
        from bct.node_recovery import observe_node
        from bct.status_views import status_view

        if not self.runtime.status_provider:
            raise LoopContractError("LOOP_FRESH_STATUS_REQUIRED")
        view = status_view(self.runtime.status_provider(), "node")
        roster = view.get("current_nodes", {})
        manager = observe_node(view, manager_conversation_key)
        manager_ready = (manager.get("result") == "OK" or
                         verified_active_manager and manager.get("reason") == "NODE_GENERATING")
        if not manager_ready or roster.get("observation", {}).get("state") != "FRESH":
            raise LoopContractError("LOOP_MANAGER_IDENTITY_UNVERIFIED")
        if roster.get("unavailable_instances", 0):
            raise LoopContractError("LOOP_SUPERVISOR_AVAILABILITY_UNVERIFIED")
        with self.runtime.bct.store._readonly() as db:
            assigned = {row[0] for row in db.execute(
                "SELECT conversation_key FROM conversation_network_memberships WHERE activity='ACTIVE'")}
        candidates = []
        for node in roster.get("items", []):
            key = node.get("conversation_uuid", "")
            if (key != manager_conversation_key and key not in assigned
                    and {"Supervisor", LOOP_SUPERVISOR_ROLE}.intersection(node.get("roles") or ())
                    and observe_node(view, key).get("result") == "OK"
                    and node.get("generating") is False):
                candidates.append(key)
        if len(candidates) == 1:
            return {"status": "READY", "supervisor_conversation_key": candidates[0],
                    "effects": "NONE_READ_ONLY"}
        if candidates:
            return {"status": "SUPERVISOR_SELECTION_REQUIRED", "candidates": candidates,
                    "effects": "NONE_READ_ONLY"}
        return {"status": "SUPERVISOR_NOT_FOUND", "effects": "NONE_READ_ONLY"}

    async def prepare_supervisor(
        self, *, work_id: str, manager_conversation_key: str,
        network_project_id: str, instance_id: str, create_operation_id: str,
        send_operation_id: str, watch_operation_id: str,
        register_operation_id: str, task_id: str, bootstrap_text: str,
        display_name: str, scope_name: str, create_command: str = "create-chat-tab",
        window_id: int = 0,
        verified_active_manager: bool = False,
    ) -> dict[str, Any]:
        """Create and bind one missing Supervisor through existing BCT effects.

        Creation and the first send precede the bootstrap Watch because a new
        conversation UUID does not exist before that send.  The unchanged
        Delayed Send bootstrap fence then verifies the exact creation and send
        receipts and binds a zero-response baseline.  Reusing the same BCT
        operation IDs reads their receipts; it never creates or sends again.
        """
        work = self.commands._owned_work(work_id)
        if self.runtime.status_provider is None:
            raise LoopContractError("LOOP_FRESH_STATUS_REQUIRED")
        from bct.node_recovery import observe_node
        from bct.status_views import status_view
        manager = observe_node(
            status_view(self.runtime.status_provider(), "node"),
            manager_conversation_key,
        )
        manager_attachment = self._attachment(conversation_key=manager_conversation_key)
        manager_ready = (manager.get("result") == "OK" or
                         verified_active_manager and manager.get("reason") == "NODE_GENERATING")
        if not manager_ready or manager_attachment is None:
            raise LoopContractError("LOOP_MANAGER_IDENTITY_UNVERIFIED")
        identifiers = (
            create_operation_id, send_operation_id, watch_operation_id,
            register_operation_id, task_id,
        )
        if (not all(identifiers) or len(set(identifiers)) != len(identifiers)
                or not all(re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", value)
                           for value in identifiers)
                or not instance_id or not network_project_id
                or not bootstrap_text.strip() or not display_name.strip()
                or not scope_name.strip()):
            raise LoopContractError("LOOP_SUPERVISOR_PREPARATION_INPUT_REQUIRED")
        if create_command not in {"create-chat-tab", "create-chat-window"}:
            raise LoopContractError("LOOP_SUPERVISOR_CREATE_COMMAND_INVALID")
        if create_command == "create-chat-tab" and window_id <= 0:
            raise LoopContractError("LOOP_SUPERVISOR_WINDOW_REQUIRED")
        preparation_key = (work_id, network_project_id)
        request_sha = hashlib.sha256(json.dumps((
            manager_conversation_key, instance_id, identifiers, bootstrap_text, display_name,
            scope_name, create_command, window_id,
        )).encode()).hexdigest()
        store = self.runtime.bct.store
        with store._readonly() as db:
            existing = db.execute("""SELECT request_sha256 FROM loop_recipe_supervisor_preparations
                                      WHERE work_id=? AND network_project_id=?""", preparation_key).fetchone()
        if not existing:
            discovery = await asyncio.to_thread(
                self.discover_supervisor, manager_conversation_key,
                verified_active_manager=verified_active_manager,
            )
            if discovery["status"] != "SUPERVISOR_NOT_FOUND":
                return discovery
        with store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO loop_recipe_supervisor_preparations VALUES(?,?,?,?)",
                       (*preparation_key, manager_conversation_key, request_sha))
            saved = db.execute("""SELECT request_sha256 FROM loop_recipe_supervisor_preparations
                                  WHERE work_id=? AND network_project_id=?""", preparation_key).fetchone()
            if saved[0] != request_sha:
                raise LoopContractError("LOOP_SUPERVISOR_PREPARATION_CONFLICT")
        browser = self.runtime.make_executor("browser")
        create_args: dict[str, Any] = {
            "command": create_command, "instance_id": instance_id,
        }
        if create_command == "create-chat-tab":
            create_args["window_id"] = window_id
        created = self._receipt(
            work=work, operation_id=create_operation_id, capability="browser",
        )
        if created is None:
            try:
                created = await browser(work_id, create_operation_id, create_args)
            except Exception:
                return {"status": "SUPERVISOR_CREATION_UNKNOWN",
                        "operation_id": create_operation_id,
                        "warning": "RECONCILE_ORIGINAL_RECEIPT_NO_REPLAY"}
        if created.get("outcome") != "APPLIED":
            return {"status": "SUPERVISOR_CREATION_" + str(created.get("outcome") or "UNKNOWN"),
                    "creation": created, "warning": "NO_UNKNOWN_REPLAY"}
        creation_evidence = created.get("evidence") or {}
        created_tab_id = creation_evidence.get("created_tab_id")
        if type(created_tab_id) is not int or created_tab_id <= 0:
            return {"status": "SUPERVISOR_CREATION_RECEIPT_INVALID", "creation": created}
        attachment = self._attachment(instance_id=instance_id, tab_id=created_tab_id)
        if attachment is None:
            return {"status": "WAITING_FOR_SUPERVISOR_TAB", "creation": created,
                    "warning": "REUSE_SAME_OPERATION_IDS_NO_REPLAY"}
        outgoing, contract_appended = loop_delivery_text(bootstrap_text)
        sent = self._receipt(
            work=work, operation_id=send_operation_id, capability="browser",
        )
        if sent is None:
            try:
                sent = await browser(work_id, send_operation_id, {
                    "command": "send-message", **attachment, "conversation_key": "",
                    "create_operation_id": create_operation_id, "text": outgoing,
                })
            except Exception:
                return {"status": "SUPERVISOR_SEND_UNKNOWN", "creation": created,
                        "operation_id": send_operation_id,
                        "warning": "RECONCILE_ORIGINAL_RECEIPT_NO_REPLAY"}
        if sent.get("outcome") != "APPLIED":
            return {"status": "SUPERVISOR_SEND_" + str(sent.get("outcome") or "UNKNOWN"),
                    "creation": created, "send": sent, "warning": "NO_UNKNOWN_REPLAY"}
        supervisor_key = str((sent.get("evidence") or {}).get("conversation_key") or "").lower()
        if not _UUID.fullmatch(supervisor_key) or supervisor_key == manager_conversation_key:
            return {"status": "WAITING_FOR_SUPERVISOR_IDENTITY", "creation": created,
                    "send": sent, "warning": "REUSE_SAME_OPERATION_IDS_NO_REPLAY"}
        attachment = self._attachment(instance_id=instance_id, tab_id=created_tab_id)
        if attachment is None or attachment["conversation_key"] != supervisor_key:
            return {"status": "WAITING_FOR_SUPERVISOR_IDENTITY", "creation": created,
                    "send": sent, "supervisor_conversation_key": supervisor_key,
                    "warning": "REUSE_SAME_OPERATION_IDS_NO_REPLAY"}
        watched = self._receipt(
            work=work, operation_id=watch_operation_id, capability="browser",
        )
        if watched is None:
            try:
                watched = await browser(work_id, watch_operation_id, {
                    "command": "send-delayed-message", "task_id": task_id,
                    "instance_id": instance_id, "conversation_key": supervisor_key,
                    "manager_conversation_key": manager_conversation_key,
                    "manager_instance_id": manager_attachment["instance_id"],
                    "planned_send_operation_id": send_operation_id,
                    "planned_send_text": outgoing,
                    "bootstrap_create_operation_id": create_operation_id,
                    "watched_session_id": attachment["session_id"],
                    "watched_tab_id": attachment["tab_id"],
                    "watched_window_id": attachment["window_id"],
                })
            except Exception:
                return {"status": "SUPERVISOR_WATCH_UNKNOWN", "creation": created,
                        "send": sent, "operation_id": watch_operation_id,
                        "warning": "RECONCILE_ORIGINAL_RECEIPT_NO_REPLAY"}
        if watched.get("outcome") != "APPLIED":
            return {"status": "SUPERVISOR_WATCH_" + str(watched.get("outcome") or "UNKNOWN"),
                    "creation": created, "send": sent, "watch": watched,
                    "warning": "NO_UNKNOWN_REPLAY"}
        from bct.conversation_network import role_tags_sha256
        network = self.runtime.make_executor("conversation_network_update")
        registered = self._receipt(
            work=work, operation_id=register_operation_id,
            capability="conversation_network_update",
        )
        if registered is None:
            try:
                registered = await network(work_id, register_operation_id, {
                    "operation": "set-node-info", "conversation_key": supervisor_key,
                    # Registration deliberately stays unassigned.  The later
                    # topology action creates the exact requested Loop project and
                    # moves both endpoints into it using explicit CAS values.
                    "display_name": display_name.strip(), "scope_name": "",
                    "role_tags": [LOOP_SUPERVISOR_ROLE], "expected_scope_id": "",
                    "expected_role_tags_sha256": role_tags_sha256([]),
                    "assigned_task": task_id,
                })
            except Exception:
                return {"status": "SUPERVISOR_REGISTRATION_UNKNOWN", "creation": created,
                        "send": sent, "watch": watched, "operation_id": register_operation_id,
                        "warning": "RECONCILE_ORIGINAL_RECEIPT_NO_REPLAY"}
        return {
            "status": "READY" if registered.get("outcome") == "APPLIED"
                      else "SUPERVISOR_REGISTRATION_" + str(registered.get("outcome") or "UNKNOWN"),
            "supervisor_conversation_key": supervisor_key,
            "network_project_id": network_project_id,
            "planned_scope_name": scope_name.strip(), "attachment": attachment,
            "manager_proof": manager, "creation": created, "send": sent,
            "watch": watched, "registration": registered,
            "contract_appended": contract_appended,
            "warning": "" if registered.get("outcome") == "APPLIED" else "NO_UNKNOWN_REPLAY",
        }

    async def configure_topology(
        self, *, loop_id: str, project_operation_id: str,
        manager_operation_id: str, supervisor_operation_id: str,
        display_name: str, expected_manager_scope_id: str = "",
        expected_supervisor_scope_id: str = "",
    ) -> dict[str, Any]:
        """Create the Loop network for A and keep the verified Supervisor unassigned."""
        run = self.commands.status(loop_id=loop_id)
        if run.get("status") != "OK" or not run.get("context"):
            raise LoopContractError("LOOP_CONTEXT_REQUIRED")
        if (not all((project_operation_id, manager_operation_id, display_name))
                or project_operation_id == manager_operation_id):
            raise LoopContractError("LOOP_TOPOLOGY_OPERATION_IDS_REQUIRED")
        context = run["context"]
        execute = self.runtime.make_executor("conversation_network_update")
        work_id = run["run"]["work_id"]
        work = self.commands._owned_work(work_id)
        with self.runtime.bct.store._readonly() as db:
            supervisor = db.execute("""SELECT 1 FROM conversation_network_memberships
                WHERE conversation_key=? AND activity='ACTIVE'""",
                (context["supervisor_conversation_key"],)).fetchone()
            existing = db.execute("SELECT 1 FROM conversation_network_projects WHERE project_id=?",
                                  (context["network_project_id"],)).fetchone()
        if supervisor:
            raise LoopContractError("LOOP_SUPERVISOR_MUST_BE_UNASSIGNED")
        if existing and self._receipt(work=work, operation_id=project_operation_id,
                                      capability="conversation_network_update") is None:
            raise LoopContractError("LOOP_NETWORK_ALREADY_EXISTS")
        project = await execute(work_id, project_operation_id, {
            "operation": "project-upsert",
            "project_id": context["network_project_id"],
            "display_name": display_name,
        })
        if project.get("outcome") != "APPLIED":
            return {"status": "NETWORK_UNCONFIRMED", "project": project,
                    "warning": "NO_UNKNOWN_REPLAY"}
        manager = None
        with self.runtime.bct.store._readonly() as db:
            assigned = db.execute("""SELECT project_id FROM conversation_network_memberships
                WHERE conversation_key=? AND activity='ACTIVE'""",
                                  (context["manager_conversation_key"],)).fetchall()
        if [row["project_id"] for row in assigned] == [context["network_project_id"]]:
            manager = self._receipt(work=work, operation_id=manager_operation_id,
                                    capability="conversation_network_update")
            if manager and ((manager.get("evidence") or {}).get("operation") != "membership-assign"
                            or (manager.get("evidence") or {}).get("project_id") != context["network_project_id"]):
                raise LoopContractError("LOOP_MANAGER_MEMBERSHIP_RECEIPT_MISMATCH")
        if manager is None:
            manager = await execute(work_id, manager_operation_id, {
                "operation": "membership-assign", "project": context["network_project_id"],
                "conversation_key": context["manager_conversation_key"],
                "role_tags": ["Manager"], "expected_scope_id": expected_manager_scope_id,
            })
        if manager.get("outcome") != "APPLIED":
            return {"status": "MANAGER_MEMBERSHIP_UNCONFIRMED", "project": project,
                    "manager": manager, "warning": "NO_UNKNOWN_REPLAY"}
        return {"status": "READY", "project": project, "manager": manager,
                "supervisor_conversation_key": context["supervisor_conversation_key"]}

    async def connect(
        self, *, loop_id: str, block_id: str, link: str,
        continuation_id: str, watch_operation_id: str, task_id: str,
        instance_id: str, conversation_key: str,
        return_conversation_key: str, return_instance_id: str,
        send_operation_id: str = "", send_text: str = "",
        session_id: str = "", tab_id: int = 0, window_id: int = 0,
        required_capabilities: tuple[str, ...] = (),
        artifact_refs: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Stage, prearm, and conditionally deliver one exact boundary.

        WAIT watches the current conversation and sends nothing now. HANDOFF
        prearms the target response before one exact send. BLOCKED is state
        only. Existing continuation IDs are read-only replay fences.
        """
        try:
            kind = LinkKind(link)
        except ValueError as exc:
            raise LoopContractError("LOOP_LINK_INVALID") from exc
        contract_appended = False
        if kind in {LinkKind.WAIT, LinkKind.HANDOFF}:
            if not all((watch_operation_id, task_id, instance_id, conversation_key,
                        return_conversation_key, return_instance_id)):
                raise LoopContractError("LOOP_WATCH_IDENTITY_REQUIRED")
        if kind is LinkKind.HANDOFF:
            if not all((send_operation_id, send_text, session_id, tab_id, window_id)):
                raise LoopContractError("LOOP_HANDOFF_IDENTITY_REQUIRED")
            send_text, contract_appended = loop_delivery_text(send_text)
        connection_refs = tuple(artifact_refs) + (
            (("loop-target:" + conversation_key, "loop-return:" + return_conversation_key)
             if kind in {LinkKind.WAIT, LinkKind.HANDOFF} else ())
            + (("loop-payload-sha256:" + hashlib.sha256(send_text.encode("utf-8")).hexdigest(),)
               if kind is LinkKind.HANDOFF else ())
        )
        operation_id = send_operation_id or watch_operation_id
        existing = await asyncio.to_thread(
            self.commands.ledger.get_continuation, continuation_id,
        )
        if existing is not None:
            expected = (loop_id, block_id, operation_id, task_id, watch_operation_id, kind.value)
            actual = (
                existing["loop_id"], existing["source_block_id"],
                existing["operation_id"], existing["watch_id"],
                existing["receipt_ref"], existing["link_kind"],
            )
            if (actual != expected
                    or tuple(existing["artifact_refs"]) != connection_refs
                    or frozenset(existing["required_capabilities"])
                       != frozenset(required_capabilities)):
                raise LoopContractError("LOOP_CONTINUATION_ID_CONFLICT")
            return {"status": "PREPARED", "continuation": {**existing, "created": False},
                    "next_block_id": existing["next_block_id"],
                    "effects": "NONE_EXISTING_CONTINUATION"}
        prepared = await asyncio.to_thread(
            self.commands.transition,
            loop_id=loop_id, block_id=block_id, link=kind.value,
            required_capabilities=required_capabilities,
            artifact_refs=connection_refs, continuation_id=continuation_id,
            operation_id=operation_id, watch_id=task_id,
            receipt_ref=watch_operation_id,
        )
        if not prepared.get("continuation", {}).get("created", False):
            return {**prepared, "effects": "NONE_EXISTING_CONTINUATION"}
        if kind is LinkKind.BLOCKED:
            return {**prepared, "status": "BLOCKED", "effects": "STATE_ONLY"}
        if kind not in {LinkKind.WAIT, LinkKind.HANDOFF}:
            return prepared
        browser = self.runtime.make_executor("browser")
        try:
            watch = await browser(
                self.commands.status(loop_id=loop_id)["run"]["work_id"],
                watch_operation_id,
                {
                    "command": "send-delayed-message", "task_id": task_id,
                    "instance_id": instance_id, "conversation_key": conversation_key,
                    "manager_conversation_key": return_conversation_key,
                    "manager_instance_id": return_instance_id,
                    "planned_send_operation_id": send_operation_id if kind is LinkKind.HANDOFF else "",
                    "planned_send_text": send_text if kind is LinkKind.HANDOFF else "",
                    "bootstrap_create_operation_id": "",
                },
            )
        except Exception:
            await asyncio.to_thread(
                self.commands.ledger.observe_original_receipt,
                continuation_id=continuation_id, observation="UNKNOWN",
            )
            return {**prepared, "status": "WATCH_UNKNOWN",
                    "warning": "RECONCILE_ORIGINAL_RECEIPT_NO_REPLAY"}
        if watch.get("outcome") != "APPLIED":
            observation = "UNKNOWN" if watch.get("outcome") == "UNKNOWN" else "NOT_APPLIED"
            await asyncio.to_thread(
                self.commands.ledger.observe_original_receipt,
                continuation_id=continuation_id, observation=observation,
            )
            return {**prepared, "status": "WATCH_" + observation,
                    "watch": watch, "warning": "NO_UNKNOWN_REPLAY"}
        if kind is LinkKind.WAIT:
            return {**prepared, "status": "WATCHING", "watch": watch,
                    "effects": "WATCH_PREARMED_NO_INITIAL_SEND",
                    "response_output_contract": LOOP_OUTPUT_CONTRACT}
        try:
            sent = await browser(
                self.commands.status(loop_id=loop_id)["run"]["work_id"],
                send_operation_id,
                {
                    "command": "send-message", "instance_id": instance_id,
                    "session_id": session_id, "tab_id": tab_id,
                    "window_id": window_id, "conversation_key": conversation_key,
                    "text": send_text,
                },
            )
        except Exception:
            await asyncio.to_thread(
                self.commands.ledger.observe_original_receipt,
                continuation_id=continuation_id, observation="UNKNOWN",
            )
            return {**prepared, "status": "SEND_UNKNOWN", "watch": watch,
                    "warning": "RECONCILE_ORIGINAL_RECEIPT_NO_REPLAY"}
        if sent.get("outcome") != "APPLIED":
            observation = "UNKNOWN" if sent.get("outcome") == "UNKNOWN" else "NOT_APPLIED"
            await asyncio.to_thread(
                self.commands.ledger.observe_original_receipt,
                continuation_id=continuation_id, observation=observation,
            )
            return {**prepared, "status": "SEND_" + observation,
                    "watch": watch, "send": sent, "warning": "NO_UNKNOWN_REPLAY"}
        return {**prepared, "status": "WATCHING", "watch": watch, "send": sent,
                "effects": "WATCH_PREARMED_THEN_ONE_SEND",
                "contract_appended": contract_appended,
                "response_output_contract": LOOP_OUTPUT_CONTRACT}

    async def sync(self, *, continuation_id: str) -> dict[str, Any]:
        """Read the existing delayed Watch and resume without sending."""
        continuation = await asyncio.to_thread(
            self.commands.ledger.get_continuation, continuation_id,
        )
        if continuation is None:
            raise LoopContractError("LOOP_CONTINUATION_NOT_FOUND")
        if continuation["state"] == "CLAIMED":
            return {"status": "ALREADY_RESUMED", "continuation": continuation,
                    "effects": "NONE_READ_ONLY"}
        run = await asyncio.to_thread(
            self.commands.ledger.get_run, continuation["loop_id"],
        )
        self.commands._owned_work(run["work_id"])
        from bct.project_outcome_contract import project_row
        with self.runtime.bct.store._readonly() as db:
            if project_row(db, run["work_id"]):
                raise LoopContractError("LOOP_USE_ARM_SAVE_PLAN_AND_DECIDE")
        from bct.send_delayed_message import DurableWatchLedger
        DurableWatchLedger(self.runtime.bct.store)
        with self.runtime.bct.store._readonly() as db:
            row = db.execute(
                "SELECT * FROM delayed_send_watches WHERE task_id=? "
                "ORDER BY generation DESC LIMIT 1", (continuation["watch_id"],),
            ).fetchone()
        if row is None:
            return {"status": "WAITING_WATCH", "continuation": continuation}
        watch = dict(row)
        context = json.loads(watch.pop("context_json") or "{}")
        if (context.get("work_id") != run["work_id"]
                or context.get("principal_id") != self.runtime.principal.principal_id):
            raise LoopContractError("LOOP_WATCH_BINDING_MISMATCH")
        state = str(watch["state"])
        if state == "UNKNOWN":
            observed = await asyncio.to_thread(
                self.commands.ledger.observe_original_receipt,
                continuation_id=continuation_id, observation="UNKNOWN",
            )
            return {"status": "RECONCILE_ORIGINAL_RECEIPT", "continuation": observed,
                    "watch_state": state, "effects": "NONE_READ_ONLY"}
        if state in self._DELIVERED | self._NOT_APPLIED:
            observation = "DELIVERED" if state in self._DELIVERED else "NOT_APPLIED"
            await asyncio.to_thread(
                self.commands.ledger.observe_original_receipt,
                continuation_id=continuation_id, observation=observation,
            )
            claimed = await asyncio.to_thread(
                self.commands.ledger.claim_resume, continuation_id,
            )
            return {"status": "RESUMED" if claimed else "ALREADY_RESUMED",
                    "continuation": claimed or continuation, "watch_state": state,
                    "effects": "NONE_READ_ONLY"}
        return {"status": "WAITING_RESPONSE", "continuation": continuation,
                "watch_state": state, "effects": "NONE_READ_ONLY"}


class SoloOriginRequired(LoopContractError):
    def __init__(self, result):
        super().__init__("LOOP_SOLO_ORIGIN_CONFIRMATION_REQUIRED")
        self.result = result


class LoopSourceError(LoopContractError):
    def __init__(self, reason, rejections, accepted_count, hash_comparison=None):
        super().__init__(reason)
        self.diagnostics = {"rejected_matches": rejections, "accepted_count": accepted_count}
        if hash_comparison is not None:
            self.diagnostics["hash_comparison"] = hash_comparison


class LoopInputError(LoopContractError):
    def __init__(self, reason, field, expected, received):
        super().__init__(reason)
        self.input_error = {"field": field, "expected": expected,
                            "received_type": type(received).__name__}


def _solo_conditions(plan, top_level):
    nested = plan.get("completion_conditions") if isinstance(plan, dict) else None
    field = "plan.completion_conditions"
    if nested is None and top_level:
        nested, field = top_level, "completion_conditions"
    elif nested is not None and top_level and nested != top_level:
        raise LoopInputError("LOOP_SOLO_START_CONDITIONS_CONFLICT", "completion_conditions",
                             "omit the top-level field when using plan.completion_conditions", top_level)
    reason = "LOOP_SOLO_START_CONDITIONS_REQUIRED"
    if not isinstance(nested, dict) or not nested:
        raise LoopInputError(reason, field, "nonempty object keyed by requirement ID", nested)
    for key, condition in nested.items():
        path = f"{field}.{key}"
        if not isinstance(condition, dict):
            raise LoopInputError(reason, path, "object with description, test_target and source_head, or explicit test_kind and source_files", condition)
        if is_file_test_kind(condition.get("test_kind")):
            description = condition.get("description")
            if not isinstance(description, str) or not description.strip() or len(description) > 2000:
                raise LoopInputError(reason, f"{path}.description", "nonempty text up to 2000 characters", description)
            try:
                file_pins(condition["test_kind"], condition.get("test_target"), condition.get("source_files"))
            except (ValueError, TypeError) as exc:
                raise LoopInputError(reason, f"{path}.source_files", "exact relative test_target and SHA-256 file pins", condition.get("source_files")) from exc
            continue
        for name, expected in (
            ("description", "nonempty text up to 2000 characters"),
            ("test_target", "exact unittest selector, up to 512 characters"),
            ("source_head", "full lowercase 40- or 64-character Git SHA"),
        ):
            value = condition.get(name)
            valid = isinstance(value, str) and bool(value.strip())
            if name == "source_head":
                valid = valid and bool(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value))
            else:
                valid = valid and len(value) <= (2000 if name == "description" else 512)
                if name == "test_target":
                    valid = valid and all(part.isidentifier() for part in value.strip().split("."))
            if not valid:
                raise LoopInputError(reason, f"{path}.{name}", expected, value)
    return {key: {**condition, "planning_protocol": REQUEST_REVIEW_PROTOCOL}
            for key, condition in nested.items()}


_DECISION_ROUTES = ("continue", "wait", "handoff", "return", "blocked", "complete")


def _public_decision(value, action):
    reason = "LOOP_DECISION_INVALID"
    if not isinstance(value, dict):
        raise LoopInputError(reason, "turn_decision", "object containing route, result and route-specific fields", value)
    alias = {"decide_continue": "continue", "decide_complete": "complete"}.get(action)
    route = value.get("route", alias)
    expected = "one of " + ", ".join(_DECISION_ROUTES) if alias is None else alias
    if route not in _DECISION_ROUTES or (alias is not None and route != alias):
        raise LoopInputError(reason, "turn_decision.route", expected, route)
    fields = [("result", 4000)] + ([("next_instruction", 2000)] if route != "complete" else [])
    for field, limit in fields:
        text = value.get(field)
        if not isinstance(text, str) or not text.strip() or len(text) > limit:
            raise LoopInputError(reason, f"turn_decision.{field}", f"nonempty text up to {limit} characters", text)
    evidence = value.get("condition_evidence")
    if ((alias == "complete" and not evidence)
            or evidence is not None and (not isinstance(evidence, dict) or len(evidence) > 64
            or any(not isinstance(v, str) or not v.strip() or len(v) > 2000 for v in evidence.values()))):
        raise LoopInputError(reason, "turn_decision.condition_evidence",
                             "object mapping up to 64 original requirement IDs to nonempty evidence text", evidence)
    refs = value.get("operation_refs")
    if refs is not None and (not isinstance(refs, list) or len(refs) > 32
            or any(not isinstance(ref, str) or not ref.strip() or len(ref) > 80 for ref in refs)):
        raise LoopInputError(reason, "turn_decision.operation_refs",
                             "array of up to 32 operation ID strings", refs)
    delay = value.get("delay_seconds", 0)
    if type(delay) is not int or not (2 if route == "wait" else 0) <= delay <= 3600:
        raise LoopInputError("LOOP_WAIT_DELAY_INVALID", "turn_decision.delay_seconds",
                             "integer 2–3600 for wait, otherwise 0–3600", delay)
    return {**value, "route": route}


async def persistent_loop_command(
    runtime: PersistentLoopRuntime, *, action: str = "outline",
    work_id: str = "", loop_id: str = "", block_id: str = "", link: str = "",
    continuation_id: str = "", watch_operation_id: str = "", task_id: str = "",
    instance_id: str = "", conversation_key: str = "",
    return_conversation_key: str = "", return_instance_id: str = "",
    send_operation_id: str = "", send_text: str = "", session_id: str = "",
    tab_id: int = 0, window_id: int = 0,
    required_capabilities: list[str] | None = None,
    artifact_refs: list[str] | None = None,
    receipt_observation: str = "", node_observation: str = "",
    unchanged_rechecks: int = 0,
    instruction_text: str = "", direction_text: str = "", entry_context_id: str = "", solo: bool = False,
    manager_conversation_key: str = "", supervisor_conversation_key: str = "",
    network_project_id: str = "", project_operation_id: str = "",
    manager_operation_id: str = "", supervisor_operation_id: str = "",
    network_display_name: str = "", expected_manager_scope_id: str = "",
    expected_supervisor_scope_id: str = "",
    supervisor_instance_id: str = "", supervisor_create_operation_id: str = "",
    supervisor_send_operation_id: str = "", supervisor_watch_operation_id: str = "",
    supervisor_register_operation_id: str = "", supervisor_task_id: str = "",
    supervisor_bootstrap_text: str = "", supervisor_display_name: str = "",
    supervisor_scope_name: str = "", supervisor_create_command: str = "create-chat-tab",
    supervisor_window_id: int = 0,
    recovery_action: str = "", recovery_case_id: str = "",
    recovery_conversation_key: str = "", recovery_task_id: str = "",
    recovery_reason: str = "", successor_conversation_key: str = "",
    inheritance_task_id: str = "",
    overall_plan: str = "", completion_conditions: dict[str, str | dict[str, str]] | None = None,
    turn: int = 0, plan_id: str = "", expected_revision: int = 0,
    plan: dict[str, Any] | None = None, turn_decision: dict[str, Any] | None = None,
    progress: dict[str, Any] | None = None,
    loop_recipe_runtime: Any = None,
) -> dict[str, Any]:
    """Public action dispatcher kept separate from MCP registration."""
    work_id, entry_context_id = work_id or "", entry_context_id or ""
    instruction_text, direction_text, overall_plan = instruction_text or "", direction_text or "", overall_plan or ""
    coordinator = PersistentLoopCoordinator(runtime)
    commands = coordinator.commands
    turns = LoopTurns(runtime.bct.store)
    initial_plan = None
    project_contract = None
    input_receipt = None
    capture_source = action == "prepare_solo"
    try:
        if action == "accept_solo":
            intake = getattr(runtime.bct, "solo_start_intake", None)
            if not intake:
                raise LoopContractError("SOLO_START_OBSERVER_UNAVAILABLE")
            return await asyncio.to_thread(intake.accept, commands._owned_work(work_id), instruction_text)
        if action == "prepare_solo":
            action, solo = "prepare", True
        if action == "start_solo":
            missing = missing_solo_start_fields(locals())
            if missing:
                input_receipt = await asyncio.to_thread(record_solo_start_missing, runtime.bct.store.path, missing)
            completion_conditions = _solo_conditions(plan, completion_conditions)
            initial_plan = plan.get("initial_plan") if isinstance(plan, dict) else None
            project_contract = plan.get("project_contract") if isinstance(plan, dict) else None
            action, solo = "start", True
        if action == "outline":
            return {
                "status": "OK", "effects": "NONE_READ_ONLY",
                "actions": [
                    "accept_solo", "prepare_solo", "start_solo", "prepare", "discover_supervisor", "prepare_supervisor", "start", "topology",
                    "arm", "status", "save_plan", "record_progress", "decide", "decide_continue", "decide_complete", "resume",
                ],
                "solo": {
                    "accept": "For a first reply followed by an automatic wake, accept_solo takes the exact "
                              "original instruction_text and work_id. Display its unique receipt line and end "
                              "the response. On the Core wake pass continuation_id to prepare_solo.",
                    "prepare": "Use action=prepare_solo with the exact latest user message and bounded Work. "
                               "For SOURCE_CONFIRMATION_REQUIRED show its display_line verbatim as assistant "
                               "progress in this same response, then pass its entry_context_id to start_solo.",
                    "start": SOLO_START_GUIDANCE,
                    "planner": REQUEST_REVIEW_PROTOCOL,
                    "project_contract": {
                        "location": "optional plan.project_contract at start_solo",
                        "example": {"candidate_root": "candidate", "experiment_root": "experiment",
                                    "protected_requirements": ["preserve"], "outcome_requirements": ["deliver"]},
                        "limits": "One fixed Work parent. Exact candidate file SHA checks only; no shell, app tests, "
                                  "delegated verification, or promotion. Experiments require a separate explicit root; "
                                  "their results cannot close the original project.",
                    },
                    "continue": {"action": "decide_continue", "turn_decision": {
                        "request_review": [{"source": "Exact original excerpt", "state": "pending",
                                            "finding": "Alternate input still needs checking", "requirements": ["requirement-id"]}],
                        "result": "Observed result", "next_instruction": "Next work", "operation_refs": ["receipt-id"]}},
                    "complete": {"action": "decide_complete", "turn_decision": {
                        "request_review": [{"source": "Exact original excerpt", "state": "verified",
                                            "finding": "Output verified by the specified test", "requirements": ["requirement-id"]}],
                        "result": "Verified result", "condition_evidence": {"requirement-id": "Result evidence"},
                        "operation_refs": ["passing-test-receipt"]}},
                    "procedure_review": "For a verified first reply or wake, link its ID from status.procedure_receipts in that request_review item's procedure_refs. Use requirements: [] for a purely procedural item. Test conditions still need their own passing operation_refs.",
                },
                "manager_decisions": ["continue", "wait", "handoff", "blocked", "complete"],
                "supervisor_decisions": ["continue", "wait", "return", "blocked"],
                "sequence": [
                    "In a general chat, call prepare with work_id and the verbatim current user message. Pass its entry_context_id and instruction_text to start with Direction, plan and conditions, omitting identity and topology IDs.",
                    "Save original instruction, Direction, overall plan and conditions.",
                    "Place only the Manager in the new project. Keep the Supervisor unassigned.",
                    "Arm the Manager response to the exact original user message. Wait for WATCHING before working.",
                    "Read status, save the detail plan, execute, verify and save the decision.",
                    "The exact response releases the next prearmed turn or completion receipt.",
                ],
            }
        if action == "prepare":
            return await coordinator.prepare_start(work_id=work_id, instruction=instruction_text,
                                                   solo=solo, capture_source=capture_source, wake_ticket=continuation_id)
        if action == "discover_supervisor":
            return await asyncio.to_thread(coordinator.discover_supervisor, manager_conversation_key)
        if action == "prepare_supervisor":
            return await coordinator.prepare_supervisor(
                work_id=work_id, manager_conversation_key=manager_conversation_key,
                network_project_id=network_project_id, instance_id=supervisor_instance_id,
                create_operation_id=supervisor_create_operation_id,
                send_operation_id=supervisor_send_operation_id,
                watch_operation_id=supervisor_watch_operation_id,
                register_operation_id=supervisor_register_operation_id,
                task_id=supervisor_task_id, bootstrap_text=supervisor_bootstrap_text,
                display_name=supervisor_display_name, scope_name=supervisor_scope_name,
                create_command=supervisor_create_command, window_id=supervisor_window_id,
            )
        if action == "start":
            if entry_context_id and any((manager_conversation_key, supervisor_conversation_key,
                                   network_project_id, loop_id, task_id)):
                raise LoopContractError("LOOP_PREPARED_IDENTITY_OVERRIDE")
            if work_id and not any((manager_conversation_key, supervisor_conversation_key,
                                    network_project_id, loop_id, task_id)):
                started = await coordinator.start_from_chat(
                    work_id=work_id, instruction=instruction_text, direction=direction_text,
                    overall_plan=overall_plan, conditions=completion_conditions,
                    entry_context_id=entry_context_id, solo=solo, initial_plan=initial_plan,
                    project_contract=project_contract,
                )
                if input_receipt:
                    started["input_receipt"] = input_receipt
                return started
            if solo:
                raise LoopContractError("LOOP_SOLO_PREPARE_REQUIRED")
            if not loop_id or not work_id:
                raise LoopContractError("LOOP_RUN_IDENTITY_REQUIRED")
            if not all((instruction_text, direction_text, manager_conversation_key,
                        supervisor_conversation_key, network_project_id)):
                raise LoopContractError("LOOP_CONTEXT_REQUIRED")
            topology_proof = await asyncio.to_thread(
                coordinator.verify_topology_endpoints,
                manager_conversation_key, supervisor_conversation_key,
            )
            work = await asyncio.to_thread(commands._owned_work, work_id)
            context = commands.ledger.context_values(
                instruction_text, direction_text, manager_conversation_key,
                supervisor_conversation_key, network_project_id,
            )
            started = await asyncio.to_thread(
                turns.start, work=work, loop_id=loop_id, task_id=task_id, context=context,
                overall_plan=overall_plan, conditions=completion_conditions or {},
            )
            return {**started, "topology_proof": topology_proof}
        if action in {"arm", "save_plan", "record_progress", "decide", "decide_continue", "decide_complete", "resume"}:
            saved = await asyncio.to_thread(commands.status, loop_id=loop_id)
            if saved["status"] != "OK":
                return saved
            if action == "arm":
                return await asyncio.to_thread(turns.arm, loop_id, conversation_key)
            if action == "resume":
                return await asyncio.to_thread(turns.resume, loop_id, turn, conversation_key, send_text)
            if action == "record_progress":
                return await asyncio.to_thread(
                    turns.record_progress, loop_id, turn, conversation_key,
                    plan_id=plan_id, revision=expected_revision, progress=progress or {},
                )
            if action == "save_plan":
                return await asyncio.to_thread(
                    turns.save_plan, loop_id, turn, conversation_key,
                    plan_id=plan_id, expected_revision=expected_revision, plan=plan,
                )
            return await asyncio.to_thread(
                turns.decide, loop_id, turn, conversation_key, decision=_public_decision(turn_decision, action),
            )
        if action == "topology":
            return await coordinator.configure_topology(
                loop_id=loop_id, project_operation_id=project_operation_id,
                manager_operation_id=manager_operation_id,
                supervisor_operation_id=supervisor_operation_id,
                display_name=network_display_name,
                expected_manager_scope_id=expected_manager_scope_id,
                expected_supervisor_scope_id=expected_supervisor_scope_id,
            )
        if action == "node_recovery":
            from bct.persistent_loop_recovery import PersistentLoopRecovery
            return await PersistentLoopRecovery(runtime).run(
                action=recovery_action, work_id=work_id,
                conversation_key=recovery_conversation_key,
                task_id=recovery_task_id, case_id=recovery_case_id,
                reason=recovery_reason,
                successor_conversation_key=successor_conversation_key,
                inheritance_task_id=inheritance_task_id,
            )
        if action == "status":
            if not loop_id:
                raise LoopContractError("LOOP_ID_REQUIRED")
            saved = await asyncio.to_thread(commands.status, loop_id=loop_id)
            if saved["status"] != "OK":
                return saved
            try:
                workflow = await asyncio.to_thread(turns.status, loop_id)
            except LoopContractError as exc:
                if str(exc) != "LOOP_PERSISTENT_OBJECTIVE_REQUIRED":
                    raise
                return saved
            return {**saved, **workflow}
        if action == "sync":
            if not continuation_id:
                raise LoopContractError("LOOP_CONTINUATION_ID_REQUIRED")
            return await coordinator.sync(continuation_id=continuation_id)
        if action == "recovery_plan":
            return await asyncio.to_thread(
                commands.recovery_plan, continuation_id=continuation_id,
                receipt_observation=receipt_observation,
                node_observation=node_observation,
                unchanged_rechecks=unchanged_rechecks,
            )
        if action == "transition":
            raise LoopContractError("LOOP_USE_ARM_SAVE_PLAN_AND_DECIDE")
        raise LoopContractError("LOOP_ACTION_INVALID")
    except (LoopContractError, KeyError, ValueError) as exc:
        reason = str(exc)
        result = {"status": "INVALID_REQUEST", "reason": reason, "effects": "NONE"}
        if input_receipt:
            result["input_receipt"] = input_receipt
        if getattr(exc, "source_capture", None):
            result["source_capture"] = exc.source_capture
        if isinstance(exc, LoopSourceError):
            result["source_observation"] = {"phase": action, **exc.diagnostics}
        if isinstance(exc, LoopInputError):
            result["input_error"] = exc.input_error
        completing = action == "decide_complete" or (
            action == "decide" and isinstance(turn_decision, dict) and turn_decision.get("route") == "complete")
        if completing:
            if isinstance(exc, RequestReviewError):
                issues = exc.issues
            elif isinstance(exc, LoopInputError):
                issues = [issue(None, exc.input_error["field"], "missing_or_invalid")]
            else:
                field = {"LOOP_SOLO_FRESH_PASS_REQUIRED": "operation_refs",
                         "LOOP_APPLIED_OPERATION_REQUIRED": "operation_refs",
                         "LOOP_TURN_REVIEW_REQUIRED": "turn_review",
                         "LOOP_DETAIL_PLAN_REQUIRED": "plan",
                         "LOOP_TURN_NOT_CURRENT_OR_READY": "turn"}.get(reason, "completion_precondition")
                issues = [issue(None, field, "unsatisfied")]
            code = reason if isinstance(exc, LoopContractError) and re.fullmatch(r"LOOP_[A-Z_]{1,75}", reason) else "LOOP_COMPLETION_REJECTED"
            result["input_receipt"] = await asyncio.to_thread(
                record_completion_rejection, runtime.bct.store.path, action, turn, code, issues)
        if action in {"start", "save_plan", "decide", "decide_continue", "decide_complete"}:
            guidance = {
                "LOOP_ORIGINAL_REQUEST_REVIEW_REQUIRED": "Read status.planning_guidance and supply turn_decision.request_review for the original instruction.",
                "LOOP_ORIGINAL_REQUEST_COVERAGE_INCOMPLETE": "Use ordered excerpts covering all of objective.instruction_text and map every condition before completion.",
                "LOOP_ORIGINAL_REQUEST_GAPS_REMAIN": "Check input_receipt.issues (1-based). Use status.procedure_receipts for confirmed procedural steps and the test IDs for deliverables. If receipts already verify the work, correct the review and submit the completion decision in this turn. Otherwise record the outstanding work.",
                "LOOP_INITIAL_PLAN_ID_REQUIRED": "Set plan.initial_plan.plan_id to a short ASCII identifier.",
                "LOOP_INITIAL_PLAN_MUST_PRECEDE_WORK": "Omit revision and stage_evidence from the initial plan.",
                "LOOP_PLAN_STAGES_REQUIRED": "Put a nonempty stages list in the plan.",
                "LOOP_PLAN_ACTIVE_STAGE_INVALID": "Set active_stage_id to an ID in stages.",
                "LOOP_PLAN_REQUIREMENTS_INCOMPLETE": "Map every original requirement ID to at least one stage.",
                "LOOP_PLAN_ID_INVALID": "Supply top-level plan_id (1–80 ASCII letters, digits, or _ . : -).",
                "LOOP_PLAN_OBJECT_REQUIRED": "Supply a top-level plan object with stages and active_stage_id.",
                "LOOP_DETAIL_PLAN_REQUIRED": "Call save_plan for this turn and check its saved revision before decide.",
                "LOOP_TURN_PREPARING": "Read status until the same turn reaches WATCHING before retrying this call.",
                "LOOP_TURN_NOT_CURRENT_OR_READY": "Read status and use the exact active turn and conversation_key. "
                    "Do not resend the original message or retry a closed turn.",
                "LOOP_PLAN_REVISION_STALE": "Read status and use the latest revision as expected_revision.",
            }
            if reason in guidance:
                result["next_action"] = guidance[reason]
        return result
