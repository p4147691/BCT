"""Public LOOP round trips using the real durable Watch and Operation stores."""
import hashlib
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
import os
import subprocess
from unittest.mock import patch

from bct.core.models import Outcome, Work
from bct.core.store import Store
from bct.loop_recipe_contracts import LoopContractError
from bct.loop_turns import LoopTurnRunner, LoopTurns, _UNCONFIRMED_SEND
from bct.send_delayed_message import SendDelayedMessageService, _rcc_submitted_text_sha256
from test_loop_self_dispatch import OWNER, snapshot


SUPERVISOR = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PLAN = dict(remaining="requirement", steps="edit", verification="test", reason="current turn")


class FakeRccOperations:
    def __init__(self, store):
        self.store = store
        self.calls = []
        self.sends = {}
        self.baselines = {}
        self.next_outcome = Outcome.APPLIED
        self.next_error = None
        self.service = None

    def run(self, *, principal, work_id, operation_id, capability, arguments, expected_assignment_epoch, require_clear_unknown_claims=False):

        work = self.store.get_work(work_id)
        if work.assignment_epoch != expected_assignment_epoch:
            raise AssertionError("operation epoch differs from Loop")
        sending = arguments["command"] != "send-delayed-message"
        uncertain = sending and self.next_error == _UNCONFIRMED_SEND
        instance = arguments["instance_id"]
        created, receipt = self.store.begin_operation(
            operation_id=operation_id, work=work, principal_id=principal.principal_id,
            request_digest=operation_id, capability=capability,
            target=instance if uncertain else arguments["conversation_key"],
            resources=(f"rcc-instance:{instance}:direct-tab:{arguments['tab_id']}",) if uncertain else (),
            policy_revision="test", require_clear_unknown_claims=require_clear_unknown_claims,
            project_authority_source=principal.auth_source, project_arguments=arguments,
        )
        self.calls.append((operation_id, arguments))
        if not created:
            return receipt
        if arguments["command"] == "send-delayed-message":
            conversation = arguments["conversation_key"]
            baseline = dict(self.baselines.get(conversation, {"responseTurnCount": 0}))
            if not arguments.get("planned_send_operation_id") and conversation not in self.baselines:
                baseline.update(generating=True, latestUserTurnKey="user-first",
                                latestUserSha256=_rcc_submitted_text_sha256("original"))
            self.service.ledger.prearm_task(
                task_id=arguments["task_id"], work_id=work_id, principal_id=principal.principal_id,
                assignment_epoch=work.assignment_epoch, instance_id=arguments["instance_id"],
                conversation_key=conversation, manager_conversation_key=conversation,
                manager_instance_id=arguments["instance_id"], baseline=baseline,
                registration_receipt=operation_id, execution_path="LOOP",
                planned_send_operation_id=arguments.get("planned_send_operation_id", ""),
                planned_send_text=arguments.get("planned_send_text", ""),
                watched_session_id=arguments["watched_session_id"],
                watched_tab_id=arguments["watched_tab_id"],
                watched_window_id=arguments["watched_window_id"],
            )
            outcome = Outcome.APPLIED
            evidence = {"command": "send-delayed-message"}
        else:
            self.assert_watch_before_send(arguments["conversation_key"], operation_id)
            self.store.record_effect_stage(operation_id=operation_id, stage="DISPATCH_INTENT")
            self.sends[arguments["conversation_key"]] = arguments["text"]
            outcome = self.next_outcome
            evidence = {
                "command": "send-to-tab", "host_request_id": operation_id,
                "host_state": "SUBMITTED" if outcome == Outcome.APPLIED else "UNKNOWN",
                "instance_id": arguments["instance_id"],
                "conversation_key": arguments["conversation_key"],
                "source_message_sha256": _rcc_submitted_text_sha256(arguments["text"]),
            }
        return self.store.finish_operation(operation_id=operation_id, outcome=outcome,
                                           evidence=evidence, error=self.next_error if uncertain else None,
                                           release_claims=not uncertain)

    def assert_watch_before_send(self, conversation, operation_id):
        with self.store._readonly() as db:
            row = db.execute("""SELECT 1 FROM delayed_send_watches WHERE state='WATCHING'
                AND conversation_key=? AND json_extract(context_json,'$.source_send_operation_id')=?""",
                             (conversation, operation_id)).fetchone()
        if row is None:
            raise AssertionError("send before Watch")


class LoopTurnTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "test.sqlite")
        self.work = Work("work", "request", (str(self.root),), frozenset({"browser", "read", "test"}), "owner")
        self.store.create_work(self.work)
        self.turns = LoopTurns(self.store, initialize=True)
        self.ops = FakeRccOperations(self.store)
        self.service = SendDelayedMessageService(
            store=self.store, browser_feature=SimpleNamespace(), operations=self.ops,
        )
        self.ops.service = self.service
        self.responses = {}
        self.service.latest = lambda **arguments: self.responses.get(arguments["conversation_key"], {})
        self.service._activity_for = lambda _watch: {}
        conditions = {"criterion": "criterion description"}
        if self._testMethodName.startswith("test_solo"):
            conditions = {"criterion": {"description": "The target feature works",
                                        "test_target": "checks.Acceptance.test_feature",
                                        "source_head": "a" * 40}}
        if self._testMethodName.startswith("test_solo_planning_"):
            repo = self.root / "verification"
            repo.mkdir()
            (repo / "checks.py").write_text(
                "import unittest\nfrom pathlib import Path\n"
                "class Acceptance(unittest.TestCase):\n"
                "    def test_title(self):\n"
                "        self.assertTrue((Path.cwd().parent / 'summary.txt').read_text().startswith('Weekly totals'))\n"
                "    def test_value(self):\n"
                "        self.assertEqual((Path.cwd().parent / 'summary.txt').read_text().splitlines()[1], 'Total: 17')\n",
                encoding="utf-8",
            )
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, encoding="utf-8").strip()
            git("init", "-q")
            git("add", "checks.py")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
            conditions = {key: {"description": description, "test_target": "checks.Acceptance.test_" + key,
                               "source_head": git("rev-parse", "HEAD")}
                          for key, description in (("title", "Keep the source title"), ("value", "Sum the source values"))}
            if self._testMethodName.endswith("_evidence"):
                for condition in conditions.values():
                    condition["planning_protocol"] = "evidence-v1"
        outcome_gate = self._testMethodName.startswith("test_solo_planning_outcome_gate_")
        if outcome_gate:
            for condition in conditions.values():
                condition["planning_protocol"] = "evidence-v2"
            if self._testMethodName.endswith(("then_retry_stops", "canary_read_or_wait")):
                conditions["title"] = {"description": "Inspect the pinned report input",
                    "planning_protocol": "evidence-v2", "test_kind": "file_sha256",
                    "test_target": "alternate-input.txt", "source_files": {
                        "alternate-input.txt": hashlib.sha256(b"approved source input").hexdigest()}}
        initial = (self._summary_roadmap() if outcome_gate
                   or self._testMethodName == "test_solo_planning_after_evidence" else None)
        contract = None
        if self._testMethodName in {"test_solo_project_completion_candidate_only",
                                    "test_solo_project_completion_rechecks_at_watch",
                                    "test_solo_project_can_adapt_to_bound_candidate_read"}:
            contract = {"candidate_root": "candidate", "experiment_root": "experiment",
                        "protected_requirements": ["preserve-order"], "outcome_requirements": ["restore-text"]}
            self.project_outputs = {"preserve-order": ("group-order.txt", "a,b"),
                                    "restore-text": ("restored.txt", "correct note")}
            conditions = {key: {"description": key, "planning_protocol":"evidence-v2",
                          "test_kind": "file_sha256", "test_target": filename,
                          "source_files": {filename: hashlib.sha256(text.encode()).hexdigest()}}
                          for key, (filename, text) in self.project_outputs.items()}
            initial = {"plan_id":"guarded", "active_stage_id":"candidate-stage",
                       "stages":[{"id":"candidate-stage","goal":"Restore note without reordering",
                                  "work":"Verify isolated candidate and protected old behavior",
                                  "deliverable":"Two verified candidate outputs", "acceptance":"Both exact outputs pass",
                                  "requirements":list(conditions), "depends_on":[]}]}
            self.store.update_work_scope(work_id="work", principal_id="owner", expected_epoch=1,
                request_summary="Original protected project", roots=self.work.roots,
                actions=frozenset({"browser","read","write","test","execute","deploy","verify"}))
            self.work = self.store.get_work("work")
        self.turns.start(work=self.work, loop_id="loop", task_id="task",
                         context=("original", "direction", OWNER, "" if self._testMethodName.startswith("test_solo") else SUPERVISOR, "network"),
                         overall_plan="overall", conditions=conditions,
                         solo=self._testMethodName.startswith("test_solo"), initial_plan=initial,
                         project_contract=contract)
        with self.store.transaction() as db:
            db.execute("INSERT INTO conversation_network_projects VALUES('network','Loop',1,0,0)")
            db.execute("""INSERT INTO conversation_network_conversations
                (conversation_key,display_name,created_at,updated_at) VALUES(?,'Manager',0,0)""", (OWNER,))
            db.execute("INSERT INTO conversation_network_memberships VALUES('network',?,'ACTIVE',0,0)", (OWNER,))
        self.runner = self.make_runner()
        self.turns.arm("loop", OWNER)
        self.prepare(OWNER)

    def make_runner(self):
        return LoopTurnRunner(self.service, LoopTurns(self.store), lambda: snapshot(owner=self.target))

    def prepare(self, conversation):
        self.target = conversation
        self.assertEqual(self.runner.run_once()[0]["state"], "WATCHING")
        self.assertEqual(self.service.ledger.watching(), [])

    def decision(self, number, conversation, route, **fields):
        self.turns.save_plan("loop", number, conversation, plan_id=f"plan-{number}",
                             expected_revision=0, plan=PLAN)
        self.turns.decide("loop", number, conversation, decision={
            "route": route, "result": "observed result", "next_instruction": "read and verify", **fields,
        })

    def reply(self, number, conversation, expected_state="OBSERVED"):
        text = f"assistant response {number}"
        user_key = "user-first" if number == 1 else f"user-{number}"
        user_sha = _rcc_submitted_text_sha256(self.ops.sends.get(conversation, "original"))
        self.responses[conversation] = {
            "ok": True, "conversationKey": conversation, "responseTurnCount": 1,
            "generating": False, "terminal": True, "inputReady": True,
            "observationState": "TERMINAL",
            "latestUserTurnKey": user_key, "responseSourceUserTurnKey": user_key,
            "latestUserSha256": user_sha, "responseSourceUserSha256": user_sha,
            "latestUserTextOccurrenceCount": 1, "responseSourceUserTextOccurrenceCount": 1,
            "responseTurnKey": f"assistant-{number}", "responseText": text,
            "responseSha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        self.assertEqual(self.runner.run_once()[0]["state"], "OBSERVED")
        self.assertEqual(self.turns.status("loop")["turn"]["state"] if expected_state=="BLOCKED" else "OBSERVED", expected_state)

    def _solo_test_receipt(self, ref, status, evidence=None):
        self.store.begin_operation(operation_id=ref, work=self.work, principal_id="owner",
            request_digest=ref, capability="test", target="fixture", resources=(), policy_revision="test")
        self.store.finish_operation(operation_id=ref, outcome=Outcome.APPLIED, error=None, release_claims=True,
            evidence=evidence or {"kind": "unittest", "status": status,
                "returncode": 0 if status == "PASS" else 1, "source_head": "a" * 40,
                "targets": ["checks.Acceptance.test_feature"], "test_source_paths": ["checks.py"]})

    def test_solo_complete_requires_fresh_pass_and_exact_watch(self):
        self.turns.save_plan("loop",1,OWNER,plan_id="solo-plan",expected_revision=0,plan=PLAN)
        candidate={"route":"complete","result":"checked","condition_evidence":{"criterion":"fixture passed"}}
        self._solo_test_receipt("failed-test","FAIL")
        with self.assertRaisesRegex(LoopContractError,"LOOP_SOLO_FRESH_PASS_REQUIRED"):
            self.turns.decide("loop",1,OWNER,decision={**candidate,"operation_refs":["failed-test"]})
        self._solo_test_receipt("passed-test","PASS")
        with self.assertRaisesRegex(LoopContractError,"LOOP_COMPLETION_EVIDENCE_INCOMPLETE"):
            self.turns.decide("loop",1,OWNER,decision={**candidate,"condition_evidence":{},"operation_refs":["passed-test"]})
        with self.assertRaisesRegex(LoopContractError,"LOOP_SOLO_MANAGER_ONLY"):
            self.turns.decide("loop",1,OWNER,decision={"route":"handoff","result":"checked","next_instruction":"continue"})
        self.turns.decide("loop",1,OWNER,decision={**candidate,"operation_refs":["passed-test"]})
        self.assertNotEqual(self.turns.status("loop")["objective"]["run_state"],"COMPLETED")
        self.reply(1,OWNER)
        done=self.turns.status("loop")
        self.assertEqual(done["objective"]["run_state"],"COMPLETED")
        self.assertEqual(done["turn"]["response_turn_key"],"assistant-1")
        self.assertFalse(any(args.get("conversation_key")==SUPERVISOR for _,args in self.ops.calls))

    def test_solo_rejects_real_unrelated_pass_and_wrong_commit(self):
        from bct.core.models import FeatureRequest
        from bct.features.tests import TestFeature

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "checks.py").write_text(
                "import unittest\nclass Acceptance(unittest.TestCase):\n"
                "    def test_arithmetic(self): self.assertEqual(2 + 2, 4)\n"
                "    def test_feature(self): self.assertTrue(True)\n", encoding="utf-8",
            )
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True).strip()
            git("init", "-q")
            git("add", "checks.py")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
            head = git("rev-parse", "HEAD")
            with self.store.transaction() as db:
                db.execute("""UPDATE loop_recipe_objectives
                    SET conditions_json=json_set(conditions_json,'$.criterion.source_head',?)""", (head,))
            self.turns.save_plan("loop", 1, OWNER, plan_id="plan", expected_revision=0, plan=PLAN)
            decision = {"route": "complete", "result": "checked",
                        "condition_evidence": {"criterion": "verified"}}
            for ref, target in (("unrelated", "test_arithmetic"), ("relevant", "test_feature")):
                selector = "checks.Acceptance." + target
                result = TestFeature().execute(FeatureRequest("test", str(root),
                    {"kind": "unittest", "targets": [selector], "timeout_s": 10}, ()))
                self.assertEqual(result.evidence["status"], "PASS")
                self.assertEqual(result.evidence["source_head"], head)
                self.assertEqual(result.evidence["test_source_paths"], ["checks.py"])
                self._solo_test_receipt(ref, "PASS", result.evidence)
            with tempfile.TemporaryDirectory() as outside:
                Path(outside, "external_checks.py").write_bytes((root / "checks.py").read_bytes())
                with patch.dict(os.environ, {"PYTHONPATH": outside}):
                    external = TestFeature().execute(FeatureRequest("test", str(root),
                        {"kind": "unittest", "targets": ["external_checks.Acceptance.test_feature"],
                         "timeout_s": 10}, ()))
                self.assertEqual(external.evidence["status"], "PASS")
                self.assertNotIn("source_head", external.evidence)
                self.assertNotIn("test_source_paths", external.evidence)
                self._solo_test_receipt("external", "PASS", external.evidence)
                with self.store.transaction() as db:
                    db.execute("""UPDATE loop_recipe_objectives SET conditions_json=json_set(
                        conditions_json,'$.criterion.test_target','external_checks.Acceptance.test_feature')""")
                with self.assertRaisesRegex(LoopContractError, "LOOP_SOLO_CONDITION_TEST_REQUIRED"):
                    self.turns.decide("loop", 1, OWNER, decision={**decision, "operation_refs": ["external"]})
                with self.store.transaction() as db:
                    db.execute("""UPDATE loop_recipe_objectives SET conditions_json=json_set(
                        conditions_json,'$.criterion.test_target','checks.Acceptance.test_feature')""")
            self._solo_test_receipt("wrong-head", "PASS")
            for ref in ("unrelated", "wrong-head"):
                with self.subTest(ref=ref), self.assertRaisesRegex(
                        LoopContractError, "LOOP_SOLO_CONDITION_TEST_REQUIRED"):
                    self.turns.decide("loop", 1, OWNER, decision={**decision, "operation_refs": [ref]})
            self.turns.decide("loop", 1, OWNER, decision={**decision, "operation_refs": ["relevant"]})
            self.reply(1, OWNER)
            self.assertEqual(self.turns.status("loop")["objective"]["completion"]["verified_conditions"],
                             {"criterion": "relevant"})

    def test_solo_expired_response_reobserves_same_sent_turn_without_new_claim(self):
        self.decision(1, OWNER, "continue")
        self.reply(1, OWNER)
        self.prepare(OWNER)
        before = self.turns.status("loop")
        calls = list(self.ops.calls)
        with self.store._readonly() as db:
            claims = [tuple(row) for row in db.execute("SELECT * FROM resource_claims")]
        with patch("bct.loop_turns.time.time", return_value=time.time() + 86400):
            self.assertEqual(self.runner.run_once()[0]["state"], "MEASUREMENT_UNVERIFIED")
            self.assertEqual(self.runner.run_once(), [])
            expired = self.turns.status("loop")
            self.assertEqual(expired["objective"]["run_state"], "MEASUREMENT_UNVERIFIED")
            self.assertEqual(expired["receipts"], before["receipts"])
            resumed = self.turns.resume("loop", 2, OWNER, "observe original response")
            self.assertEqual(resumed["turn"]["watch_id"], before["turn"]["watch_id"])
            self.assertEqual(resumed["receipts"], before["receipts"])
            self.reply(2, OWNER, expected_state="BLOCKED")
        self.assertEqual(self.ops.calls, calls)
        with self.store._readonly() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM resource_claims")], claims)

    def test_solo_planning_before(self):
        self._planning_scenario(evidence=False)

    def test_solo_planning_after_evidence(self):
        self._planning_scenario(evidence=True)

    def test_solo_planning_single_stage_evidence(self):
        stage = {"id": "summary", "goal": "Write a small summary", "work": "Read, sum, and write",
                 "deliverable": "summary.txt", "acceptance": "Check title and total",
                 "requirements": ["title", "value"], "depends_on": []}
        before = list(self.ops.calls)
        saved = self.turns.save_plan("loop", 1, OWNER, plan_id="small", expected_revision=0,
                                     plan={"stages": [stage], "active_stage_id": "summary"})
        self.assertEqual(saved["plan"]["plan"]["stages"], [stage])
        self.assertEqual(self.ops.calls, before)

    @staticmethod
    def _summary_roadmap():
        locate = {"id": "locate", "goal": "Find the correct input", "work": "Check current.txt first",
                  "deliverable": "Verified source", "acceptance": "Read a source containing a title and integers",
                  "requirements": ["title", "value"], "depends_on": []}
        publish = {"id": "publish", "goal": "Produce the summary", "work": "Use the verified source",
                   "deliverable": "summary.txt",
                   "acceptance": "Pinned tests prove the preserved title and correct total",
                   "requirements": ["title", "value"], "depends_on": ["locate"]}
        return {"plan_id": "report", "stages": [locate, publish], "active_stage_id": "locate"}

    def _planning_scenario(self, *, evidence):
        from bct.features.files import FileReadFeature
        from bct.features.tests import TestFeature

        def run(feature, ref, arguments):
            request = feature.prepare(work=self.work, arguments=arguments)
            self.store.begin_operation(operation_id=ref, work=self.work, principal_id="owner",
                request_digest=ref, capability=feature.capability, target=request.target,
                resources=(), policy_revision="test")
            result = feature.execute(request)
            self.store.finish_operation(operation_id=ref, outcome=result.outcome,
                evidence=result.evidence, error=None, release_claims=True)
            return result

        incoming = self.root / "incoming.txt"
        incoming.write_text("Weekly totals\n8\n9", encoding="utf-8")
        read = FileReadFeature()
        locate, publish = self._summary_roadmap()["stages"]
        optimistic = dict(PLAN, steps="Write summary from current.txt", verification="Check the result")
        first = {"stages": [locate, publish], "active_stage_id": "locate"} if evidence else optimistic
        if evidence:
            with self.assertRaisesRegex(LoopContractError, "LOOP_PLAN_REQUIREMENTS_INCOMPLETE"):
                self.turns.save_plan("loop", 1, OWNER, plan_id="report", expected_revision=0,
                    plan={"stages": [{**locate, "requirements": ["title"]}], "active_stage_id": "locate"})
            with self.assertRaisesRegex(LoopContractError, "LOOP_PLAN_PREREQUISITE_EVIDENCE_REQUIRED"):
                self.turns.save_plan("loop", 1, OWNER, plan_id="report", expected_revision=0,
                    plan={**first, "active_stage_id": "publish"})
        if evidence:
            before = self.turns.status("loop")
            self.assertEqual(before["turn"]["state"], "WATCHING")
            self.assertEqual(before["plan"]["revision"], 1)
            self.assertEqual(before["plan"]["plan"]["active_stage_id"], "locate")
        else:
            before = self.turns.save_plan("loop", 1, OWNER, plan_id="report", expected_revision=0, plan=first)
        listing = run(read, "find-input", {"operation": "directory_tree", "path": str(self.root), "depth": 1})
        self.assertIn("incoming.txt", json.dumps(listing.output))
        self.assertNotIn("current.txt", json.dumps(listing.output))
        run(read, "read-fallback", {"path": str(incoming)})
        self.turns.decide("loop", 1, OWNER, decision={"route": "continue", "result": "current.txt absent",
            "next_instruction": "Use the source observation to check incoming.txt instead.",
            "operation_refs": ["find-input", "read-fallback"]})
        self.reply(1, OWNER)
        self.prepare(OWNER)
        after = {"stages": [locate, {**publish, "work": "Use incoming.txt, verified by read-fallback"}],
                 "active_stage_id": "publish", "stage_evidence": {"locate": ["read-fallback"]},
                 "revision": {"observed": "current.txt is missing; incoming.txt has title and integers 8 and 9",
                              "next_action": "Write summary.txt from incoming.txt",
                              "operation_refs": ["find-input", "read-fallback"]}} if evidence else optimistic
        if evidence:
            for altered, reason in (
                ({k: v for k, v in after.items() if k != "revision"}, "LOOP_PLAN_REVISION_EVIDENCE_REQUIRED"),
                ({**after, "revision": {**after["revision"], "operation_refs": ["missing-receipt"]}},
                 "LOOP_PLAN_EVIDENCE_RECEIPT_REQUIRED"),
            ):
                with self.assertRaisesRegex(LoopContractError, reason):
                    self.turns.save_plan("loop", 2, OWNER, plan_id="report", expected_revision=1, plan=altered)
        revised = self.turns.save_plan("loop", 2, OWNER, plan_id="report", expected_revision=1, plan=after)
        lines = incoming.read_text(encoding="utf-8").splitlines()
        output = self.root / "summary.txt"
        output.write_text(lines[0] + "\nTotal: " + str(sum(map(int, lines[1:]))), encoding="utf-8")
        title_ref, value_ref = "test-title", "test-value"
        for ref, key in ((title_ref, "title"), (value_ref, "value")):
            tested = run(TestFeature(), ref, {"cwd": str(self.root / "verification"),
                "kind": "unittest", "targets": ["checks.Acceptance.test_" + key]})
            self.assertEqual(tested.evidence["status"], "PASS")
            self.assertTrue(tested.evidence.get("test_source_paths"))
        result = {"route": "complete", "result": "summary.txt finished",
                  "condition_evidence": {"title": "summary.txt line 1", "value": "summary.txt line 2"},
                  "operation_refs": [title_ref, value_ref]}
        if evidence:
            self.assertEqual(revised["objective"]["remaining_requirements"], ["title", "value"])
            with self.assertRaisesRegex(LoopContractError, "LOOP_SOLO_CONDITION_TEST_REQUIRED"):
                self.turns.decide("loop", 2, OWNER, decision={**result, "operation_refs": [title_ref]})
        self.turns.decide("loop", 2, OWNER, decision=result)
        self.reply(2, OWNER)
        completed = self.turns.status("loop")["objective"]
        self.assertEqual(completed["run_state"], "COMPLETED")
        if evidence:
            self.assertEqual(completed["remaining_requirements"], [])
        if target := os.environ.get("BCT_LOOP_PLANNING_EVIDENCE_DIR"):
            (Path(target) / ("after.json" if evidence else "before.json")).write_text(
                json.dumps({"first_plan": before["plan"], "next_plan": revised["plan"],
                            "result": output.read_text(), "observed": listing.evidence,
                            "completion": completed["completion"]}, indent=2), encoding="utf-8")

    def _create_late_unknown(self):
        self.store.begin_operation(operation_id="late-unknown", work=self.work, principal_id="owner",
            request_digest="late", capability="browser", target=OWNER, resources=("late-resource",),
            policy_revision="test")
        self.store.finish_operation(operation_id="late-unknown", outcome=Outcome.UNKNOWN,
                                    error="uncertain", evidence={"fixture": True}, release_claims=False)

    def _late_unknown_snapshot(self):
        with self.store._readonly() as db:
            return tuple(tuple(db.execute(
                f"SELECT * FROM {table} WHERE operation_id='late-unknown'").fetchone())
                for table in ("operations", "resource_claims"))

    def test_solo_late_unknown_blocks_next_turn_at_observation(self):
        self.decision(1, OWNER, "continue")
        self._create_late_unknown()
        original = self._late_unknown_snapshot()
        self.reply(1, OWNER, expected_state="BLOCKED")
        turn = self.turns.status("loop")["turn"]
        self.assertEqual(turn["turn"], 1)
        self.assertEqual(turn["response_turn_key"], "assistant-1")
        self.assertEqual(turn["decision"]["blocked_reason"], "LOOP_SOLO_RECONCILIATION_REQUIRED")
        self.assertFalse(self.ops.sends)
        self.assertEqual(self._late_unknown_snapshot(), original)

    def test_solo_late_unknown_after_prearm_blocks_send_admission(self):
        self.decision(1, OWNER, "continue")
        self.reply(1, OWNER)
        original_run = self.ops.run
        prior = []
        def race(**kwargs):
            result = original_run(**kwargs)
            if kwargs["arguments"]["command"] == "send-delayed-message":
                self._create_late_unknown()
                prior.append(self._late_unknown_snapshot())
            return result
        self.ops.run = race
        events = self.runner.run_once()
        self.assertEqual(events[0]["state"], "LOOP_SOLO_RECONCILIATION_REQUIRED")
        status = self.turns.status("loop")
        self.assertEqual(status["turn"]["turn"], 2)
        self.assertEqual(status["turn"]["state"], "PREPARING")
        self.assertFalse(self.ops.sends)
        self.assertNotIn(status["turn"]["send_operation_id"], status["receipts"])
        self.assertEqual(self._late_unknown_snapshot(), prior[0])

    def test_solo_unknown_claim_cannot_trigger_a_another_turn(self):
        self.store.begin_operation(operation_id="original-effect",work=self.work,principal_id="owner",
            request_digest="original",capability="browser",target=OWNER,resources=("fixture",),policy_revision="test")
        self.store.finish_operation(operation_id="original-effect",outcome=Outcome.UNKNOWN,error="uncertain",
            evidence={},release_claims=False)
        self.turns.save_plan("loop",1,OWNER,plan_id="solo-plan",expected_revision=0,plan=PLAN)
        result={"route":"continue","result":"unknown","next_instruction":"do not replay"}
        with self.assertRaisesRegex(LoopContractError,"LOOP_SOLO_RECONCILIATION_REQUIRED"):
            self.turns.decide("loop",1,OWNER,decision=result)
        self.turns.decide("loop",1,OWNER,decision={**result,"route":"blocked"})
        self.reply(1,OWNER,expected_state="BLOCKED")
        with self.assertRaisesRegex(LoopContractError,"LOOP_SOLO_RECONCILIATION_REQUIRED"):
            self.turns.resume("loop",1,OWNER,"resume")
        self.assertFalse(self.ops.sends)

    def _gate_training_plan(self, turn):
        self.prepare(OWNER)
        self.turns.save_plan("loop", turn, OWNER, plan_id="report", expected_revision=turn - 1,
            plan={**self._summary_roadmap(), "revision": {"observed": "Prior observed result",
                  "next_action": "Reassess the remaining outcome", "response_turn_key": f"assistant-{turn - 1}"}})

    def _gate_criterion_receipt(self, ref, key, *, unrelated=False):
        pin = self.turns.status("loop")["objective"]["completion_conditions"][key]
        self._solo_test_receipt(ref, "PASS", evidence={"kind": "unittest", "status": "PASS",
            "returncode": 0, "source_head": pin["source_head"], "test_source_paths": ["checks.py"],
            "targets": ["checks.Acceptance.test_unrelated" if unrelated else pin["test_target"]]})

    def _gate_read_receipt(self, ref, value, *, relative_path="alternate-input.txt"):
        from bct.features.files import FileReadFeature
        path = self.root / relative_path
        path.write_text(value, encoding="utf-8")
        feature = FileReadFeature()
        request = feature.prepare(work=self.work, arguments={"operation": "file", "path": str(path)})
        result = feature.execute(request)
        self.store.begin_operation(operation_id=ref, work=self.work, principal_id="owner",
            request_digest=ref, capability="read", target=request.target, resources=(), policy_revision="test")
        self.store.finish_operation(operation_id=ref, outcome=result.outcome, error=None,
            release_claims=True, evidence=result.evidence)

    def _gate_decide(self, turn, refs, instruction, *, review=True, route="continue"):
        return self.turns.decide("loop", turn, OWNER, decision={"route": route,
            "delay_seconds": 2 if route == "wait" else 0,
            "result": "Review this outcome against the original request", "next_instruction": instruction,
            "request_review": [{"source": "original" if review else "rewritten request", "state": "pending",
                "finding": "Keep checking the report result", "requirements": ["title", "value"]}],
            "operation_refs": refs})["turn"]["decision"]

    def test_solo_planning_outcome_gate_rejects_irrelevant_pass_and_invalid_review(self):
        self._gate_criterion_receipt("green-but-unrelated", "title", unrelated=True)
        before = self.turns.status("loop")["turn"]
        with self.assertRaisesRegex(LoopContractError, "LOOP_ORIGINAL_REQUEST_COVERAGE_INCOMPLETE"):
            self._gate_decide(1, ["green-but-unrelated"], "Check other input", review=False)
        self.assertEqual(self.turns.status("loop")["turn"], before)
        self.assertFalse(self.ops.sends)
        decision = self._gate_decide(1, ["green-but-unrelated"], "Check other input")
        self.assertEqual(decision["route"], "blocked")
        self.assertEqual(decision["blocked_reason"], "LOOP_SOLO_OUTCOME_PROGRESS_REQUIRED")
        self.reply(1, OWNER, expected_state="BLOCKED")
        self.assertFalse(self.ops.sends)

    def test_solo_planning_outcome_gate_new_requirement_advances_but_same_pass_reworded_stops(self):
        self._gate_criterion_receipt("title-original", "title")
        first = self._gate_decide(1, ["title-original"], "Verify the total now")
        self.assertEqual(first["route"], "continue")
        self.reply(1, OWNER)
        self._gate_training_plan(2)
        self._gate_criterion_receipt("value-first", "value")
        second = self._gate_decide(2, ["value-first"], "Compare the report")
        self.assertEqual(second["route"], "continue")
        self.reply(2, OWNER)
        self._gate_training_plan(3)
        self._gate_criterion_receipt("value-repeat-fresh-id", "value")
        third = self._gate_decide(3, ["value-repeat-fresh-id"], "Take another look at our checked output")
        self.assertEqual(third["route"], "blocked")
        self.assertEqual(third["blocked_reason"], "LOOP_SOLO_OUTCOME_PROGRESS_REQUIRED")
        sends = dict(self.ops.sends)
        self.reply(3, OWNER, expected_state="BLOCKED")
        self.assertEqual(self.ops.sends, sends)

    def test_solo_planning_outcome_gate_novel_diagnostic_can_change_approach_then_retry_stops(self):
        self._gate_read_receipt("diagnostic-one", "First input candidate")
        first = self._gate_decide(1, ["diagnostic-one"], "Inspect the first candidate")
        self.assertEqual(first["route"], "continue")
        self.reply(1, OWNER)
        self._gate_training_plan(2)
        self._gate_read_receipt("diagnostic-two", "Second input has the required source data")
        second = self._gate_decide(2, ["diagnostic-two"], "Build the report using the alternate input")
        self.assertEqual(second["route"], "continue")
        self.reply(2, OWNER)
        self._gate_training_plan(3)
        self._gate_read_receipt("diagnostic-reworded", "Second input has the required source data")
        third = self._gate_decide(3, ["diagnostic-reworded"], "Build again with the secondary source")
        self.assertEqual(third["route"], "blocked")
        self.assertEqual(third["blocked_reason"], "LOOP_SOLO_OUTCOME_PROGRESS_REQUIRED")

    def test_solo_planning_outcome_gate_unrelated_canary_read_or_wait(self):
        self._gate_read_receipt("canary-read", "A changing unrelated file", relative_path="canary.txt")
        decision = self._gate_decide(1, ["canary-read"], "Try a reworded next action", route="wait")
        self.assertEqual(decision["route"], "blocked")
        self.assertEqual(decision["blocked_reason"], "LOOP_SOLO_OUTCOME_PROGRESS_REQUIRED")
        self.assertIn("Stopped without scheduling another turn", decision["result"])
        self.reply(1, OWNER, expected_state="BLOCKED")
        self.assertFalse(self.ops.sends)

    def test_solo_project_completion_candidate_only(self):
        """A second project proves outcome and protected behavior without granting broader effects."""
        self.exercise_guarded_project()

    def test_solo_project_completion_rechecks_at_watch(self):
        self.exercise_guarded_project(changed_after_decision=True)

    def test_solo_project_can_adapt_to_bound_candidate_read(self):
        self.exercise_guarded_project(observe_candidate_failure=True)

    def exercise_guarded_project(self, *, changed_after_decision=False, observe_candidate_failure=False):
        from bct.core.models import AuthorizationError, Principal
        from bct.core.operations import OperationCoordinator
        from bct.core.policy import Policy
        from bct.features.files import FileReadFeature, FileWriteFeature
        from bct.features.tests import TestFeature
        policy = self.root / "policy.toml"
        policy.write_text('[policy]\nnormal_actions=["read","write","test","execute","deploy","verify"]\napproval_actions=[]\n')
        operations = OperationCoordinator(store=self.store, policy=Policy(policy))
        for feature in (FileReadFeature(), FileWriteFeature(), TestFeature(),
                        *[SimpleNamespace(capability=capability) for capability in ("execute", "deploy", "verify")]):
            operations.register(feature)
        actions = frozenset({"read","write","test","execute","deploy","verify"})
        owner = Principal("owner", "test", actions)

        def run(ref, capability, args, user=owner):
            return operations.run(principal=user, work_id="work", operation_id=ref, capability=capability,
                                  arguments=args, expected_assignment_epoch=1)
        def write(ref, folder, filename, content):
            return run(ref, "write", {"path": str(folder / filename), "content": content, "expected_absent": True})
        def test(ref, folder, filename, expected):
            return run(ref, "test", {"cwd": str(folder), "kind":"file_sha256", "targets":[filename],
                       "source_files":{filename:hashlib.sha256(expected.encode()).hexdigest()}})
        candidate, experiment, production = [self.root / folder for folder in ("candidate", "experiment", "production")]
        production.mkdir()
        operation = {"path": str(production / "existing.txt"), "content": "not authorized", "expected_absent": True}
        before = self.turns.status("loop")["objective"]["project_contract"]
        for ref, cap, args in (("forbid-prod", "write", operation),
                               ("forbid-shell", "execute", {"cwd": str(candidate), "argv":["not-running"]}),
                               ("forbid-promotion", "deploy", {}),
                               ("forbid-delegated-verify", "verify", {}),
                               ("forbid-unsandboxed-test", "test", {"cwd": str(candidate), "kind":"node_test"})):
            with self.assertRaisesRegex(AuthorizationError, "LOOP_PROJECT_EFFECT_NOT_ALLOWED"):
                run(ref, cap, args)
        with self.assertRaisesRegex(AuthorizationError, "LOOP_PROJECT_OWNER_OR_EPOCH_CHANGED"):
            run("forbid-handoff", "write", operation, user=Principal("other", "test", actions))
        self.assertEqual(self.store.get_work("work").owner_principal_id, "owner")
        with self.assertRaisesRegex(LoopContractError, "LOOP_PROJECT_CONTRACT_IMMUTABLE"):
            self.turns.save_plan("loop", 1, OWNER, plan_id="guarded", expected_revision=1,
                                 plan={"project_contract":{"candidate_root":"production"}})
        # Even a legitimate expansion of the outer Work is not an expansion of the project envelope.
        self.store.update_work_scope(work_id="work", principal_id="owner", expected_epoch=1,
            request_summary="Wider Work only", roots=(*self.work.roots, str(production)), actions=self.work.actions)
        with self.assertRaisesRegex(AuthorizationError, "LOOP_PROJECT_EFFECT_NOT_ALLOWED"):
            run("forbid-prod-after-scope-update", "write", operation)
        self.assertEqual(self.turns.status("loop")["objective"]["project_contract"], before)
        self.assertFalse((production / "existing.txt").exists())
        active_turn = 1
        if observe_candidate_failure:
            wrong = "restore lost the note"
            write("initial-candidate", candidate, "restored.txt", wrong)
            read = run("bounded-read", "read", {"path": str(candidate / "restored.txt"),"operation":"file"})
            self.assertEqual(read.output["text"], wrong)
            pending = [{"source":"original", "state":"pending", "finding":"Bound candidate restore is incorrect",
                        "requirements":["restore-text","preserve-order"]}]
            first = self.turns.decide("loop",1,OWNER,decision={"route":"continue","result":"Original text was not restored",
                "next_instruction":"Replace the incorrect candidate output and verify both outcomes",
                "operation_refs":["bounded-read"],"request_review":pending})
            self.assertEqual(first["turn"]["decision"]["route"], "continue")
            self.reply(1, OWNER)
            self.prepare(OWNER)
            roadmap = self.turns.status("loop")["plan"]["plan"]
            self.turns.save_plan("loop",2,OWNER,plan_id="guarded",expected_revision=1,
                plan={**roadmap,"revision":{"observed":"Candidate restore text differs",
                    "next_action":"Make bounded replacement", "operation_refs":["bounded-read"]}})
            run("replace-bad-candidate", "write", {"path":str(candidate/"restored.txt"),
                "content":"correct note","expected_sha256":hashlib.sha256(wrong.encode()).hexdigest()})
            active_turn = 2
        results = {}
        for folder in (experiment, candidate):
            for requirement, (name, output) in self.project_outputs.items():
                tag = folder.name + "-" + requirement
                if not (observe_candidate_failure and folder == candidate and requirement == "restore-text"):
                    self.assertEqual(write("write-" + tag, folder, name, output).outcome, Outcome.APPLIED)
                result = test("test-" + tag, folder, name, output)
                self.assertEqual(result.evidence["status"], "PASS")
                results[tag] = "test-" + tag
        review = [{"source":"original", "state":"verified", "finding":"Exact original outcome and protection.",
                   "requirements":["preserve-order","restore-text"]}]
        decision = {"route":"complete", "result":"Restored text and original group order",
                    "condition_evidence":{"preserve-order":"candidate order", "restore-text":"candidate text"},
                    "request_review":review}
        with self.assertRaisesRegex(LoopContractError, "LOOP_SOLO_FRESH_PASS_REQUIRED"):
            self.turns.decide("loop", active_turn, OWNER, decision={**decision,"operation_refs":[
                results["experiment-preserve-order"],results["experiment-restore-text"]]})
        with self.assertRaisesRegex(LoopContractError, "LOOP_SOLO_CONDITION_TEST_REQUIRED"):
            self.turns.decide("loop", active_turn, OWNER, decision={**decision,"operation_refs":[
                results["candidate-restore-text"],results["experiment-preserve-order"]]})
        exact = {**decision, "operation_refs":[results["candidate-restore-text"],results["candidate-preserve-order"]]}
        changed = candidate / "group-order.txt"
        changed.write_text("wrong byte after the PASS")
        with self.assertRaisesRegex(LoopContractError, "LOOP_PROJECT_CANDIDATE_EVIDENCE_CHANGED"):
            self.turns.decide("loop", active_turn, OWNER, decision=exact)
        changed.write_text("a,b")
        self.turns.decide("loop", active_turn, OWNER, decision=exact)
        with self.assertRaisesRegex(AuthorizationError, "LOOP_PROJECT_EFFECT_NOT_ALLOWED"):
            write("no-change-while-terminal", candidate, "new.txt", "too late")
        if changed_after_decision:
            # Simulates a change outside the guarded BCT Work; the terminal Watch must not bless it.
            changed.write_text("out-of-band change before terminal observation")
            self.reply(active_turn, OWNER, expected_state="BLOCKED")
            state = self.turns.status("loop")
            self.assertNotEqual(state["objective"]["run_state"], "COMPLETED")
            self.assertIsNone(state["objective"]["completion"])
            self.assertEqual(state["turn"]["decision"]["blocked_reason"], "LOOP_PROJECT_CANDIDATE_EVIDENCE_CHANGED")
        else:
            self.reply(active_turn, OWNER)
            self.assertEqual(self.turns.status("loop")["objective"]["run_state"], "COMPLETED")
            with self.assertRaisesRegex(AuthorizationError, "LOOP_PROJECT_EFFECT_NOT_ALLOWED"):
                write("no-change-after-close", candidate, "new.txt", "too late")

    def test_solo_no_progress_pauses_then_manager_resume(self):
        for n in range(1,4):
            if n>1: self.prepare(OWNER)
            self.decision(n,OWNER,"continue")
            if n<3:
                self.reply(n,OWNER)
        # Third no-progress result is observed and blocked rather than sent onward.
        self.assertEqual(self.turns.status("loop")["turn"]["decision"]["route"],"blocked")
        with self.assertRaisesRegex(LoopContractError,"LOOP_BLOCKED_MANAGER_RESUME_REQUIRED"):
            self.turns.resume("loop",3,OWNER,"resume")
        self.reply(3,OWNER,expected_state="BLOCKED")
        self.assertEqual(self.turns.resume("loop",3,OWNER,"new verification evidence")["turn"]["turn"],4)

    def test_multi_turn_dubbing_plan_carries_quality_failure_and_next_step(self):
        plan = dict(PLAN, target="324-second source, cues 12 and 17",
                    inputs="Review manifest and the existing Qwen Base worker",
                    deliverables="Sentence-level Korean WAV and cue comparison record",
                    dependencies="Approved reference and original cue timestamps",
                    blockers="Cue 12 needs listening to distinguish intended repetition",
                    active_stage_id="sentence-trial",
                    stages=[
                        {"id": "sentence-trial", "goal": "Natural continuous speech",
                         "work": "Compare source timing with two whole-sentence trials",
                         "deliverable": "Timed Korean trial WAVs and evaluation",
                         "acceptance": "No missing words; timing and prosody heard in comparison",
                         "depends_on": []},
                        {"id": "whole-file", "goal": "Complete the first source file",
                         "work": "Apply the accepted synthesis settings and assemble the timeline",
                         "deliverable": "324-second dubbed audio",
                         "acceptance": "Listen for gaps and check all required lines",
                         "depends_on": ["sentence-trial"]},
                    ])
        with self.assertRaisesRegex(LoopContractError, "LOOP_PLAN_ACTIVE_STAGE_INVALID"):
            self.turns.save_plan("loop", 1, OWNER, plan_id="dubbing", expected_revision=0,
                                 plan=dict(plan, active_stage_id="unknown"))
        with self.assertRaisesRegex(LoopContractError, "LOOP_PLAN_STAGE_DEPENDENCY_INVALID"):
            self.turns.save_plan("loop", 1, OWNER, plan_id="dubbing", expected_revision=0,
                                 plan=dict(plan, stages=list(reversed(plan["stages"]))))
        saved = self.turns.save_plan("loop", 1, OWNER, plan_id="dubbing",
                                     expected_revision=0, plan=plan)
        self.assertEqual(saved["plan"]["plan"], plan)
        self.turns.record_progress("loop", 1, OWNER, plan_id="dubbing", revision=1,
                                   progress={"completed": 1, "total": 2, "evidence": "Cue 17 draft"})
        decision = {"route": "continue", "result": "One draft; one unresolved cue",
                    "next_instruction": "Compare cue 12 with the original audio."}
        with self.assertRaisesRegex(LoopContractError, "LOOP_TURN_REVIEW_REQUIRED"):
            self.turns.decide("loop", 1, OWNER, decision=decision)
        decision["turn_review"] = {
            "delivered": "Cue 17 trial WAV",
            "verification": "Korean text matched; listening review still pending",
            "unfinished": "Cue 12 repetition unclear; compare source and draft by ear",
        }
        self.turns.decide("loop", 1, OWNER, decision=decision)
        self.reply(1, OWNER)
        self.prepare(OWNER)
        resumed = self.turns.status("loop")
        self.assertEqual(resumed["previous_turn"]["decision"]["turn_review"], decision["turn_review"])
        self.assertEqual(resumed["previous_turn"]["decision"]["active_stage_id"], "sentence-trial")
        self.assertEqual(resumed["plan"]["plan"]["stages"], plan["stages"])
        self.assertEqual(resumed["plan"]["revision"], 1)
        self.assertEqual(resumed["progress"]["completed"], 1)
        with self.assertRaisesRegex(LoopContractError, "LOOP_PLAN_STAGE_HISTORY_REQUIRED"):
            self.turns.save_plan("loop", 2, OWNER, plan_id="dubbing", expected_revision=1,
                                 plan=dict(plan, stages=plan["stages"][:1]))
        revised = self.turns.save_plan("loop", 2, OWNER, plan_id="dubbing", expected_revision=1,
                                       plan=dict(plan, steps="Compare cue 12 with source audio"))
        self.assertEqual(revised["plan"]["revision"], 2)
        self.assertIsNone(revised["progress"])
        self.assertEqual(revised["previous_plan_progress"]["evidence"], "Cue 17 draft")
        self.assertIsNone(revised["objective"]["completion"])

    def test_new_prepared_start_preserves_observed_watch_without_a_decision(self):
        self.reply(1, OWNER)
        old = self.turns.status("loop")
        self.assertEqual(old["objective"]["run_state"], "BLOCKED")
        new = dict(work=self.work, loop_id="new-loop", task_id="new-task",
                   context=("new", "direction", OWNER, SUPERVISOR, "new-network"),
                   overall_plan="overall", conditions={"criterion": "result"})
        with self.assertRaisesRegex(LoopContractError, "LOOP_MANAGER_PROJECT_OR_TASK_ALREADY_BOUND"):
            self.turns.start(**new)
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET decision_json='{}' WHERE loop_id='loop'")
        with self.assertRaisesRegex(LoopContractError, "LOOP_MANAGER_PROJECT_OR_TASK_ALREADY_BOUND"):
            self.turns.start(**new, replace_observed_first_watch=True)
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET decision_json=NULL WHERE loop_id='loop'")
        self.turns.start(**new, replace_observed_first_watch=True)
        saved = self.turns.status("loop")
        self.assertEqual(saved["objective"]["run_state"], "SUPERSEDED")
        self.assertIsNone(saved["objective"]["completion"])
        self.assertEqual(saved["turn"], old["turn"])
        self.assertEqual(saved["receipts"], old["receipts"])
        self.assertEqual(self.turns.previous_manager_scope(self.work, OWNER), "network")
        with self.assertRaisesRegex(LoopContractError, "LOOP_RUN_SUPERSEDED"):
            self.turns.resume("loop", 1, OWNER, "resume old turn")
        self.assertEqual(len(self.ops.calls), 1)

    def test_resume_prearms_a_new_message_after_an_already_terminal_response(self):
        self.reply(1, OWNER)
        previous = self.turns.status("loop")
        self.assertEqual(previous["turn"]["state"], "BLOCKED")
        self.ops.baselines[OWNER] = self.responses[OWNER]

        resumed = self.turns.resume("loop", 1, OWNER, "resume the same work")
        self.assertEqual(resumed["objective"]["run_state"], "WAITING")
        self.assertEqual(resumed["turn"]["source_turn"], 1)
        self.assertEqual(resumed["turn"]["conversation_key"], OWNER)
        self.assertEqual(resumed["previous_turn"], previous["turn"])
        with self.assertRaisesRegex(LoopContractError, "LOOP_BLOCKED_MANAGER_RESUME_REQUIRED"):
            self.turns.resume("loop", 1, OWNER, "resume the same work")

        self.prepare(OWNER)
        status = self.turns.status("loop")
        for field in ("watch_operation_id", "send_operation_id"):
            self.assertEqual(status["receipts"][status["turn"][field]]["outcome"], "APPLIED")
        self.assertEqual(status["receipts"][previous["turn"]["watch_operation_id"]],
                         previous["receipts"][previous["turn"]["watch_operation_id"]])
        self.assertIn("resume the same work", self.ops.sends[OWNER])
        self.assertEqual([args["command"] for _, args in self.ops.calls],
                         ["send-delayed-message", "send-delayed-message", "send-message"])

    def test_initial_watch_registers_before_fallback_and_never_sends(self):
        self.reply(1, OWNER)
        context = ("original", "direction", OWNER, SUPERVISOR, "new-network")
        self.turns.start(work=self.work, loop_id="new-loop", task_id="new-task",
                         context=context, overall_plan="overall",
                         conditions={"criterion": "result"}, replace_observed_first_watch=True)
        with self.store.transaction() as db:
            db.execute("INSERT INTO conversation_network_projects VALUES('new-network','New Loop',1,0,0)")
            db.execute("UPDATE conversation_network_memberships SET activity='EXCLUDED' WHERE project_id='network'")
            db.execute("INSERT INTO conversation_network_memberships VALUES('new-network',?,'ACTIVE',0,0)", (OWNER,))
        self.turns.arm("new-loop", OWNER, recovery_delay=30)
        self.assertEqual(self.turns.due(), [])
        target = dict(conversation_key=OWNER, instance_id="a"*32, session_id="b"*32,
                      tab_id=2, window_id=3)
        self.assertEqual(self.runner.register_initial_watch("new-loop", target), "WATCHING")
        status = self.turns.status("new-loop")
        self.assertEqual(status["turn"]["state"], "WATCHING")
        self.assertEqual(status["receipts"][status["turn"]["watch_operation_id"]]["outcome"], "APPLIED")
        self.assertEqual([args["command"] for _, args in self.ops.calls], ["send-delayed-message"] * 2)

    def test_new_start_preserves_a_late_first_watch_receipt(self):
        row = self.turns.due()[0]
        with self.store.transaction() as db:
            db.execute("DELETE FROM delayed_send_watches WHERE task_id=?", (row["watch_id"],))
            db.execute("""UPDATE operations SET outcome='NOT_APPLIED',
                       error='DELAYED_PREARM_RESPONSE_ALREADY_TERMINAL' WHERE operation_id=?""",
                       (row["watch_operation_id"],))
        self.turns.update(row, "BLOCKED")
        old = self.turns.status("loop")
        self.turns.start(work=self.work, loop_id="new-loop", task_id="new-task",
                         context=("new", "direction", OWNER, SUPERVISOR, "new-network"),
                         overall_plan="overall", conditions={"criterion": "result"},
                         replace_observed_first_watch=True)
        saved = self.turns.status("loop")
        self.assertEqual(saved["objective"]["run_state"], "SUPERSEDED")
        self.assertEqual(saved["turn"], old["turn"])
        self.assertEqual(saved["receipts"], old["receipts"])

    def test_partial_progress_and_supervisor_rework_then_complete(self):
        self.assertEqual(len(self.ops.calls), 1)
        self.turns.save_plan("loop", 1, OWNER, plan_id="plan-1", expected_revision=0, plan=PLAN)
        self.turns.record_progress("loop", 1, OWNER, plan_id="plan-1", revision=1,
                                   progress={"completed": 3, "total": 3, "evidence": "detail checked"})
        self.turns.decide("loop", 1, OWNER, decision={
            "route": "continue", "result": "detail complete, overall incomplete",
            "next_instruction": "check remaining conditions",
        })
        self.reply(1, OWNER)
        self.runner = self.make_runner()
        self.prepare(OWNER)
        self.assertEqual(self.turns.status("loop")["progress"]["completed"], 3)
        self.assertEqual(self.turns.status("loop")["objective"]["instruction_text"], "original")
        self.assertEqual(self.turns.status("loop")["previous_turn"]["response_turn_key"], "assistant-1")
        self.decision(2, OWNER, "handoff")
        self.reply(2, OWNER)
        self.prepare(SUPERVISOR)
        self.decision(3, SUPERVISOR, "return")
        self.reply(3, SUPERVISOR)
        self.prepare(OWNER)
        self.decision(4, OWNER, "handoff")
        self.reply(4, OWNER)
        self.prepare(SUPERVISOR)
        self.decision(5, SUPERVISOR, "return")
        self.reply(5, SUPERVISOR)
        self.prepare(OWNER)
        self.turns.save_plan("loop", 6, OWNER, plan_id="plan-4", expected_revision=1, plan=PLAN)
        with self.assertRaisesRegex(LoopContractError, "LOOP_COMPLETION_EVIDENCE_INCOMPLETE"):
            self.turns.decide("loop", 6, OWNER, decision={"route": "complete", "result": "partial"})
        self.turns.decide("loop", 6, OWNER, decision={
            "route": "complete", "result": "all verified",
            "condition_evidence": {"criterion": "verified in this turn"},
        })
        self.assertIsNone(self.turns.status("loop")["objective"]["completion"])
        self.reply(6, OWNER)
        objective = self.turns.status("loop")["objective"]
        self.assertEqual(objective["run_state"], "COMPLETED")
        self.assertEqual(objective["completion"]["receipt"]["response_turn_key"], "assistant-6")
        self.assertEqual(self.runner.run_once(), [])

    def test_saved_supervisor_return_needs_the_exact_completed_user_turn(self):
        self.decision(1, OWNER, "handoff")
        self.reply(1, OWNER)
        self.prepare(SUPERVISOR)
        self.decision(2, SUPERVISOR, "return")
        original = self.turns.status("loop")["turn"]
        source_sha = _rcc_submitted_text_sha256(self.ops.sends[SUPERVISOR])
        read = {"ok": True, "conversationKey": SUPERVISOR, "responseTurnCount": 1,
                "generating": False, "latestUserTurnKey": "new-user",
                "latestUserSha256": source_sha, "latestUserTextOccurrenceCount": 1,
                "responseSourceUserTurnKey": "previous-user",
                "responseSourceUserTextOccurrenceCount": 1}
        self.responses[SUPERVISOR] = read
        self.assertEqual(self.runner.run_turn(self.turns.due(4)[0]), "WATCHING")
        read.update(completedLatestUserTurnKey="new-turn", latestUserSha256="f" * 64)
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE state='WATCHING'")
        self.assertEqual(self.runner.run_once()[0]["state"], "WATCHING")
        read.update(latestUserSha256=source_sha, latestUserTextOccurrenceCount=2)
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE state='WATCHING'")
        self.assertEqual(self.runner.run_once()[0]["state"], "WATCHING")
        read["latestUserTextOccurrenceCount"] = 1
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE state='WATCHING'")
        self.runner = self.make_runner()
        self.assertEqual(self.runner.run_once()[0]["state"], "OBSERVED")
        status = self.turns.status("loop")
        self.assertEqual(status["turn"]["conversation_key"], OWNER)
        self.assertEqual(status["supervisor_return_evidence"]["watch_operation_id"],
                         original["watch_operation_id"])
        self.assertEqual(status["supervisor_return_evidence"]["send_operation_id"],
                         original["send_operation_id"])
        self.assertEqual(sum(op == original["send_operation_id"] for op, _ in self.ops.calls), 1)
        self.prepare(OWNER)
        self.decision(3, OWNER, "complete", condition_evidence={"criterion": "verified"})
        self.reply(3, OWNER)
        self.assertEqual(self.turns.status("loop")["objective"]["run_state"], "COMPLETED")

    def test_unknown_exact_send_uses_original_watch_and_never_replays(self):
        self.decision(1, OWNER, "handoff")
        self.reply(1, OWNER)
        self.target = SUPERVISOR
        self.ops.next_outcome = Outcome.UNKNOWN
        self.ops.next_error = _UNCONFIRMED_SEND
        self.assertEqual(self.runner.run_once()[0]["state"], "SEND_RECEIPT_PENDING_OR_HELD")
        row = self.turns.status("loop")["turn"]
        binding = self.service.ledger.get(row["watch_id"], 1)
        context = json.loads(binding["context_json"])
        read = {"ok": True, "conversationKey": SUPERVISOR,
                "tabId": context["watched_tab_id"], "windowId": context["watched_window_id"],
                "latestUserTurnKey": "user-2", "latestUserSha256": context["source_send_sha256"],
                "latestUserTextOccurrenceCount": 2, "observedAt": int(time.time() * 1000) + 1}
        self.responses[SUPERVISOR] = read
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE turn=2")
        self.assertEqual(self.runner.run_once()[0]["state"], "SEND_RECEIPT_PENDING_OR_HELD")
        read["latestUserTextOccurrenceCount"] = 1
        read["tabId"] += 1
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE turn=2")
        self.assertEqual(self.runner.run_once()[0]["state"], "SEND_RECEIPT_PENDING_OR_HELD")
        read["tabId"] -= 1
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE turn=2")
        self.runner = self.make_runner()
        self.assertEqual(self.runner.run_once()[0]["state"], "WATCHING")
        receipt = self.turns.status("loop")["receipts"][row["send_operation_id"]]
        self.assertEqual(receipt["outcome"], "UNKNOWN")
        self.assertEqual(receipt["reconciliation"]["source_user_turn_key"], "user-2")
        self.assertEqual(sum(op == row["send_operation_id"] for op, _ in self.ops.calls), 1)
        with self.store._readonly() as db:
            self.assertEqual(db.execute("SELECT unresolved FROM resource_claims WHERE operation_id=?",
                                        (row["send_operation_id"],)).fetchone()[0], 0)
        self.decision(2, SUPERVISOR, "return")
        text = "exact supervisor reply"
        read.update(responseTurnCount=1, generating=False, terminal=True, inputReady=True,
                    observationState="TERMINAL", responseSourceUserTurnKey="user-2",
                    responseSourceUserSha256=context["source_send_sha256"],
                    responseSourceUserTextOccurrenceCount=1, responseTurnKey="assistant-2",
                    responseText=text, responseSha256=hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(self.runner.run_once()[0]["state"], "OBSERVED")
        self.assertEqual(self.turns.status("loop")["turn"]["conversation_key"], OWNER)
        self.ops.next_outcome = Outcome.APPLIED
        self.ops.next_error = None
        self.prepare(OWNER)
        self.decision(3, OWNER, "complete", condition_evidence={"criterion": "verified"})
        self.reply(3, OWNER)
        self.assertEqual(self.turns.status("loop")["objective"]["run_state"], "COMPLETED")

    def test_direct_manager_watch_requires_original_user_instruction(self):
        row = self.turns.due()[0]
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_v2_contexts SET instruction_text='different input'")
            db.execute("UPDATE loop_recipe_turns SET state='PREPARING' WHERE watch_id=?", (row["watch_id"],))
        result = self.runner.run_once()
        self.assertEqual(result[0]["state"], "LOOP_INITIAL_USER_INSTRUCTION_MISMATCH")
        self.assertEqual(self.turns.status("loop")["objective"]["run_state"], "BLOCKED")
        self.assertEqual(len(self.ops.calls), 1)

    def test_restart_before_send_reuses_prearmed_watch(self):
        self.decision(1, OWNER, "continue")
        self.reply(1, OWNER)
        execute = self.runner._execute

        def crash_before_send(work, operation_id, arguments, *, epoch, **guards):
            if arguments["command"] == "send-message":
                raise RuntimeError("exit before send reservation")
            return execute(work, operation_id, arguments, epoch=epoch, **guards)

        with patch.object(self.runner, "_execute", side_effect=crash_before_send):
            with self.assertRaisesRegex(RuntimeError, "exit before send reservation"):
                self.runner.run_turn(self.turns.due()[0])
        self.runner = self.make_runner()
        self.prepare(OWNER)
        self.assertEqual([call[1]["command"] for call in self.ops.calls],
                         ["send-delayed-message", "send-delayed-message", "send-message"])

    def test_solo_route_loss_keeps_existing_watch_receipt_without_replay(self):
        self.decision(1, OWNER, "continue")
        self.reply(1, OWNER)
        execute = self.runner._execute

        def pause_before_send(work, operation_id, arguments, *, epoch, **guards):
            if arguments["command"] == "send-message":
                raise RuntimeError("exit before send reservation")
            return execute(work, operation_id, arguments, epoch=epoch, **guards)

        with patch.object(self.runner, "_execute", side_effect=pause_before_send):
            with self.assertRaisesRegex(RuntimeError, "exit before send reservation"):
                self.runner.run_turn(self.turns.due()[0])
        pinned = self.turns.status("loop")
        watch = pinned["turn"]["watch_operation_id"]
        send = pinned["turn"]["send_operation_id"]
        self.assertEqual(pinned["receipts"][watch]["outcome"], "APPLIED")
        self.target = ""
        self.runner = self.make_runner()
        self.assertEqual(self.runner.run_once()[0]["state"], "LOOP_NODE_NOT_EXACT_IDLE")
        with patch("bct.loop_turns.time.time", return_value=time.time() + 20):
            self.assertEqual(self.runner.run_once()[0]["state"], "LOOP_NODE_NOT_EXACT_IDLE")
            self.assertEqual(self.runner.run_once(), [])
        held = self.turns.status("loop")
        self.assertEqual(held["route_recovery"]["next_action"], "WAIT_FOR_EXACT_OWNER_ROUTE")
        self.assertEqual(held["route_recovery"]["checks"], 2)
        self.assertEqual(held["receipts"][watch], pinned["receipts"][watch])
        self.assertEqual(held["turn"]["instruction"], pinned["turn"]["instruction"])
        self.assertEqual(held["objective"]["instruction_text"], "original")
        self.assertEqual(len(self.ops.calls), 2)
        with self.assertRaisesRegex(LoopContractError, "LOOP_ROUTE_RECHECK_REQUIRES_EMPTY_INSTRUCTION"):
            self.turns.resume("loop", 2, OWNER, "replay this text")
        with self.assertRaisesRegex(LoopContractError, "LOOP_BLOCKED_MANAGER_RESUME_REQUIRED"):
            self.turns.resume("loop", 2, SUPERVISOR, "")
        self.target = OWNER
        self.assertEqual(self.turns.resume("loop", 2, OWNER, "")["turn"]["turn"], 2)
        self.assertEqual(self.runner.run_once()[0]["state"], "WATCHING")
        self.assertNotIn("route_recovery", self.turns.status("loop"))
        self.assertEqual([operation for operation, _ in self.ops.calls[1:]], [watch, send])

    def test_restart_after_send_reuses_operations(self):
        self.decision(1, OWNER, "continue")
        self.reply(1, OWNER)
        with patch.object(self.runner.turns, "update", side_effect=RuntimeError("hard exit")):
            with self.assertRaisesRegex(RuntimeError, "hard exit"):
                self.runner.run_turn(self.turns.due()[0])
        self.runner = self.make_runner()
        self.prepare(OWNER)
        self.assertEqual(len(self.ops.calls), 3)

    def test_unknown_is_reconciled_only_from_original_receipt(self):
        self.decision(1, OWNER, "continue")
        self.reply(1, OWNER)
        self.ops.next_outcome = Outcome.UNKNOWN
        self.assertEqual(self.runner.run_once()[0]["state"], "SEND_RECEIPT_PENDING_OR_HELD")
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE state='PREPARING'")
        self.runner = self.make_runner()
        self.assertEqual(self.runner.run_once()[0]["state"], "SEND_RECEIPT_PENDING_OR_HELD")
        self.assertEqual(len(self.ops.calls), 3)

    def test_stopped_tab_records_check_recheck_without_replaying_send(self):
        self.runner.snapshot = lambda: snapshot(owner=OWNER, disconnected=True)
        self.service._activity_for = lambda _watch: {
            "kind": "CONNECTION_DISCONNECTED", "session_id": "b" * 32,
            "tab_id": 2, "window_id": 3,
        }

        def poll():
            with self.store.transaction() as db:
                db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE state='WATCHING'")
            self.assertEqual(self.runner.run_once()[0]["state"], "WATCHING")

        poll()  # One stop observation is not enough to open a recovery case.
        self.assertIsNone(self.turns.status("loop")["node_recovery"])
        poll()  # Repeated exact RCC stop signal records CHECK.
        recovery = self.turns.status("loop")["node_recovery"]
        self.assertEqual(recovery["latest_check"]["kind"], "CHECK")
        self.assertEqual(recovery["latest_check"]["evidence"]["reason"],
                         "NODE_CONNECTION_DISCONNECTED")
        self.runner = self.make_runner()  # Core runner recreation keeps the case.
        self.runner.snapshot = lambda: snapshot(owner=OWNER, disconnected=True)
        with self.store.transaction() as db:
            db.execute("UPDATE node_recovery_checks SET created_at=0 WHERE case_id=?",
                       (recovery["case_id"],))
        poll()  # Persistent failure records RECHECK, without sending again.
        recovery = self.turns.status("loop")["node_recovery"]
        self.assertEqual(recovery["latest_check"]["kind"], "RECHECK")
        self.assertEqual(len(self.ops.calls), 1)
        self.assertEqual(self.turns.status("loop")["turn"]["state"], "WATCHING")

        self.service._activity_for = lambda _watch: {}
        self.decision(1, OWNER, "continue")
        with self.store.transaction() as db:
            db.execute("UPDATE loop_recipe_turns SET due_at=0 WHERE state='WATCHING'")
        self.reply(1, OWNER)  # The original Watch can still complete safely.
