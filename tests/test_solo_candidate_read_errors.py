"""Exercise prepare_solo through the real roster, attachment and browser read code."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from bct.core.models import Work
from bct.core.store import Store
from bct.features.rcc import BrowserFeature
from bct.integrations.rcc import RelayEffectUnknown, RelayUnavailable
from bct.mcp_server import build_mcp
from bct.send_delayed_message import _rcc_submitted_text_sha256
from test_loop_self_dispatch import snapshot


KEYS = [f"{n:08x}-0000-4000-8000-{n:012x}" for n in range(1, 10)]
PROMPT = "Synthetic source for this test only"
PRIVATE = "unrelated-private-canary"
DENIED = "Cannot access contents of the page. Extension manifest must request permission to access the respective host."


async def scan(scenario, *, armed=True):
    view = snapshot(owner=KEYS[-1])
    nodes = view["current_nodes"]
    instance, = view["rcc"]["instances"]
    node_template, = nodes["items"]
    tab_template, = instance["tabs"]
    nodes["observation"].update(reported_instance_count=1, fresh_instance_count=1)
    nodes["unavailable_instances"] = 0
    nodes["items"], instance["tabs"] = [], []
    tabs = []
    first_unready = scenario not in ("all_ready", "unique_count_two", "duplicate_sources")
    for position, key in enumerate(KEYS, start=1):
        # Candidate 1 uses the read-only route, as in the historical scan.
        flags = {"telemetry": {"readiness": ""}} if position == 1 and first_unready else {}
        nodes["items"].append({**node_template, **flags, "conversation_uuid": key, "tab_id": 100 + position})
        instance["tabs"].append({**tab_template, **flags, "conversation_key": key, "tab_id": 100 + position})
        tabs.append({"conversationKey": key, "tabId": 100 + position, "windowId": 3})

    state_reads = 0
    read_positions = []

    def request(*, command, request_id, **wire):
        nonlocal state_reads
        reply = {"type": "host:result", "requestId": request_id, "ok": True}
        if command == "rcc_get_extension_state":
            state_reads += 1
            state = {"sessionId": instance["session_id"], "instanceId": instance["instance_id"],
                     "tabs": [dict(t) for t in tabs]}
            if state_reads == 8:
                if scenario == "session":
                    state["sessionId"] = "c" * 32
                elif scenario in ("tab", "window"):
                    state["tabs"][7]["tabId" if scenario == "tab" else "windowId"] += 1000
                elif scenario == "missing_tab":
                    state["tabs"].pop(7)
                elif scenario == "duplicate_tab":
                    state["tabs"].append({**tabs[7], "tabId": 900})
                elif scenario == "state_pipe":
                    raise RelayUnavailable("RCC_PIPE_UNAVAILABLE:" + PRIVATE)
                elif scenario == "unknown_state_transport":
                    raise RelayUnavailable(PRIVATE)
            return {**reply, "state": state}
        assert command == "read-latest-assistant"
        position = KEYS.index(wire["extra"]["conversationKey"]) + 1
        read_positions.append(position)
        if position == 1 and scenario == "malformed_first":
            return [PRIVATE]
        if (position == 1 and first_unready) or (position == 8 and scenario == "access"):
            return {**reply, "ok": False, "error": DENIED}
        if position == 8:
            if scenario == "read_timeout":
                raise RelayEffectUnknown("RCC_RESPONSE_TIMEOUT_AFTER_DISPATCH:" + PRIVATE)
            if scenario == "unknown_error":
                return {**reply, "ok": False, "error": PRIVATE + ":" + KEYS[7]}
            if scenario == "identity_error":
                return {**reply, "ok": False, "error": "READ_LATEST_ASSISTANT_IDENTITY_MISMATCH"}
            if scenario in ("pane_unverified", "pane_changed"):
                return {**reply, "ok": False, "error": "READ_LATEST_ASSISTANT_" + scenario.upper()}
            if scenario == "wrong_chat":
                return {**reply, "conversationKey": KEYS[2]}
            if scenario == "empty_reply":
                return {}
        source = PROMPT if position == 9 or position == 8 and scenario in ("two_matches", "duplicate_sources") else PRIVATE
        return {**reply, **tabs[position - 1], "latestUserTurnKey": KEYS[position - 1] + ":0:user",
                "latestUserTextOccurrenceCount": 2 if position == 9 and scenario in ("repeated", "unique_count_two") else 1,
                "latestUserSha256": _rcc_submitted_text_sha256(source), "responseText": PRIVATE}

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = Store(root / "state.sqlite")
        store.create_work(Work("trial", "test", (tmp,), frozenset({"browser"}), "bct-mcp-local"))
        capture = root / "solo-prepare-capture"
        if armed:
            capture.mkdir()
            (capture / "target.json").write_text(json.dumps({
                "instance_id": instance["instance_id"], "session_id": instance["session_id"],
                "tab_id": tabs[-1]["tabId"], "window_id": 3, "expires_at_unix": int(time.time()) + 300,
            }))
        client = Mock()
        client.request.side_effect = request
        ops = SimpleNamespace(capabilities=("browser",), _features={"browser": BrowserFeature(client=client)})
        server = build_mcp(SimpleNamespace(store=store, operations=ops),
                           status_provider=lambda: {"monitor": view}, compact_catalogue=True)
        result = (await server.call_tool("bct_loop_recipe", {
            "action": "prepare_solo", "work_id": "trial", "instruction_text": PROMPT,
        })).structured_content
        ref = result.get("source_capture")
        record = json.loads((capture / (ref["receipt_id"] + ".json")).read_bytes()) if ref else {}
        return result, record, read_positions


class SoloCandidateReadErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_eighth_candidate_detail_with_unvisited_selected_tab(self):
        cases = {
            "session": "DELAYED_TARGET_SESSION_MISMATCH", "tab": "DELAYED_TARGET_TAB_MISMATCH",
            "window": "DELAYED_TARGET_WINDOW_MISMATCH", "missing_tab": "DELAYED_TARGET_NOT_EXACT",
            "duplicate_tab": "DELAYED_TARGET_NOT_EXACT", "state_pipe": "RCC_PIPE_UNAVAILABLE",
            "access": "RCC_PAGE_ACCESS_DENIED", "read_timeout": "RCC_RESPONSE_TIMEOUT_AFTER_DISPATCH",
            "identity_error": "READ_LATEST_ASSISTANT_IDENTITY_MISMATCH",
            "pane_unverified": "READ_LATEST_ASSISTANT_PANE_UNVERIFIED",
            "pane_changed": "READ_LATEST_ASSISTANT_PANE_CHANGED",
            "wrong_chat": "READ_LATEST_ASSISTANT_CONVERSATION_MISMATCH",
            "unknown_error": "RCC_READ_ERROR_UNCLASSIFIED", "empty_reply": "RCC_READ_NO_ENVELOPE",
            "unknown_state_transport": "RCC_TRANSPORT_ERROR",
        }
        for scenario, code in cases.items():
            with self.subTest(scenario=scenario):
                result, record, reads = await scan(scenario)
                self.assertEqual(result["reason"], "LOOP_START_SOURCE_UNAVAILABLE")
                self.assertEqual(record["read_state"], "NOT_VISITED")
                self.assertEqual(record["roster_reads"][0]["observation_state"], "FRESH")
                self.assertNotIn("rcc", record)
                self.assertNotIn(9, reads)
                self.assertNotIn("entry_context_id", result)
                errors = record["candidate_read_errors"]
                self.assertEqual([(e["position"], e["code"]) for e in errors],
                                 [(1, "RCC_PAGE_ACCESS_DENIED"), (8, code)])
                times = [e["observed_at_unix_ns"] for e in errors]
                self.assertEqual(sorted(times), times)
                for event in errors:
                    self.assertEqual(set(event), {"position", "code", "observed_at_unix_ns"})
                    self.assertLessEqual(record["started_at_unix_ns"], event["observed_at_unix_ns"])
                    self.assertLessEqual(event["observed_at_unix_ns"], record["finished_at_unix_ns"])
                serialized = json.dumps(record)
                for private_value in [*KEYS[:-1], PRIVATE, PROMPT, DENIED,
                                      _rcc_submitted_text_sha256(PRIVATE), "delayed-read-"]:
                    self.assertNotIn(private_value, serialized)
                unarmed, no_record, same_reads = await scan(scenario, armed=False)
                self.assertEqual((unarmed["reason"], no_record, same_reads), (result["reason"], {}, reads))

    async def test_source_selection_and_confirmation_have_the_same_outcome_with_capture_off(self):
        expected = {"all_ready": "PREPARED", "one_denied": "SOURCE_CONFIRMATION_REQUIRED",
                    "repeated": "LOOP_START_SOURCE_COMPETITOR_UNVERIFIED",
                    "two_matches": "LOOP_START_SOURCE_COMPETITOR_UNVERIFIED",
                    "malformed_first": "LOOP_START_SOURCE_COMPETITOR_UNVERIFIED",
                    "unique_count_two": "LOOP_START_SOURCE_NOT_UNIQUE",
                    "duplicate_sources": "LOOP_START_SOURCE_AMBIGUOUS"}
        for scenario, outcome in expected.items():
            for armed in (False, True):
                with self.subTest(scenario=scenario, armed=armed):
                    result, record, reads = await scan(scenario, armed=armed)
                    self.assertEqual(result.get("reason", result["status"]), outcome)
                    self.assertEqual(reads, list(range(1, 10)))
                    if outcome == "PREPARED":
                        self.assertEqual(result["source_user_turn_key"], KEYS[-1] + ":0:user")
                    else:
                        self.assertNotIn("manager", result)
                    if armed:
                        self.assertEqual(record["read_state"], "RETURNED")
                        if scenario == "malformed_first":
                            self.assertEqual(record["candidate_read_errors"][0]["code"], "RCC_READ_ERROR_UNCLASSIFIED")
                    else:
                        self.assertEqual(record, {})
