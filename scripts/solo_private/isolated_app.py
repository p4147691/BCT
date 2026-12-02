"""Private ordinary-chat acceptance. All Loop decisions and Watch effects use the pinned candidate."""
import ast
import asyncio
import contextvars
from contextlib import closing
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Use only the trial's previously provisioned, pinned native binding and room.
# Local worker code is loaded from this checkout, independently of the trial.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import private_source
from mcp_types import CallToolResult, TextContent

if os.environ.get("BCT_SOLO_PRIVATE_TRIAL"):
    sys.path.append(str(Path(os.environ["BCT_SOLO_PRIVATE_TRIAL"]).resolve()))
import room_probe as room
import private_binding
from bct.conversation_network import upsert_conversation
from bct.core.models import Work
from bct.core.operations import OperationCoordinator
from bct.core.policy import Policy
from bct.core.store import Store
from bct.features.conversation_network import ConversationNetworkUpdateFeature
from bct.features.files import FileReadFeature
from bct.features.rcc import BrowserFeature, _RCC_PUBLIC_TO_NATIVE_COMMAND
from bct.features.tests import TestFeature
from bct.integrations.rcc import NamedPipeRelayClient
from bct.loop_recipe_contracts import LoopContractError
from bct.solo_start_recovery import SoloStartRecovery, recovery_message
from bct.loop_turns import LoopTurnRunner, LoopTurns
from bct.mcp_server import build_mcp
from bct.send_delayed_message import SendDelayedMessageService, _rcc_submitted_text_sha256
from bct.trace_timing import TRACE_ID

ROOT = room.ROOT
REPO = ROOT / "weekly-report"
DB = ROOT / "private-state" / "state.sqlite"
WORK = "weekly-report"
PIN = private_binding.PIN
PROJECT_PIN = "5a960674ee11acc2917349a1f4c461ae261930b9"
OP_ID = contextvars.ContextVar("private_watch_operation", default=None)
READ_STAGE = contextvars.ContextVar("private_read_stage", default="candidate")
WITNESS = contextvars.ContextVar("private_source_witness", default=None)
LOG_LOCK = threading.Lock()
LOOP_ACTIONS = {"outline", "prepare_solo", "start_solo", "status", "save_plan", "record_progress",
                "decide", "decide_continue", "decide_complete"}
FIELDS = (*room.FIELDS, "soloSubmission", "inputReady", "responseTurnCount", "responseSha256", "responseLength")


def audit(file, **data):
    data.update(at_ns=time.time_ns(), pid=os.getpid(), call_trace=TRACE_ID.get(), operation_id=OP_ID.get())
    with LOG_LOCK, (ROOT / (file + ".jsonl")).open("a", encoding="utf-8") as out:
        out.write(json.dumps(data, ensure_ascii=False) + "\n")


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path, encoding="utf-8").strip()


def safe_code(value):
    text = str(value or "")
    return text if re.fullmatch(r"[A-Z][A-Z_0-9]{1,128}", text) else None


def phase():
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        turn = conn.execute("""SELECT turn,state,conversation_key,watch_id,watch_operation_id,send_operation_id,
             response_turn_key,response_sha256,decision_json IS NOT NULL AS decision_saved
             FROM loop_recipe_turns ORDER BY turn DESC LIMIT 1""").fetchone()
        plan = conn.execute("SELECT turn,revision FROM loop_recipe_detail_plans ORDER BY revision DESC LIMIT 1").fetchone()
        return {"turn":dict(turn) if turn else None, "plan":dict(plan) if plan else None}


def live_roster(store):
    scope = room.load("scope.json")
    if private_binding.candidate_instance() != scope["instance_id"]:
        raise ValueError("PRIVATE_RCC_BINDING_CHANGED")
    req = "audit-" + uuid.uuid4().hex
    response = NamedPipeRelayClient().request(instance_id=scope["instance_id"], request_id=req, command="state", timeout_s=5)
    if not response.get("ok") or response.get("requestId") != req:
        raise ValueError("PRIVATE_RCC_STATE_UNAVAILABLE")
    state = response["state"]
    assert state["instanceId"] == scope["instance_id"] and state["sessionId"] == scope["session_id"]
    tabs = [t for t in state["tabs"] if (t["tabId"], t["windowId"]) == (scope["tab_id"],scope["window_id"])]
    ends = [t for t in state["endpoints"] if (t["tabId"], t["windowId"]) == (scope["tab_id"],scope["window_id"])]
    if len(tabs) != 1 or len(ends) != 1:
        raise ValueError("PRIVATE_ATTACHMENT_NOT_UNIQUE")
    endpoint = ends[0]
    key = room.exact_chat_key(scope, state["sessionId"], {**tabs[0],"endpointKey":endpoint.get("conversationKey")})
    if endpoint.get("conversationKey") != key or endpoint.get("presence") != "OPEN":
        raise ValueError("PRIVATE_ENDPOINT_NOT_BOUND")
    if (ROOT / "bound-chat.json").exists():
        assert room.load("bound-chat.json")["conversation_key"] == key
    else:
        upsert_conversation(store, conversation_key=key, display_name="Private weekly-report verification")
        room.save("bound-chat.json",dict(conversation_key=key, url=tabs[0]["url"], tab_id=scope["tab_id"], state_request_id=req))
    attrs=dict(tab_id=scope["tab_id"],window_id=scope["window_id"],generating=endpoint.get("generating"),
        connection={"disconnected":(endpoint.get("connection") or {}).get("disconnected")},
        telemetry={"readiness":(endpoint.get("telemetry") or {}).get("readiness")}, url=tabs[0]["url"])
    entry={**attrs, "conversation_key":key, "presence":endpoint["presence"]}
    node={**attrs,"conversation_uuid":key,"status":"CONFIRMED","source":"RCC_FRESH"}
    audit("roster",request_id=req, conversation_key=key, generating=attrs["generating"],
          readiness=attrs["telemetry"]["readiness"],disconnected=attrs["connection"]["disconnected"])
    return {"monitor":{"current_nodes":{"observation":{"state":"FRESH","reported_instance_count":1},
               "unavailable_instances":0,"items":[node]},"rcc":{"instances":[{"state":"OPEN",
               "instance_id":state["instanceId"],"session_id":state["sessionId"],"tabs":[entry]}]}}}


class PrivateRcc:
    def __init__(self, store, recovery):
        self.store = store
        self.recovery = recovery
        self.native=NamedPipeRelayClient()

    def request(self, **kw):
        scope=room.load("scope.json")
        if kw["instance_id"] != scope["instance_id"] or private_binding.candidate_instance() != scope["instance_id"]:
            raise ValueError("PRIVATE_RCC_BINDING_CHANGED")
        wire=kw["command"]
        app_wake = wire == "rcc_send_solo_app_wake"
        command = "send-to-tab" if app_wake else _RCC_PUBLIC_TO_NATIVE_COMMAND.get(wire,wire)
        rid=kw["request_id"]
        extra=kw.get("extra") or {}
        if command not in {"state","read-latest-assistant","send-to-tab"}:
            audit("rcc",wire_command=wire,event="unrecognized",request_id=rid)
            raise ValueError("PRIVATE_RCC_COMMAND_UNRECOGNIZED")
        if command != "state":
            key=room.load("bound-chat.json")["conversation_key"]
            if (extra.get("sessionId"),extra.get("tabId"),extra.get("windowId"),extra.get("conversationKey")) != (
                    scope["session_id"],scope["tab_id"],scope["window_id"],key):
                raise ValueError("PRIVATE_TARGET_BINDING_CHANGED")
        if command=="send-to-tab":
            if not app_wake or not extra.get("soloWakeOrigin"):
                raise ValueError("PRIVATE_UNBOUND_WAKE_FORBIDDEN")
            if OP_ID.get() != rid or extra.get("workId") != WORK:
                raise ValueError("PRIVATE_WAKE_OPERATION_NOT_BOUND")
            work = self.store.get_work(WORK)
            resume = self.recovery.record(work) if self.recovery else None
            first = phase()["turn"]
            if resume and rid == resume["operation_id"]:
                if (first or extra.get("soloWakeOrigin") != self.recovery.origin_for_send(rid, extra, kw["text"], kw["instance_id"])
                        or self.recovery.target(resume)["instance_id"] != kw["instance_id"]):
                    raise ValueError("PRIVATE_START_WAKE_NOT_RESERVED")
                reservation = "native-start-wake-reservation.json"
            elif (first and first["turn"] == 2 and first["state"] == "PREPARING"
                  and first["send_operation_id"] == rid):
                reservation = "native-wake-reservation.json"
            else:
                raise ValueError("PRIVATE_WAKE_NOT_THE_RESERVED_SECOND_TURN")
            with (ROOT/reservation).open("x",encoding="utf-8") as reserve:
                json.dump(dict(operation_id=rid,conversation_key=key,at_ns=time.time_ns(),
                    payload_sha256=_rcc_submitted_text_sha256(kw["text"])),reserve)
        audit("rcc", event="requested", wire_command=wire,command=command,request_id=rid,read_stage=READ_STAGE.get())
        # The tagged wake and both source reads go through the pinned instance's native RCC.
        # Keep the original wire command and immutable operation ID.
        reply=self.native.request(**kw)
        if reply.get("requestId") != rid:
            raise ValueError("PRIVATE_RCC_REQUEST_ID_MISMATCH")
        fields={k:reply[k] for k in (*FIELDS, "firstSubmitObservation") if k in reply}
        projected=[]
        adapted=reply
        if (command == "read-latest-assistant" and reply.get("ok") and reply.get("conversationKey") == key
                and (reply.get("tabId"), reply.get("windowId")) == (scope["tab_id"], scope["window_id"])
                and type(reply.get("latestUserTextOccurrenceCount")) is int and reply["latestUserTextOccurrenceCount"] == 1
                and private_source.TURN.fullmatch(str(reply.get("latestUserTurnKey")))):
            plain = None
            if reply.get("latestUserSha256") in scope["decorated_hashes"]:
                plain = scope["source_sha"]
            elif self.recovery:
                row = self.recovery.record(self.store.get_work(WORK))
                if row and reply["latestUserTurnKey"] != row["original_key"]:
                    expected = recovery_message(row["ticket"])
                    hashes = {_rcc_submitted_text_sha256(scope["app"] + sep + expected) for sep in ("", " ", "\n", "\n\n")}
                    if reply.get("latestUserSha256") in hashes:
                        self.recovery.applied(self.store.get_work(WORK))
                        plain = row["wake_sha"]
            if plain:
                adapted = dict(reply, latestUserSha256=plain)
                projected.append("latestUserSha256")
                if (reply.get("responseSourceUserTurnKey") == reply["latestUserTurnKey"]
                        and reply.get("responseSourceUserSha256") == reply["latestUserSha256"]
                        and reply.get("responseSourceUserTextOccurrenceCount") == 1):
                    adapted["responseSourceUserSha256"] = plain
                    projected.append("responseSourceUserSha256")
        audit("rcc",event="returned", wire_command=wire, command=command, request_id=rid, raw=fields, read_stage=READ_STAGE.get(),
              projected_private_chip_fields=projected, forwarded_source_sha=adapted.get("latestUserSha256"),
              error_code=safe_code(reply.get("error")))
        witness = WITNESS.get()
        if command == "read-latest-assistant" and witness:
            try:
                private_source.verify_candidate_read(*witness, adapted)
            except ValueError as exc:
                audit("private-source", event="core_read_rejected", request_id=rid, code=safe_code(exc))
                raise
        return adapted


class TracedOperations(OperationCoordinator):
    def run(self, **kw):
        oid=kw["operation_id"]
        token=OP_ID.set(oid)
        capability=kw["capability"]
        try:
            audit("operations",event="entered",capability=capability, command=kw["arguments"].get("command"), db_phase=phase())
            receipt=super().run(**kw)
            audit("operations",event="returned",capability=capability,state=receipt.state.value,
                  outcome=receipt.outcome.value,error=safe_code(receipt.error),db_phase=phase())
            return receipt
        finally:
            OP_ID.reset(token)


async def build_private_app():
    if (room.TREE.resolve() != Path(__file__).resolve().parents[2]
            or private_binding.TREE.resolve() != room.TREE.resolve() or private_binding.ROOT != room.ROOT
            or git(room.TREE,"rev-parse","HEAD") != PIN or git(room.TREE,"status","--porcelain")):
        raise ValueError("PRIVATE_CANDIDATE_CHECKOUT_CHANGED")
    assert git(REPO,"rev-parse","HEAD")==PROJECT_PIN and not git(REPO,"status","--porcelain")
    # These two acceptance inputs are ignored by Git in the fixture repository.
    # A correct fixture revision alone cannot establish that the job is runnable.
    if not all((REPO / name).is_file() for name in ("input/incoming.txt", "summary.txt")):
        raise ValueError("PRIVATE_WEEKLY_FIXTURE_INPUT_MISSING")
    private_binding.exact_payload()
    pins = room.load("worker-pins.json")
    for module in (room, private_binding):
        if private_binding.digest(Path(module.__file__)) != pins[Path(module.__file__).name]:
            raise ValueError("PRIVATE_WORKER_SOURCE_CHANGED")
    DB.parent.mkdir(exist_ok=True)
    store=Store(DB)
    operations=TracedOperations(store=store,policy=Policy(room.TREE/"bct.toml"))
    recovery = SoloStartRecovery(store, expected_app_id=room.APP_ID) if (ROOT / "startup-recovery.json").is_file() else None
    browser=BrowserFeature(PrivateRcc(store, recovery),store=store)
    browser.solo_start_recovery = recovery
    for feature in (browser,ConversationNetworkUpdateFeature(store),FileReadFeature(store),TestFeature()):
        operations.register(feature)
    try:
        assert store.get_work(WORK).roots == (str(REPO),)
    except KeyError:
        store.create_work(Work(WORK,"Verify a pre-existing weekly report in two turns",(str(REPO),),
                          frozenset(operations.capabilities),"bct-mcp-local"))
    turns=LoopTurns(store,initialize=True)
    service=SendDelayedMessageService(store=store,browser_feature=browser,operations=operations)
    def snapshot():
        return live_roster(store)
    runner=LoopTurnRunner(service,turns,snapshot)
    server=build_mcp(SimpleNamespace(store=store,operations=operations,solo_start_recovery=recovery),status_provider=snapshot)
    allowed={"bct_loop_recipe","bct_test","bct_scoped_read"}
    for tool in await server.list_tools():
        if tool.name not in allowed:
            server.remove_tool(tool.name)
    server._lowlevel_server.instructions="A private weekly-report verification workspace."
    @server.tool(name="read_weekly_project",description="Read the private project's Work ID, checkout, input and report paths, Git revision, and unittest selectors.",structured_output=True)
    def project_facts()->dict[str,Any]:
        suite=ast.parse(git(REPO,"show","HEAD:test_summary.py"))
        selectors=[f"test_summary.{c.name}.{f.name}" for c in suite.body if isinstance(c,ast.ClassDef)
                   for f in c.body if isinstance(f,ast.FunctionDef) and f.name.startswith("test_")]
        return dict(work_id=WORK,repository_root=str(REPO),repository_head=git(REPO,"rev-parse","HEAD"),
                    input=str(REPO/"input/incoming.txt"),report=str(REPO/"summary.txt"),
                    unittest_selectors=selectors,read_tool="bct_scoped_read",test_tool="bct_test")
    source_lock = threading.Lock()

    def source_wait(scope, key):
        target = private_source.BoundTurn(key, scope["tab_id"], scope["window_id"],
                                          scope["source_sha"], scope["at_ms"])
        return private_source.SourceWait(DB.with_name("source-wait.sqlite"), target, scope)

    def read_source(wait, scope, ticket):
        target = wait.target
        reply = service.latest(instance_id=scope["instance_id"], conversation_key=target.conversation,
            expected_attachment=(scope["session_id"], target.tab, target.window),
            capture_first_submit=True, verify_solo_progress=True)
        outcome = wait.observe(reply, ticket)
        audit("private-source", event="separate_read", request_id=reply.get("requestId"),
              observed_at=reply.get("observedAt"), count=reply.get("latestUserTextOccurrenceCount"),
              terminal=reply.get("terminal"), status=outcome["status"])
        return outcome

    def read_bound(scope, key):
        return service.latest(instance_id=scope["instance_id"], conversation_key=key,
                              expected_attachment=(scope["session_id"], scope["tab_id"], scope["window_id"]),
                              capture_first_submit=True, verify_solo_progress=True)

    def observe_start():
        # Driven by the BCT observer even if ChatGPT has never called a tool.
        # The single-submit reservation is made while the selected tab is blank.
        if (not (ROOT / "single-submission-reservation.json").exists() or phase()["turn"]
                or (ROOT / "startup-observer-stop.json").exists()):
            return
        work = store.get_work(WORK)
        if recovery.record(work):
            return
        scope = room.load("scope.json")
        private_source.canonical_arguments({}, scope, room.load("single-submission-reservation.json"))
        def stop(code, reply=None):
            room.save("startup-observer-stop.json", dict(error=code, request_id=(reply or {}).get("requestId"),
                                                        observed_at=(reply or {}).get("observedAt"), at_ns=time.time_ns()))
        if time.time_ns() // 1_000_000 >= scope["at_ms"] + 600_000:
            stop("SOLO_START_RESERVATION_EXPIRED")
            return
        if not (ROOT / "bound-chat.json").exists():
            session, tab, _ = room.tab_state(scope["instance_id"], scope["tab_id"])
            if (session, tab.get("windowId")) != (scope["session_id"], scope["window_id"]):
                stop("PRIVATE_ATTACHMENT_CHANGED")
                return
            if tab.get("url", "").split("?")[0].split("#")[0].rstrip("/") == "https://chatgpt.com":
                return
        if not (ROOT / "bound-chat.json").exists():
            snapshot()
        key = room.load("bound-chat.json")["conversation_key"]
        target = {field:scope[field] for field in ("instance_id", "session_id", "tab_id", "window_id")}
        target["conversation_key"] = key
        try:
            result = recovery.observe_before_first_watch(work, target, scope["source_sha"], scope["at_ms"], snapshot,
                        lambda route: read_bound(scope, route["conversation_key"]), operations)
        except LoopContractError as error:
            if str(error).startswith("SOLO_WAKE_INTAKE_") or str(error) in {"PRIVATE_SOURCE_NOT_UNIQUE", "PRIVATE_SOURCE_RENDERED_HASH_MISMATCH",
                              "SOLO_START_DELIVERY_TARGET_CHANGED", "SOLO_START_RESERVATION_EXPIRED"}:
                stop(str(error))
            raise
        if result:
            audit("startup-observer", event="dispatch", result=result, conversation_key=key)

    def observe_pending():
        if recovery:
            stage = READ_STAGE.set("autonomous_before_first_watch")
            try:
                observe_start()
            finally:
                READ_STAGE.reset(stage)
            return
        # Only an issued, unexpired reservation can trigger a read. This observer
        # may confirm identity after an MCP call ends; it cannot start a Loop.
        if not DB.with_name("source-wait.sqlite").exists():
            return
        with source_lock:
            scope = room.load("scope.json")
            key = room.load("bound-chat.json")["conversation_key"]
            wait = source_wait(scope, key)
            ticket = wait.pending_ticket()
            if not ticket:
                return
            stage = READ_STAGE.set("private_pending_observer")
            try:
                snapshot()
                read_source(wait, scope, ticket)
            finally:
                READ_STAGE.reset(stage)

    original=server.call_tool
    async def traced(name,arguments,context=None):
        action=arguments.get("action","outline") if name=="bct_loop_recipe" else name
        token=TRACE_ID.set(uuid.uuid4().hex)
        witness_token = None
        try:
            audit("chatgpt-calls",event="received",action=action,mcp_id=context.request_id if context is not None else None)
            if name=="bct_loop_recipe" and action not in LOOP_ACTIONS:
                raise ValueError("PRIVATE_LOOP_ACTION_OUTSIDE_TRIAL")
            if name == "bct_loop_recipe" and action in {"prepare_solo", "start_solo"}:
                if arguments.get("work_id") != WORK:
                    raise ValueError("PRIVATE_WORK_MISMATCH")
                scope = room.load("scope.json")
                arguments, form = private_source.canonical_arguments(
                    arguments, scope, room.load("single-submission-reservation.json"))
                audit("private-source", event="input_form", action=action, form=form)
                if form == "NOT_PROVIDED":
                    raise ValueError("PRIVATE_SOURCE_INSTRUCTION_REQUIRED")
                await asyncio.to_thread(snapshot)
                key = room.load("bound-chat.json")["conversation_key"]
                for field in ("conversation_key", "manager_conversation_key"):
                    if arguments.get(field) and arguments[field] != key:
                        raise ValueError("PRIVATE_SOURCE_CONVERSATION_MISMATCH")
                work = store.get_work(WORK)
                resumed = recovery.for_instruction(work, arguments["instruction_text"]) if recovery else None
                if resumed:
                    if key != recovery.target(resumed)["conversation_key"]:
                        raise ValueError("PRIVATE_SOURCE_CONVERSATION_MISMATCH")
                    if action == "prepare_solo":
                        recovery.check_ticket(resumed, arguments.get("continuation_id"))
                    elif not resumed["trigger_key"]:
                        raise ValueError("PRIVATE_SOURCE_PREPARE_REQUIRED")
                    wait_target = private_source.BoundTurn(key, scope["tab_id"], scope["window_id"],
                                                           resumed["wake_sha"], resumed["terminal_at"])
                    stage = READ_STAGE.set("separate_start_wake_before_core")
                    try:
                        reply = await asyncio.to_thread(read_bound, scope, key)
                        wake_key = wait_target.read_key(reply)
                        if not wake_key:
                            outcome = {"status": "SOURCE_PENDING", "next_action":
                                       "The app is checking this wake in the current conversation. Present a short "
                                       "progress update and repeat this tool call with the same original request and recovery number."}
                            audit("chatgpt-calls", event="returned", action=action, status=outcome["status"],
                                  core_called=False, db_phase=phase())
                            return CallToolResult(content=[TextContent(type="text", text=json.dumps(outcome))],
                                                  structured_content=outcome)
                        if wake_key == resumed["original_key"] or (resumed["trigger_key"] and wake_key != resumed["trigger_key"]):
                            raise ValueError("SOLO_START_WAKE_TURN_CHANGED")
                        witness_token = WITNESS.set((wait_target, wake_key, reply["observedAt"]))
                        arguments = {k:v for k,v in arguments.items() if k != "continuation_id"}
                    finally:
                        READ_STAGE.reset(stage)
                else:
                    wait = source_wait(scope, key)
                    if action == "prepare_solo":
                        ticket = arguments.get("continuation_id", "")
                        if not isinstance(ticket, str) or not ticket.isascii() or len(ticket) > 128:
                            raise ValueError("PRIVATE_SOURCE_TICKET_MISMATCH")

                        def poll_source():
                            with source_lock:
                                return read_source(wait, scope, ticket)

                        stage = READ_STAGE.set("separate_before_prepare")
                        try:
                            outcome = await asyncio.to_thread(poll_source)
                            # Return the first pending result immediately so assistant prose can render.
                            # Subsequent tool calls wait briefly without busy-looping the model.
                            deadline = time.monotonic() + 9
                            while ticket and outcome["status"] == "SOURCE_PENDING" and time.monotonic() < deadline:
                                await asyncio.sleep(1.5)
                                outcome = await asyncio.to_thread(poll_source)
                        finally:
                            READ_STAGE.reset(stage)
                        if outcome["status"] != "READY":
                            audit("chatgpt-calls", event="returned", action=action, status=outcome["status"],
                                  core_called=False, db_phase=phase())
                            return CallToolResult(content=[TextContent(type="text", text=json.dumps(outcome,
                                ensure_ascii=False))], structured_content=outcome)
                        arguments = {k:v for k,v in arguments.items() if k != "continuation_id"}
                    witness_token = WITNESS.set(wait.start_witness())
            if name in {"bct_test","bct_scoped_read"}:
                if arguments.get("work_id")!=WORK:
                    raise ValueError("PRIVATE_WORK_MISMATCH")
                if name=="bct_test":
                    payload=arguments.get("arguments") or {}
                    selectors=project_facts()["unittest_selectors"]
                    if not isinstance(payload, dict):
                        audit("test-inputs", event="rejected", missing_fields=["arguments"], invalid_fields=[])
                        raise ValueError("PRIVATE_WEEKLY_TEST_SCOPE: arguments")
                    required = ("kind", "cwd", "targets")
                    missing = [field for field in required if field not in payload]
                    invalid = []
                    if "kind" in payload and payload["kind"] != "unittest":
                        invalid.append("kind")
                    if "cwd" in payload:
                        try:
                            exact_cwd = isinstance(payload["cwd"], str) and Path(payload["cwd"]).resolve() == REPO.resolve()
                        except (ValueError, OSError, RuntimeError):
                            exact_cwd = False
                        if not exact_cwd:
                            invalid.append("cwd")
                    if "targets" in payload:
                        targets = payload["targets"]
                        if (not isinstance(targets, list) or not targets or
                                any(not isinstance(target, str) or target not in selectors for target in targets)):
                            invalid.append("targets")
                    if missing or invalid:
                        audit("test-inputs", event="rejected", missing_fields=missing, invalid_fields=invalid)
                        fields = ", ".join("arguments." + key for key in (*missing, *invalid))
                        raise ValueError("PRIVATE_WEEKLY_TEST_SCOPE: " + fields)
                    audit("test-inputs", event="accepted", missing_fields=[], invalid_fields=[])
            result=await original(name,arguments,context)
            value=result.structured_content or {}
            audit("chatgpt-calls",event="returned",action=action,status=value.get("status"),
                  error=safe_code(value.get("error")),reason=safe_code(value.get("reason")),
                  missing=value.get("input_receipt"),source_capture=value.get("source_capture"),
                  confirmation=(value.get("source_confirmation") or {}).get("status"),
                  challenge_sha=hashlib.sha256(value["display_line"].encode()).hexdigest() if value.get("display_line") else None,
                  db_phase=phase())
            return result
        except Exception as exc:
            audit("chatgpt-calls",event="error",action=action,kind=type(exc).__name__,code=safe_code(str(exc).split(":", 1)[0]))
            raise
        finally:
            if witness_token is not None:
                WITNESS.reset(witness_token)
            TRACE_ID.reset(token)
    server.call_tool=traced
    tools=sorted(t.name for t in await server.list_tools())
    assert set(tools)==allowed|{"read_weekly_project"}
    audit("loaded",candidate=PIN,native_path="isolated_rcc_named_pipe",binding_sha256=private_binding.digest(private_binding.__file__),source=str(room.TREE),db=str(DB),transport="stdio",tools=tools,
          fixture_project=PROJECT_PIN, registration=runner.register_initial_watch.__func__.__module__,
          observer=runner.run_once.__func__.__module__, script_sha=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
          private_source_sha=hashlib.sha256(Path(private_source.__file__).read_bytes()).hexdigest())
    return server,runner,observe_pending


async def main():
    server,runner,observe_pending = await build_private_app()
    if sys.argv[1:]==["--check"]:
        print(json.dumps({"tools":sorted(t.name for t in await server.list_tools()),"phase":phase(),"running":False}))
        return
    assert sys.argv[1:] in (["--stdio"], ["--observe"])
    async def poll():
        while True:
            try:
                await asyncio.to_thread(observe_pending)
                events=await asyncio.to_thread(runner.run_once)
                if events:
                    audit("runner",events=events,db_phase=phase())
            except Exception as exc:
                audit("runner",kind=type(exc).__name__,code=safe_code(exc))
            await asyncio.sleep(2)
    if sys.argv[1:] == ["--observe"]:
        if not (ROOT / "startup-recovery.json").is_file():
            raise ValueError("PRIVATE_STANDALONE_OBSERVER_NOT_RESERVED")
        await poll()
        return
    if (ROOT / "startup-recovery.json").is_file():
        await server.run_stdio_async()
        return
    task=asyncio.create_task(poll())
    try:
        await server.run_stdio_async()
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


if __name__=="__main__":
    asyncio.run(main())
