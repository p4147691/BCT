"""Public MCP contract for the new persistent Loop entry."""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import shutil
from contextlib import nullcontext
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bct.conversation_network import set_membership, upsert_conversation, upsert_project
from bct.core.models import Work
from bct.core.store import Store
from bct.integrations.rcc import RelayUnavailable
from bct.mcp_server import build_mcp
from bct.persistent_loop_runtime import PersistentLoopCoordinator
from bct.loop_turns import LoopTurnRunner, LoopTurns
from bct.send_delayed_message import SendDelayedMessageService, _rcc_submitted_text_sha256
from test_loop_turns import FakeRccOperations
from test_loop_self_dispatch import snapshot as loop_snapshot


ROOT = Path(__file__).resolve().parents[1]
MANAGER = "11111111-1111-1111-1111-111111111111"
SUPERVISOR = "22222222-2222-2222-2222-222222222222"


class NoEffects:
    capabilities = ("browser", "conversation_network_update")

    def run(self, **kwargs):
        raise AssertionError("state-only public test must not execute capabilities")


class PersistentLoopPublicTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_solo_receipt_uses_only_exact_return_for_armed_tab(self):
        prompt = "private user body for the receipt test"
        reply = "private assistant body for the receipt test"
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite")
            work_id = "source-capture-work"
            store.create_work(Work(work_id, "test", (directory,), frozenset({"browser"}), "bct-mcp-local"))
            monitor = loop_snapshot(owner=MANAGER)
            browser = Mock()
            client = browser.client
            operations = NoEffects()
            operations._features = {"browser": browser}
            server = build_mcp(SimpleNamespace(store=store, operations=operations),
                               status_provider=lambda: {"monitor": monitor}, compact_catalogue=True)
            args = {"work_id": work_id, "action": "prepare_solo", "instruction_text": prompt}
            dest = Path(directory) / "solo-prepare-capture"
            dest.mkdir()
            selector = dest / "target.json"
            target = {"instance_id": "a"*32, "session_id": "b"*32, "tab_id": 2, "window_id": 3,
                      "expires_at_unix": int(time.time()) + 300}
            selector.write_text(json.dumps(target))
            browser._read_target_state.return_value = ("b"*32, [
                {"conversationKey": MANAGER, "tabId": 2, "windowId": 3},
            ])
            observed = {"latestUserTurnKey": "turn-1", "latestUserTextOccurrenceCount": 1,
                        "latestUserSha256": _rcc_submitted_text_sha256(prompt)}

            def host_reply(**request):
                self.assertEqual(request["command"], "read-latest-assistant")
                return {"ok": True, "requestId": request["request_id"], "conversationKey": MANAGER,
                        "tabId": 2, "windowId": 3, "responseText": reply, "observedAt": 123456789,
                        **observed}

            client.request.side_effect = host_reply
            seen = set()

            async def read_receipt(reason, *, state="RETURNED"):
                result = (await server.call_tool("bct_loop_recipe", args)).structured_content
                self.assertEqual(result.get("reason", result["status"]), reason)
                cap = result["source_capture"]
                self.assertEqual(cap["state"], "RECORDED")
                self.assertNotIn(cap["receipt_id"], seen)
                seen.add(cap["receipt_id"])
                raw = (dest / (cap["receipt_id"] + ".json")).read_text()
                for private in (prompt, reply):
                    self.assertNotIn(private, raw)
                record = json.loads(raw)
                self.assertEqual(record["read_state"], state)
                self.assertEqual(record["outcome"], reason)
                if state == "RETURNED":
                    self.assertEqual(record["conversation_key"], MANAGER)
                    self.assertEqual(record["rcc"]["requestId"], client.request.call_args.kwargs["request_id"])
                    self.assertEqual(record["rcc"]["observedAt"], 123456789)
                    self.assertLessEqual(record["started_at_unix_ns"], record["read_started_at_unix_ns"])
                    self.assertLessEqual(record["read_started_at_unix_ns"], record["read_finished_at_unix_ns"])
                    self.assertLessEqual(record["read_finished_at_unix_ns"], record["finished_at_unix_ns"])
                return record

            self.assertTrue((await read_receipt("PREPARED"))["submitted_hash_matches"])
            observed["latestUserTextOccurrenceCount"] = 2
            self.assertEqual((await read_receipt("LOOP_START_SOURCE_NOT_UNIQUE"))["rcc"]["latestUserTextOccurrenceCount"], 2)
            observed.update(latestUserSha256="a"*64, latestUserTextOccurrenceCount=1)
            self.assertFalse((await read_receipt("LOOP_START_SOURCE_NOT_FOUND"))["submitted_hash_matches"])
            observed.update(latestUserSha256="", latestUserTurnKey="", latestUserTextOccurrenceCount=0)
            zero = await read_receipt("LOOP_START_SOURCE_NOT_FOUND")
            self.assertEqual(zero["rcc"]["latestUserTextOccurrenceCount"], 0)
            self.assertEqual(zero["rcc"]["latestUserTurnKey"], "")
            self.assertNotIn("submitted_hash_matches", zero)
            self.assertEqual(zero["first_submit_proof_state"], "ABSENT")
            self.assertIs(client.request.call_args.kwargs["extra"]["captureFirstSubmit"], True)
            observed.update(firstSubmitSource={"turnKey": prompt}, firstSubmitObservation=reply,
                            observationState="IN_PROGRESS", terminal=False)
            rejected = await read_receipt("LOOP_START_SOURCE_NOT_FOUND")
            self.assertEqual(rejected["first_submit_proof_state"], "REJECTED")
            self.assertEqual(rejected["invalid_fields"], ["firstSubmitObservation"])
            self.assertNotIn("firstSubmitSource", rejected["rcc"])
            observed.clear()
            missing = await read_receipt("LOOP_START_SOURCE_NOT_FOUND")
            self.assertNotIn("latestUserTextOccurrenceCount", missing["rcc"])
            self.assertNotIn("latestUserTurnKey", missing["rcc"])
            observed.update(latestUserTurnKey=prompt, latestUserTextOccurrenceCount=True, latestUserSha256=None)
            invalid = await read_receipt("LOOP_START_SOURCE_NOT_FOUND")
            self.assertCountEqual(invalid["invalid_fields"], ["latestUserTurnKey", "latestUserTextOccurrenceCount"])
            self.assertIsNone(invalid["rcc"]["latestUserSha256"])
            selector.write_text(json.dumps({**target, "session_id": "c"*32}))
            skipped = await read_receipt("LOOP_START_SOURCE_NOT_FOUND", state="NOT_VISITED")
            self.assertNotIn("rcc", skipped)
            self.assertNotIn("captureFirstSubmit", client.request.call_args.kwargs["extra"])
            self.assertNotIn("conversation_key", skipped)
            selector.write_text(json.dumps(target))
            browser._read_target_state.return_value = ("c"*32, [
                {"conversationKey": MANAGER, "tabId": 2, "windowId": 3},
            ])
            empty = await read_receipt("LOOP_START_SOURCE_UNAVAILABLE", state="NO_ENVELOPE")
            self.assertNotIn("rcc", empty)

            browser._read_target_state.return_value = ("b"*32, [
                {"conversationKey": MANAGER, "tabId": 2, "windowId": 3},
            ])
            client.request.side_effect = RelayUnavailable("RCC_TRANSPORT_NOT_STARTED")
            unavailable = await read_receipt("LOOP_START_SOURCE_UNAVAILABLE", state="NO_REPLY")
            self.assertNotIn("rcc", unavailable)
            self.assertEqual(unavailable["read_error"], "RCC_TRANSPORT_NOT_STARTED")
            client.request.side_effect = host_reply

            # An expired selector, an absent selector and start-time revalidation
            # must not persist observations from ordinary operations.
            observed.update(latestUserTurnKey="turn-1", latestUserTextOccurrenceCount=1,
                            latestUserSha256=_rcc_submitted_text_sha256(prompt))
            selector.write_text(json.dumps({**target, "expires_at_unix": int(time.time())-1}))
            for remove_selector in (False, True):
                if remove_selector:
                    selector.unlink()
                result = (await server.call_tool("bct_loop_recipe", args)).structured_content
                self.assertEqual(result["status"], "PREPARED")
                self.assertNotIn("source_capture", result)
            selector.write_text(json.dumps(target))
            recheck = (await server.call_tool("bct_loop_recipe", {
                **args, "action": "start", "solo": True, "entry_context_id": "loop-entry-" + "0"*32,
                "direction_text": "check", "overall_plan": "verify", "completion_conditions": {"r": "done"},
            })).structured_content
            self.assertEqual(recheck["reason"], "LOOP_PREPARED_SOURCE_CHANGED")
            self.assertNotIn("source_capture", recheck)
            self.assertEqual(len(list(dest.glob("*.json"))), len(seen) + 1)

    async def test_start_from_chat_uses_unique_rcc_turn_and_reuses_armed_run(self):
        await self._exercise_chat_start(solo=False)

    async def test_public_solo_prepare_start_never_discovers_supervisor(self):
        await self._exercise_chat_start(solo=True)

    async def test_connector_shape_can_prepare_and_start_solo(self):
        await self._exercise_chat_start(solo=True, connector=True)

    async def test_solo_first_submit_proof_survives_empty_prepare_and_first_watch(self):
        await self._exercise_chat_start(solo=True, connector=True, retained=True)

    @unittest.skipUnless(shutil.which("node"), "Node runtime unavailable")
    async def test_connector_file_pinned_node_without_git_full_loop(self):
        await self._exercise_chat_start(solo=True, connector=True, file_kind="node_test")

    async def test_connector_file_hash_without_git_full_loop(self):
        await self._exercise_chat_start(solo=True, connector=True, file_kind="file_sha256")

    async def test_public_guarded_project_start_and_watch_keeps_legacy_transition_closed(self):
        await self._exercise_chat_start(solo=True, connector=True, file_kind="file_sha256", project_guard=True)

    async def _exercise_chat_start(self, *, solo, connector=False, retained=False, file_kind=None,
                                   project_guard=False):
        prompt = "Start this `task` in LOOP.\n\nCheck the first Watch."
        source = "BCT Control Start this task in LOOP.\n\n\nCheck the first Watch."
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite")
            store.create_work(Work(
                "loop-public-work", "persistent loop", (directory,),
                frozenset({"browser", "conversation_network_update", "test"}), "bct-mcp-local",
            ))
            # Tool execution can occur between generation signals. The exact
            # RCC turn proof, rather than the sampled BUSY bit, must select A.
            monitor = loop_snapshot(owner=MANAGER, generating=False)
            monitor["current_nodes"]["items"].append({
                "conversation_uuid": SUPERVISOR, "status": "CONFIRMED",
                "generating": False, "roles": ["Loop Supervisor"],
            })
            original_topology = PersistentLoopCoordinator.configure_topology
            if project_guard:
                from bct.core.operations import OperationCoordinator
                from bct.core.policy import Policy
                from bct.features.conversation_network import ConversationNetworkUpdateFeature
                policy = Path(directory) / "project-policy.toml"
                policy.write_text('[policy]\nnormal_actions=["conversation_network_update","browser"]\napproval_actions=[]\n')
                operations = OperationCoordinator(store=store, policy=Policy(policy))
                operations.register(ConversationNetworkUpdateFeature(store))
                operations.register(SimpleNamespace(capability="browser"))
            else:
                operations = NoEffects()
                operations._features = {"browser": object()}
            server = build_mcp(SimpleNamespace(store=store, operations=operations),
                               status_provider=lambda: {"monitor": monitor}, compact_catalogue=True)
            arguments = {
                "action": "start", "work_id": "loop-public-work", "solo": solo,
                "instruction_text": prompt, "direction_text": "Verify results.",
                "overall_plan": "Execute and verify.",
                "completion_conditions": {"result": "Result independently verified."},
            }

            if connector:
                repo = Path(directory) / "verification"
                repo.mkdir()
                if file_kind:
                    output_bytes = b"Weekly totals\nTotal: 17"
                    pins = {"summary.txt": hashlib.sha256(output_bytes).hexdigest()}
                    target = "summary.txt"
                    if file_kind == "node_test":
                        target = "checks.cjs"
                        body = (b"const assert = require('node:assert/strict'); "
                                b"const fs = require('node:fs'); "
                                b"assert.equal(fs.readFileSync('summary.txt', 'utf8'), 'Weekly totals\\nTotal: 17');")
                        (repo / target).write_bytes(body)
                        pins[target] = hashlib.sha256(body).hexdigest()
                    condition = {"description": "Result independently verified.",
                                 "test_kind": file_kind, "test_target": target, "source_files": pins}
                    self.assertFalse((repo / ".git").exists())
                else:
                    (repo / "checks.py").write_text(
                        "import unittest\nfrom pathlib import Path\n"
                        "class Result(unittest.TestCase):\n"
                        "    def test_result(self):\n"
                        "        self.assertEqual(Path('../summary.txt').read_text(), 'Weekly totals\\nTotal: 17')\n",
                        encoding="utf8",
                    )
                    def git(*args):
                        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
                    git("init", "-q")
                    git("add", "checks.py")
                    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "verification")
                    source_head = git("rev-parse", "HEAD")
                    condition = {"description": "Result independently verified.",
                                 "test_target": "checks.Result.test_result", "source_head": source_head}
                arguments.pop("solo")
                arguments.pop("completion_conditions")
                arguments.update(action="start_solo", plan={"completion_conditions": {
                    "result": condition
                }, "initial_plan": {
                    "plan_id": "report", "active_stage_id": "verify",
                    "stages": [{"id": "verify", "depends_on": [], "goal": "Verify the requested result",
                                "work": "Check the input", "deliverable": "Report",
                                "acceptance": "Pinned test passes", "requirements": ["result"]}],
                }})
            if project_guard:
                p = arguments["plan"]
                p["completion_conditions"]["protected"] = {"description":"Preserve the current order.",
                    "test_kind":"file_sha256","test_target":"order.txt",
                    "source_files":{"order.txt":hashlib.sha256(b"a,b").hexdigest()}}
                p["initial_plan"]["stages"][0]["requirements"].append("protected")
                p["project_contract"] = {"candidate_root":"verification","protected_requirements":["protected"],
                                         "outcome_requirements":["result"]}
            async def configure(coordinator, *, loop_id, **kwargs):
                if project_guard:
                    upsert_conversation(store, conversation_key=MANAGER, display_name="Manager")
                    return await original_topology(coordinator, loop_id=loop_id, **kwargs)
                project = coordinator.commands.status(loop_id=loop_id)["context"]["network_project_id"]
                upsert_project(store, project_id=project, display_name="Test LOOP")
                upsert_conversation(store, conversation_key=MANAGER, display_name="Manager")
                set_membership(store, project_id=project, conversation_key=MANAGER)
                return {"status": "READY"}

            observed = {"ok": True, "conversationKey": MANAGER, "latestUserTurnKey": "turn-1",
                        "latestUserTextOccurrenceCount": 1,
                        "latestUserSha256": _rcc_submitted_text_sha256(source)}
            at = int(time.time() * 1000)
            if retained:
                observed["latestUserTurnKey"] = MANAGER + ":0:user"
            empty = {**observed, "latestUserTurnKey": "", "latestUserSha256": "", "latestUserTextOccurrenceCount": 0,
                     "terminal": False, "observationState": "IN_PROGRESS", "completedLatestUserTurnKey": "",
                     "observedAt": at, "tabId": 2, "windowId": 3, "firstSubmitSource": {
                         "conversationKey": MANAGER, "turnKey": observed["latestUserTurnKey"],
                         "sha256": observed["latestUserSha256"], "submittedAt": at - 300}}
            with patch("bct.send_delayed_message.SendDelayedMessageService.latest",
                       return_value={**observed, "latestUserTextOccurrenceCount": 2}), patch.object(
                           PersistentLoopCoordinator, "configure_topology", autospec=True
                       ) as topology:
                rejected = (await server.call_tool("bct_loop_recipe", arguments)).structured_content
                self.assertEqual(rejected["reason"], "LOOP_SOLO_PREPARE_REQUIRED" if solo else "LOOP_START_SOURCE_NOT_UNIQUE")
                topology.assert_not_awaited()
            with patch("bct.send_delayed_message.SendDelayedMessageService.latest",
                       return_value=empty if retained else observed), patch.object(
                           PersistentLoopCoordinator, "configure_topology", autospec=True,
                           side_effect=configure,
                       ) as topology:
                prepared = (await server.call_tool("bct_loop_recipe", {
                    "action": "prepare_solo" if connector else "prepare", "work_id": arguments["work_id"],
                    **({} if connector else {"solo": solo}),
                    "instruction_text": ("[$bct-control](app://asdk_app_6ac3a06ea58c819195b90feb131b6da5) "
                                         + prompt),
                })).structured_content
                if connector:
                    if retained:
                        for change in (
                            {"latestUserTextOccurrenceCount": None}, {"latestUserTextOccurrenceCount": 2},
                            {"latestUserTurnKey": "conflict"}, {"completedLatestUserTurnKey": "turn-1"},
                            {"terminal": True}, {"observedAt": at + 120000},
                            {"firstSubmitSource": {**empty["firstSubmitSource"], "conversationKey": SUPERVISOR}},
                        ):
                            with patch("bct.send_delayed_message.SendDelayedMessageService.latest",
                                       return_value={**empty, **change}):
                                denied = (await server.call_tool("bct_loop_recipe", {
                                    "action": "prepare_solo", "work_id": arguments["work_id"], "instruction_text": prompt,
                                })).structured_content
                            self.assertEqual(denied["reason"], "LOOP_START_SOURCE_NOT_FOUND")
                    for evidence, reason in (
                        ({"latestUserTurnKey": ""}, "LOOP_START_SOURCE_TURN_KEY_UNAVAILABLE"),
                        ({"latestUserTextOccurrenceCount": None}, "LOOP_START_SOURCE_OCCURRENCE_UNAVAILABLE"),
                        ({"latestUserTextOccurrenceCount": 2}, "LOOP_START_SOURCE_NOT_UNIQUE"),
                    ):
                        with patch("bct.send_delayed_message.SendDelayedMessageService.latest",
                                   return_value={**observed, **evidence}):
                            bad = (await server.call_tool("bct_loop_recipe", {
                                "action": "prepare_solo", "work_id": arguments["work_id"],
                                "instruction_text": prompt,
                            })).structured_content
                        self.assertEqual(bad["reason"], reason)
                        self.assertEqual(bad["source_observation"]["phase"], "prepare")
                        self.assertEqual(bad["source_observation"]["rejected_matches"][0]["conversation_key"], MANAGER)
                    with patch("bct.send_delayed_message.SendDelayedMessageService.latest",
                               return_value={**observed, "latestUserSha256": "a" * 64}):
                        mismatch = (await server.call_tool("bct_loop_recipe", {
                            "action": "prepare_solo", "work_id": arguments["work_id"],
                            "instruction_text": prompt,
                        })).structured_content
                    self.assertEqual(mismatch["reason"], "LOOP_START_SOURCE_NOT_FOUND")
                    hashes = mismatch["source_observation"]["hash_comparison"]
                    self.assertIn(_rcc_submitted_text_sha256(source), hashes["submitted_sha256"])
                    self.assertEqual(hashes["nonmatching_observation_count"], 1)
                self.assertEqual(prepared.get("status"), "PREPARED", prepared)
                self.assertEqual(prepared["effects"], "NONE_READ_ONLY")
                if solo:
                    self.assertIn("action=start_solo", prepared["next_action"])
                    for field in ("work_id", "entry_context_id", "instruction_text", "direction_text",
                                  "overall_plan", "plan.completion_conditions", "plan.initial_plan"):
                        self.assertIn(field, prepared["next_action"])
                self.assertEqual(prepared["manager"]["conversation_key"], MANAGER)
                topology.assert_not_awaited()
                start = {**arguments, "entry_context_id": prepared["entry_context_id"],
                         "instruction_text": prepared["instruction_text"]}
                if connector:
                    for provided, field in (
                        ({**start, "plan": {}}, "plan.completion_conditions"),
                        ({**start, "plan": {"completion_conditions": {"result": "plain text"}}},
                         "plan.completion_conditions.result"),
                        ({**start, "plan": {"completion_conditions": {"result": {
                            "description": "result", "test_target": "checks.test_result", "source_head": "short"
                        }}}}, "plan.completion_conditions.result.source_head"),
                    ):
                        bad = (await server.call_tool("bct_loop_recipe", provided)).structured_content
                        self.assertEqual(bad["reason"], "LOOP_SOLO_START_CONDITIONS_REQUIRED")
                        self.assertEqual(bad["input_error"]["field"], field)
                        self.assertEqual(bad["effects"], "NONE")
                    topology.assert_not_awaited()
                    start["completion_conditions"] = {}
                with patch("bct.send_delayed_message.SendDelayedMessageService.latest",
                           return_value={**observed, "latestUserTurnKey": "another-turn"}):
                    stale = (await server.call_tool("bct_loop_recipe", start)).structured_content
                self.assertEqual(stale["reason"], "LOOP_PREPARED_SOURCE_CHANGED")
                topology.assert_not_awaited()
                with patch.object(LoopTurnRunner, "register_initial_watch",
                                  return_value="WATCH_RECEIPT_PENDING_OR_HELD") as register:
                    with patch.object(PersistentLoopCoordinator,"discover_supervisor", side_effect=AssertionError("solo cannot discover Supervisor")) if solo else nullcontext():
                        started = (await server.call_tool("bct_loop_recipe", start)).structured_content
                    register.assert_called_once()
                self.assertEqual(started.get("status"), "FIRST_WATCH_UNCONFIRMED", started)
                self.assertEqual(started["objective"]["manager_conversation_key"], MANAGER)
                self.assertEqual(started["objective"]["supervisor_conversation_key"], "" if solo else SUPERVISOR)
                self.assertEqual(started["objective"]["instruction_text"], source)
                if connector:
                    self.assertEqual(started["objective"]["remaining_requirements"],
                                     ["protected", "result"] if project_guard else ["result"])
                    self.assertEqual(started["objective"]["completion_conditions"]["result"]["planning_protocol"],
                                     "evidence-v2")
                    self.assertEqual(started["plan"]["plan_id"], "report")
                    self.assertEqual(started["plan"]["revision"], 1)
                    save = {"action": "save_plan", "loop_id": started["objective"]["loop_id"],
                            "turn": 1, "conversation_key": MANAGER, "expected_revision": 1}
                    invalid = (await server.call_tool("bct_loop_recipe", {**save, "plan": {}})).structured_content
                    self.assertEqual(invalid["reason"], "LOOP_PLAN_ID_INVALID")
                    self.assertIn("top-level plan_id", invalid["next_action"])
                    pending = (await server.call_tool("bct_loop_recipe", {
                        **save, "plan_id": "report", "plan": start["plan"]["initial_plan"],
                    })).structured_content
                    self.assertEqual(pending["reason"], "LOOP_TURN_PREPARING")
                    self.assertIn("WATCHING", pending["next_action"])
                self.assertEqual(started["turn"]["state"], "PREPARING")
                self.assertIsNone(started["turn"]["send_operation_id"])
                with patch.object(LoopTurnRunner, "register_initial_watch",
                                  return_value="WATCH_RECEIPT_PENDING_OR_HELD"):
                    retry = (await server.call_tool("bct_loop_recipe", start)).structured_content
                self.assertEqual(retry["turn"]["watch_operation_id"],
                                 started["turn"]["watch_operation_id"])
                if project_guard:
                    lid = started["objective"]["loop_id"]
                    self.assertEqual(Path(started["objective"]["project_contract"]["candidate_root"]), repo)
                    fake = FakeRccOperations(store)
                    service = SendDelayedMessageService(store=store, operations=fake, browser_feature=SimpleNamespace())
                    fake.service = service
                    current = {**observed, "responseTurnCount":0, "generating":True,
                               "tabId":prepared["manager"]["tab_id"],"windowId":prepared["manager"]["window_id"]}
                    service.latest = lambda **_: current
                    fake.baselines[MANAGER] = current
                    service._activity_for = lambda _: {}
                    runner = LoopTurnRunner(service, LoopTurns(store), lambda: {"monitor":monitor})
                    self.assertEqual(runner.register_initial_watch(lid, prepared["manager"]), "WATCHING")
                    rejected = (await server.call_tool("bct_loop_recipe", {"action":"transition","loop_id":lid})).structured_content
                    self.assertEqual(rejected["reason"], "LOOP_USE_ARM_SAVE_PLAN_AND_DECIDE")
                    status = (await server.call_tool("bct_loop_recipe", {"action":"status","loop_id":lid})).structured_content
                    self.assertEqual(status["turn"]["state"], "WATCHING")
                    self.assertIsNone(status["objective"]["completion"])
                    topology.assert_awaited_once()
                    return
                if connector:
                    lid = started["objective"]["loop_id"]
                    for field in ("plan.stage_evidence", "arguments.kind", "arguments.cwd", "arguments.targets"):
                        self.assertIn(field, started["planning_guidance"])
                    turn_args = {"loop_id": lid, "turn": 1, "conversation_key": MANAGER}
                    for action, decision, field in (
                        ("decide", {"result": "read input"}, "turn_decision.route"),
                        ("decide", {"route": [], "result": "read input"}, "turn_decision.route"),
                        ("decide_continue", {"route": "complete"}, "turn_decision.route"),
                        ("decide_continue", {"result": "read input"}, "turn_decision.next_instruction"),
                        ("decide_complete", {"result": "verified"}, "turn_decision.condition_evidence"),
                        ("decide_complete", {"result": "verified", "condition_evidence": {"result": "report"},
                                             "operation_refs": "test-id"},
                         "turn_decision.operation_refs"),
                    ):
                        bad = (await server.call_tool("bct_loop_recipe", {
                            **turn_args, "action": action, "turn_decision": decision,
                        })).structured_content
                        self.assertEqual(bad["reason"], "LOOP_DECISION_INVALID")
                        self.assertEqual(bad["input_error"]["field"], field)
                        self.assertEqual(bad["effects"], "NONE")
                    review = [{"source": "BCT Control Start this task in LOOP.", "state": "verified",
                               "finding": "First plan saved", "requirements": ["result"]},
                              {"source": "Check the first Watch.", "state": "pending",
                               "finding": "Check Watch binding", "requirements": []}]
                    decision = {"result": "read input", "next_instruction": "write the report", "request_review": review}
                    pending = (await server.call_tool("bct_loop_recipe", {
                        **turn_args, "action": "decide_continue", "turn_decision": decision,
                    })).structured_content
                    self.assertEqual(pending["reason"], "LOOP_TURN_PREPARING")
                    fake = FakeRccOperations(store)
                    service = SendDelayedMessageService(store=store, operations=fake, browser_feature=SimpleNamespace())
                    fake.service = service
                    service._activity_for = lambda _: {}
                    current = {**(empty if retained else observed), "responseTurnCount": 0, "generating": True}
                    current.update(tabId=prepared["manager"]["tab_id"], windowId=prepared["manager"]["window_id"])
                    service.latest = lambda **_: current
                    fake.baselines[MANAGER] = current
                    runner = LoopTurnRunner(service, LoopTurns(store), lambda: {"monitor": monitor})
                    if retained:
                        binding = dict(task_id=started["turn"]["watch_id"], work_id=arguments["work_id"],
                            principal_id="bct-mcp-local", assignment_epoch=1, instance_id=prepared["manager"]["instance_id"],
                            conversation_key=MANAGER, manager_conversation_key=MANAGER,
                            manager_instance_id=prepared["manager"]["instance_id"], execution_path="LOOP",
                            watched_tab_id=current["tabId"], watched_window_id=current["windowId"],
                            watched_session_id=prepared["manager"]["session_id"],
                            registration_receipt=started["turn"]["watch_operation_id"])
                        for change in ({"latestUserTurnKey": "another-key"}, {"latestUserTextOccurrenceCount": 2}):
                            with self.assertRaisesRegex(ValueError, "LOOP_PREPARED_SOURCE_CHANGED"):
                                service.ledger.prearm_task(**binding, baseline={**current, **observed, **change})
                        with self.assertRaisesRegex(ValueError, "DELAYED_SOURCE_USER_PROOF_REQUIRED"):
                            service.ledger.prearm_task(**binding, baseline={**current, "tabId": current["tabId"] + 1})
                    self.assertEqual(runner.register_initial_watch(lid, prepared["manager"]), "WATCHING")
                    if file_kind:
                        from bct.features.tests import TestFeature
                        (repo / "summary.txt").write_bytes(output_bytes)
                        work = store.get_work(arguments["work_id"])
                        feature = TestFeature()
                        def file_trial(ref, source_pins):
                            req = feature.prepare(work=work, arguments={"cwd": str(repo), "kind": file_kind,
                                "targets": [condition["test_target"]], "source_files": source_pins})
                            store.begin_operation(operation_id=ref, work=work, principal_id=work.owner_principal_id,
                                request_digest=ref, capability="test", target=req.target, resources=(), policy_revision="test")
                            result = feature.execute(req)
                            self.assertEqual(result.evidence["status"], "PASS", result)
                            store.finish_operation(operation_id=ref, outcome=result.outcome, evidence=result.evidence,
                                error=None, release_claims=True)
                        file_trial("stale-file-test", pins)
                        (repo / "summary.txt").unlink()
                    def render_terminal(turn, user_key, instruction, body, *, turn_key=None, count=1):
                        sha = _rcc_submitted_text_sha256(instruction)
                        current.update(ok=True, conversationKey=MANAGER, latestUserTurnKey=user_key,
                            latestUserSha256=sha, latestUserTextOccurrenceCount=1,
                            responseSourceUserTurnKey=user_key, responseSourceUserSha256=sha,
                            responseSourceUserTextOccurrenceCount=1, responseTurnCount=count,
                            generating=False, terminal=True, inputReady=True, observationState="TERMINAL",
                            responseTurnKey=turn_key or f"assistant-{turn}", responseText=body,
                            responseSha256=hashlib.sha256(body.encode()).hexdigest())

                    def poll():
                        due = runner.turns.status(lid)["turn"]["due_at"]
                        with patch("bct.loop_turns.time.time", return_value=max(time.time(), due)):
                            row, = runner.turns.due()
                        return runner.run_turn(row)

                    # A tool approval can expose RCC's terminal and input-ready signals
                    # while the model's decision is still waiting to reach the server.
                    for body in ("Read the input", "Compared the report"):
                        render_terminal(1, observed["latestUserTurnKey"], source, body)
                        self.assertEqual(poll(), "WAITING_FOR_TURN_DECISION")
                    self.assertFalse(fake.sends)
                    self.assertEqual(runner.turns.status(lid)["turn"]["waiting_for"], "TURN_DECISION")
                    no_pass = (await server.call_tool("bct_loop_recipe", {
                        **turn_args, "action": "decide_complete",
                        "turn_decision": {"result": "claimed", "condition_evidence": {"result": "said so"},
                            "request_review": [{**entry, "state": "verified", "requirements": ["result"]} for entry in review]},
                    })).structured_content
                    self.assertEqual(no_pass["reason"], "LOOP_SOLO_FRESH_PASS_REQUIRED")
                    # This read starts before the authorized call commits and
                    # is delivered to the observer after the commit.
                    with store._readonly() as db:
                        sampled = dict(runner.turns._current(db, lid))
                    stored = (await server.call_tool("bct_loop_recipe", {
                        **turn_args, "action": "decide_continue", "turn_decision": decision,
                    })).structured_content
                    self.assertEqual(stored["turn"]["decision"]["route"], "continue")
                    self.assertEqual(stored["turn"]["decision"]["request_review"], review)
                    self.assertEqual(stored["turn"]["decision"]["plan"], {"plan_id": "report", "revision": 1})
                    self.assertIsNone(stored["turn"]["send_operation_id"])
                    self.assertEqual(stored["turn"]["waiting_for"], "FINAL_RESPONSE")
                    racing_digest = hashlib.sha256(b"RCC read in flight").hexdigest()
                    self.assertEqual(runner.turns.observe(sampled, turn_key="racing-unit", digest=racing_digest,
                                                        turn_count=1), "WAITING_FOR_FINAL_RESPONSE")
                    runner = LoopTurnRunner(service, LoopTurns(store), lambda: {"monitor": monitor})
                    for body in ("Compared the report", "Read the input"):
                        render_terminal(1, observed["latestUserTurnKey"], source, body)
                        self.assertEqual(poll(), "WAITING_FOR_FINAL_RESPONSE")
                    self.assertFalse(fake.sends)
                    render_terminal(1, observed["latestUserTurnKey"], source, "RCC read in flight", turn_key="rebuilt")
                    self.assertEqual(poll(), "WAITING_FOR_FINAL_RESPONSE")
                    render_terminal(1, observed["latestUserTurnKey"], source, "Edited pending unit")
                    self.assertEqual(poll(), "WAITING_FOR_FINAL_RESPONSE")
                    render_terminal(1, observed["latestUserTurnKey"], source, "reply 1", count=2)
                    self.assertEqual(poll(), "OBSERVED")
                    self.assertEqual(runner.run_once()[0]["state"], "WATCHING")
                    outgoing = fake.sends[MANAGER]
                    args2 = {**turn_args, "turn": 2}
                    roadmap = start["plan"]["initial_plan"]
                    revision = {**roadmap, "revision": {"observed": "current.txt was absent",
                        "next_action": "Use the confirmed alternate input", "response_turn_key": "assistant-1"}}
                    revised = (await server.call_tool("bct_loop_recipe", {
                        **args2, "action": "save_plan", "plan_id": "report",
                        "expected_revision": 1, "plan": revision,
                    })).structured_content
                    self.assertEqual(revised["plan"]["revision"], 2, revised)
                    self.assertEqual(revised["turn"]["conversation_key"], MANAGER)
                    from bct.features.tests import TestFeature
                    (repo / "summary.txt" if file_kind else Path(directory) / "summary.txt").write_bytes(b"Weekly totals\nTotal: 17")
                    work = store.get_work(arguments["work_id"])
                    feature = TestFeature()
                    test_args = {"cwd": str(repo), "kind": file_kind or "unittest",
                                 "targets": [condition["test_target"]]}
                    if file_kind:
                        test_args["source_files"] = condition["source_files"]
                    request = feature.prepare(work=work, arguments=test_args)
                    store.begin_operation(operation_id="test-result", work=work, principal_id=work.owner_principal_id,
                        request_digest="test-result", capability="test", target=request.target,
                        resources=(), policy_revision="test")
                    result = feature.execute(request)
                    self.assertEqual(result.evidence["status"], "PASS", result)
                    store.finish_operation(operation_id="test-result", outcome=result.outcome,
                        evidence=result.evidence, error=None, release_claims=True)
                    if file_kind:
                        # Different raw bytes can also pass an observation; that
                        # is not proof for the immutable original requirement.
                        modified = repo / condition["test_target"]
                        original = modified.read_bytes()
                        changed = original + b"\n"
                        modified.write_bytes(changed)
                        wrong_pins = {**pins, condition["test_target"]: hashlib.sha256(changed).hexdigest()}
                        file_trial("other-file-pin", wrong_pins)
                        modified.write_bytes(original)
                    verified = [{**entry, "state": "verified", "requirements": ["result"],
                                 "finding": "Watch bound, output passed the specified test"} for entry in review]
                    final = {"result": "Summary verified", "condition_evidence": {"result": "summary.txt"},
                             "operation_refs": ["test-result"]}
                    for extra, reason in [
                        ({}, "LOOP_ORIGINAL_REQUEST_REVIEW_REQUIRED"),
                        ({"request_review": verified[:1]}, "LOOP_ORIGINAL_REQUEST_COVERAGE_INCOMPLETE"),
                        ({"request_review": [{**verified[0], "source": source}]}, "LOOP_ORIGINAL_REQUEST_COVERAGE_INCOMPLETE"),
                        ({"request_review": review}, "LOOP_ORIGINAL_REQUEST_GAPS_REMAIN"),
                        ({"request_review": [verified[0], {**verified[1], "state": "unverified"}]},
                         "LOOP_ORIGINAL_REQUEST_GAPS_REMAIN"),
                        ({"request_review": [verified[0], {**verified[1], "procedure_refs": ["foreign-receipt"]}]},
                         "LOOP_ORIGINAL_REQUEST_REVIEW_REQUIRED"),
                    ]:
                        rejected = (await server.call_tool("bct_loop_recipe", {
                            **args2, "action": "decide_complete", "turn_decision": {**final, **extra},
                        })).structured_content
                        self.assertEqual(rejected["reason"], reason)
                        diagnostic = rejected["input_receipt"]
                        path = Path(store.path).parent / "solo-completion-review" / (diagnostic["receipt_id"] + ".json")
                        stored_diagnostic = json.loads(path.read_bytes())
                        self.assertEqual(stored_diagnostic["issues"], diagnostic["issues"])
                        self.assertNotIn(source, path.read_text(encoding="utf-8"))
                        self.assertNotIn("foreign-receipt", path.read_text(encoding="utf-8"))
                        if extra.get("request_review") == review:
                            self.assertEqual([(i["item_index"], i["field"]) for i in diagnostic["issues"]],
                                             [(2, "state"), (2, "requirements")])
                    wake_key = "789abcde-0123-4567-89ab-cdef01234567:0:user"
                    current.update(type="host:result", requestId="delayed-read-" + "a" * 24, observedAt=int(time.time()*1000))
                    render_terminal(2, wake_key, outgoing, "Checked the two receipts", turn_key="pending-check")
                    current["latestUserTextOccurrenceCount"] = 2
                    self.assertEqual(poll(), "WATCHING")
                    self.assertFalse(any(r["kind"] == "turn_wake" for r in runner.turns.status(lid)["procedure_receipts"].values()))
                    current["latestUserTextOccurrenceCount"] = 1
                    self.assertEqual(poll(), "WAITING_FOR_TURN_DECISION")
                    procedures = runner.turns.status(lid)["procedure_receipts"]
                    wake_ref, = [ref for ref, r in procedures.items() if r["kind"] == "turn_wake"]
                    self.assertEqual(procedures[wake_ref]["user_turn_key"], wake_key)
                    first_ref, = [ref for ref, r in procedures.items() if r["kind"] == "initial_response"]
                    verified[1] = {**verified[1], "requirements": [], "procedure_refs": [first_ref, wake_ref]}
                    if file_kind:
                        for ref, reason in (("stale-file-test", "LOOP_SOLO_FRESH_PASS_REQUIRED"),
                                            ("other-file-pin", "LOOP_SOLO_CONDITION_TEST_REQUIRED")):
                            rejected = (await server.call_tool("bct_loop_recipe", {
                                **args2, "action": "decide_complete", "turn_decision": {
                                    **final, "request_review": verified, "operation_refs": [ref]},
                            })).structured_content
                            self.assertEqual(rejected["reason"], reason, rejected)
                    accepted = (await server.call_tool("bct_loop_recipe", {
                        **args2, "action": "decide_complete", "turn_decision": {**final, "request_review": [
                            {"prior_index": i, **{k: v for k, v in item.items() if k != "source"}}
                            for i, item in enumerate(verified, 1)]},
                    })).structured_content
                    self.assertEqual(accepted["turn"]["decision"]["route"], "complete", accepted)
                    self.assertEqual(poll(), "WAITING_FOR_FINAL_RESPONSE")
                    render_terminal(2, wake_key, outgoing, "reply 2")
                    self.assertEqual(poll(), "OBSERVED")
                    done = (await server.call_tool("bct_loop_recipe", {"action": "status", "loop_id": lid})).structured_content
                    self.assertEqual(done["objective"]["run_state"], "COMPLETED", done)
                    self.assertEqual(done["objective"]["completion"]["verified_conditions"], {"result": "test-result"})
                    self.assertEqual(done["objective"]["completion"]["request_review"][1]["procedure_refs"], [first_ref, wake_ref])
                    self.assertEqual(done["turn"]["response_turn_key"], "assistant-2")
                topology.assert_awaited_once()

    async def test_public_entry_outlines_starts_and_reads_durable_context(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite")
            store.create_work(Work(
                "loop-public-work", "persistent loop", (),
                frozenset({"browser", "conversation_network_update"}), "bct-mcp-local",
            ))
            snapshot = {"monitor": {"current_nodes": {
                "observed_at": 1, "observation": {"state": "FRESH"},
                "items": [
                    {"conversation_uuid": MANAGER, "status": "CONFIRMED",
                     "generating": False, "tab_id": 1, "window_id": 1},
                    {"conversation_uuid": SUPERVISOR, "status": "CONFIRMED",
                     "generating": False, "tab_id": 2, "window_id": 1},
                ],
            }, "rcc": {"instances": []}}}
            server = build_mcp(SimpleNamespace(store=store, operations=NoEffects()),
                               status_provider=lambda: snapshot, compact_catalogue=True)
            tools = await server.list_tools()
            public = next(tool for tool in tools if tool.name == "bct_loop_recipe")
            self.assertNotIn("bct_persistent_loop_recipe", {tool.name for tool in tools})
            self.assertEqual(public.title, "LOOP")
            self.assertIn("supervisor_create_operation_id",
                          public.input_schema["properties"])
            self.assertIn("prepare_supervisor", public.description)
            self.assertIn("official BCT single persistent Loop Recipe", public.description)
            outline = (await server.call_tool("bct_loop_recipe", {"action": "outline"})).structured_content
            self.assertEqual(outline["status"], "OK")
            started = (await server.call_tool("bct_loop_recipe", {
                "action": "start", "work_id": "loop-public-work", "loop_id": "loop-public-1",
                "instruction_text": "Finish this goal.",
                "direction_text": "Continue until completion evidence is verified.",
                "manager_conversation_key": MANAGER,
                "supervisor_conversation_key": SUPERVISOR,
                "network_project_id": "loop-public-network-1",
                "task_id": "loop-public-task",
                "overall_plan": "Execute and verify.",
                "completion_conditions": {"result": "Result independently verified."},
            })).structured_content
            self.assertEqual(started["status"], "OK")
            self.assertEqual(started["objective"]["supervisor_conversation_key"], SUPERVISOR)
            status = (await server.call_tool("bct_loop_recipe", {
                "action": "status", "loop_id": "loop-public-1",
            })).structured_content
            self.assertEqual(status["run"]["current_block_id"], "topology")
            self.assertEqual(status["context"]["network_project_id"], "loop-public-network-1")
            self.assertEqual(status["objective"]["overall_plan"], "Execute and verify.")
            rejected = (await server.call_tool("bct_loop_recipe", {
                "action": "transition", "loop_id": "loop-public-1",
                "block_id": "assess", "link": "complete",
            })).structured_content
            self.assertEqual(rejected["reason"], "LOOP_USE_ARM_SAVE_PLAN_AND_DECIDE")

    def test_mcp_entry_is_only_a_forwarder(self):
        tree = ast.parse((ROOT / "src/bct/mcp_server.py").read_text(encoding="utf-8"))
        entry = next(node for node in ast.walk(tree)
                     if isinstance(node, ast.AsyncFunctionDef)
                     and node.name == "bct_loop_recipe")
        self.assertEqual(len(entry.body), 1)
        call = entry.body[0].value.value
        self.assertEqual(ast.unparse(call.func), "persistent_loop_command")
        self.assertEqual(ast.unparse(call.args[0]), "loop_recipe_runtime")
        self.assertEqual(ast.unparse(call.keywords[0].value), "locals()")
