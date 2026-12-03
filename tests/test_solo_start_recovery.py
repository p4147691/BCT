"""The bootstrap may deliver once. Planning remains with the ordinary chat."""
import asyncio
import concurrent.futures
from types import SimpleNamespace
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

from bct.core.models import Work
from bct.core.operations import OperationCoordinator
from bct.core.policy import Policy
from bct.core.store import Store
from bct.features.rcc import BrowserFeature
from bct.loop_turns import LoopTurns
from bct.send_delayed_message import DurableWatchLedger
from bct.solo_start_recovery import SoloStartRecovery, digest, recovery_message
from bct.solo_start_intake import SoloStartIntake
from bct.send_delayed_message import SendDelayedMessageService
from bct.mcp_server import build_mcp
from test_loop_self_dispatch import snapshot


class NativeBoundary:
    def __init__(self, target):
        self.target = target
        self.wakes = []
        self.confirm = True
        self.current_read = None

    def request(self, **request):
        t = self.target
        if request["command"] == "rcc_get_extension_state":
            return {"ok": True, "state": {"instanceId": t["instance_id"], "sessionId": t["session_id"],
                 "tabs": [{"tabId": t["tab_id"], "windowId": t["window_id"], "conversationKey": t["conversation_key"]}]}}
        if request["command"] == "read-latest-assistant" and self.current_read:
            return {**self.current_read, "requestId": request["request_id"]}
        if request["command"] != "rcc_send_solo_app_wake":
            raise AssertionError(request["command"])
        self.wakes.append(request)
        return dict(ok=self.confirm, operationId=request["request_id"], instanceId=t["instance_id"],
                    conversationKey=t["conversation_key"], sessionId=t["session_id"], tabId=t["tab_id"],
                    windowId=t["window_id"], state="SUBMITTED" if self.confirm else "UNKNOWN",
                    submitted=self.confirm)


class SoloStartRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "state.sqlite")
        self.target = dict(instance_id="a"*32, session_id="b"*32, tab_id=2, window_id=3,
                           conversation_key=str(uuid.uuid4()))
        self.work = Work("weekly-report", "title and total", (tmp.name,), frozenset({"browser"}), "bct-mcp-local")
        self.store.create_work(self.work)
        LoopTurns(self.store, initialize=True)
        DurableWatchLedger(self.store)
        self.flow = SoloStartRecovery(self.store)
        self.native = NativeBoundary(self.target)
        self.operations = OperationCoordinator(store=self.store, policy=Policy(Path(__file__).resolve().parents[1] / "bct.toml"))
        browser = BrowserFeature(self.native, store=self.store)
        browser.solo_start_recovery = self.flow
        self.operations.register(browser)
        self.original = "Check the weekly report"
        self.sha = digest(self.original)
        self.now = int(time.time()*1000)
        self.key = str(uuid.uuid4())
        self.first, self.second = self.sample(), self.sample()

    def sample(self):
        return dict(type="host:result", ok=True, requestId="delayed-read-"+uuid.uuid4().hex[:24],
                    tabId=2, windowId=3, conversationKey=self.target["conversation_key"], observedAt=self.now,
                    inputReady=True, observationState="TERMINAL", terminal=True, generating=False,
                    latestUserTurnKey=self.key+":0:user", latestUserSha256=self.sha, latestUserTextOccurrenceCount=1,
                    responseSourceUserTurnKey=self.key+":0:user", responseSourceUserSha256=self.sha,
                    responseSourceUserTextOccurrenceCount=1, completedLatestUserTurnKey=self.key,
                    responseTurnKey=self.key, responseSha256="d"*64, responseLength=5)

    def accepted(self):
        intake = SoloStartIntake(self.store, "asdk_app_" + "2"*32, "BCT Test")
        self.operations._features["browser"].solo_start_recovery = intake.recovery
        ack = intake.accept(self.work, self.original)
        origin = dict(schema=1, status="BOUND", captureId="3"*32, appId=intake.app_id, sha256=self.sha,
                      submittedAt=self.now, tabId=2, windowId=3, conversationKey=self.target["conversation_key"],
                      turnKey=self.key+":0:user")
        decorated = digest("BCT Test " + self.original)
        self.native.current_read = dict(self.first, soloSubmission=origin, responseSha256=digest(ack["display_line"]),
                                        latestUserSha256=decorated, responseSourceUserSha256=decorated)
        service = SendDelayedMessageService(store=self.store, operations=self.operations,
                                            browser_feature=self.operations._features["browser"])
        return intake, service

    def test_packaged_observer_resumes_once_after_restart_and_binds_rendered_watch(self):
        intake, service = self.accepted()
        snapshot_now = lambda: {"monitor": snapshot(owner=self.target["conversation_key"])}
        reopened = SoloStartIntake(self.store, intake.app_id, intake.app_name)
        self.assertNotIn("display_line", reopened.accept(self.work, self.original))
        reopened.poll(snapshot_now, service, self.operations)
        reopened.poll(snapshot_now, service, self.operations)
        self.assertEqual(len(self.native.wakes), 1)
        row = reopened.recovery.applied(self.work)
        ticket = row["ticket"]
        self.assertNotEqual(row["terminal_read"], row["confirmed_read"])
        turn = str(uuid.uuid4())+":0:user"
        rendered = digest("BCT Test " + recovery_message(ticket, 2))
        self.native.current_read.update(latestUserTurnKey=turn, latestUserSha256=rendered, generating=True,
                                        terminal=False, completedLatestUserTurnKey="")
        self.assertEqual(reopened.wake_turn(row, snapshot_now, service)[2], turn)
        saved = reopened.recovery.record(self.work)
        self.assertEqual((saved["trigger_key"], saved["trigger_rendered_sha"]), (turn, rendered))

    def test_packaged_observer_refuses_duplicate_other_tab_app_and_other_finished_response(self):
        intake, service = self.accepted()
        raw = self.native.current_read
        snapshot_now = lambda: {"monitor": snapshot(owner=self.target["conversation_key"])}
        for changes in ({"latestUserTextOccurrenceCount":2}, {"responseSha256":"0"*64},
                        {"soloSubmission":{**raw["soloSubmission"],"tabId":99}},
                        {"soloSubmission":{**raw["soloSubmission"],"appId":"asdk_app_"+"4"*32}}):
            with self.subTest(fields=list(changes)):
                self.native.current_read = {**raw, **changes}
                with self.store.transaction() as db:
                    db.execute("UPDATE solo_start_intakes SET next_read=0")
                intake.poll(snapshot_now, service, self.operations)
                self.assertEqual(self.native.wakes, [])

    def test_rehearsal_cannot_override_packaged_runtime_and_only_discovers_its_pipe(self):
        from bct.integrations import rcc
        from bct.features.deploy import DeploymentProfiles
        from bct.runtime_server import validate_boot_profile

        policy = Path(__file__).resolve().parents[1] / "bct.toml"
        live = DeploymentProfiles(policy).get("bct_runtime_v1")
        with patch.dict("os.environ", {"BCT_PACKAGE_REHEARSAL":"1", "BCT_RCC_ONLY_INSTANCE":"a"*32}):
            with self.assertRaisesRegex(RuntimeError, "PRODUCTION_PROFILE_CONFLICT"):
                validate_boot_profile(policy, live.runtime_root, "rehearsal", 35000)
            with patch.object(rcc.os, "listdir", return_value=[rcc.PIPE_PREFIX + char*32 for char in "ab"]):
                self.assertEqual(rcc.discover_instance_ids(), ["a"*32])
                with self.assertRaises(rcc.RelayUnavailable):
                    rcc.resolve_instance_id("b"*32)

    def dispatch(self, flow=None):
        return (flow or self.flow).dispatch(self.work, self.target, self.sha, self.now-240000,
                                            self.first, self.second, self.operations)

    def test_one_reservation_across_independent_observers_and_restart(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.dispatch, (self.flow, SoloStartRecovery(self.store))))
        self.assertEqual(sorted(x["status"] for x in results), ["ALREADY_RESERVED", "APPLIED"])
        self.assertEqual(self.dispatch(SoloStartRecovery(self.store))["status"], "ALREADY_RESERVED")
        self.assertEqual(len(self.native.wakes), 1)
        self.assertEqual(self.native.wakes[0]["extra"]["soloWakeOrigin"], {"turnKey": self.key+":0:user", "sha256": self.sha})
        row = self.flow.for_instruction(self.work, self.original)
        wake_key = str(uuid.uuid4()) + ":0:user"
        self.flow.remember_trigger(row, self.target, wake_key)
        with self.assertRaisesRegex(ValueError, "WAKE_TURN_CHANGED"):
            self.flow.remember_trigger(row, self.target, str(uuid.uuid4())+":0:user")
        with self.assertRaisesRegex(ValueError, "ORIGINAL_INSTRUCTION_REQUIRED"):
            self.flow.for_instruction(self.work, "another instruction")
        with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED"):
            self.flow.check_ticket(row, "")
        with self.store._readonly() as db:
            for table in ("loop_recipe_v2_runs", "loop_recipe_detail_plans", "delayed_send_watches"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0], 0)

    def test_private_receipt_must_match_both_reads_before_any_send(self):
        app = "asdk_app_" + "2" * 32
        self.flow.expected_app_id = app
        capture = {"schema":1, "status":"BOUND", "captureId":"3"*32, "appId":app, "sha256":self.sha,
                   "submittedAt":self.now, "tabId":2, "windowId":3, "conversationKey":self.target["conversation_key"],
                   "turnKey":self.key+":0:user"}
        self.first["soloSubmission"] = capture
        for change, code in (({"status":"RECEIPT_MISSING"}, "RECEIPT_MISSING"), ({"appId":"different"}, "APP_CHANGED"),
                             ({"tabId":9}, "TAB_CHANGED"), ({"sha256":"0"*64}, "ORIGINAL_HASH_MISMATCH"),
                             ({"captureId":"4"*32}, "RECEIPT_CHANGED")):
            with self.subTest(code=code):
                self.second["soloSubmission"] = {**capture, **change}
                with self.assertRaisesRegex(ValueError, code):
                    self.dispatch()
        self.assertFalse(self.native.wakes)
        self.second["soloSubmission"] = capture
        self.assertEqual(self.dispatch()["status"], "APPLIED")
        self.assertEqual(self.native.wakes[0]["extra"]["soloWakeOrigin"],
                         dict(turnKey=capture["turnKey"],sha256=self.sha,captureId=capture["captureId"],appId=app))

    def test_missing_duplicate_different_room_or_unlinked_terminal_cannot_reserve(self):
        for field, value in (("conversationKey", str(uuid.uuid4())), ("tabId", 8), ("windowId", 9),
                             ("latestUserTextOccurrenceCount", 0), ("latestUserTextOccurrenceCount", 2),
                             ("latestUserTurnKey", ""), ("latestUserSha256", "e"*64),
                             ("responseSourceUserTextOccurrenceCount", 2), ("responseTurnKey", str(uuid.uuid4())),
                             ("inputReady", False), ("observedAt", self.now-30000), ("requestId", self.first["requestId"])):
            with self.subTest(field=field, value=value):
                self.second = {**self.sample(), field: value}
                with self.assertRaisesRegex(ValueError, "TERMINAL_"):
                    self.dispatch()
        self.assertIsNone(self.flow.record(self.work))
        self.assertFalse(self.native.wakes)

    def test_late_terminal_drives_one_wake_then_core_prepares_original_on_new_active_turn(self):
        def roster():
            return {"monitor": snapshot(owner=self.target["conversation_key"])}
        def tick(read):
            return self.flow.observe_before_first_watch(self.work, self.target, self.sha, self.now-244345,
                                                       roster, read, self.operations)
        for _ in range(13):
            self.assertIsNone(tick(lambda target: dict(self.sample(), terminal=False, latestUserTextOccurrenceCount=0)))
        self.assertFalse(self.native.wakes)
        delivered = tick(lambda target: self.sample())
        self.assertEqual(delivered["status"], "APPLIED")
        self.assertIsNone(tick(lambda target: self.fail("already reserved")))
        row = self.flow.applied(self.work)
        wake_key = str(uuid.uuid4())+":0:user"
        self.native.current_read = dict(self.sample(), terminal=False, generating=True, observationState="IN_PROGRESS",
                                        latestUserTurnKey=wake_key, latestUserSha256=digest(recovery_message(row["ticket"])),
                                        completedLatestUserTurnKey="")
        async def prepare():
            api = build_mcp(SimpleNamespace(store=self.store, operations=self.operations, solo_start_recovery=self.flow),
                            status_provider=roster, compact_catalogue=True)
            result = await api.call_tool("bct_loop_recipe", dict(work_id=self.work.work_id, action="prepare_solo",
                                                                 instruction_text=self.original))
            return result.structured_content
        result = asyncio.run(prepare())
        self.assertEqual(result.get("status"), "PREPARED", result)
        self.assertEqual(result["source_user_turn_key"], self.key+":0:user")
        self.assertEqual(result["source_user_sha256"], self.sha)
        self.assertEqual(result["instruction_text"], self.original)
        self.assertEqual(result["startup_wake"]["turn_key"], wake_key)
        self.assertEqual(result["startup_wake"]["operation_id"], delivered["operation_id"])

    def test_existing_watch_blocks_start_wake(self):
        import json
        with self.store.transaction() as db:
            db.execute("INSERT INTO delayed_send_watches VALUES (?,?,?,?,?,?,?)", (
                "existing", 1, self.target["conversation_key"], "", "", "WATCHING",
                json.dumps({"work_id": self.work.work_id})))
        with self.assertRaisesRegex(ValueError, "ALREADY_OWNED"):
            self.dispatch()
        self.assertFalse(self.native.wakes)

    def test_uncertain_delivery_is_never_replayed_or_used_as_receipt(self):
        self.native.confirm = False
        self.assertEqual(self.dispatch()["status"], "UNKNOWN")
        self.assertEqual(self.dispatch()["status"], "ALREADY_RESERVED")
        with self.assertRaisesRegex(ValueError, "DISPATCH_UNCONFIRMED"):
            self.flow.applied(self.work)
        self.assertEqual(len(self.native.wakes), 1)
