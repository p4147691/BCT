"""Missing-input receipts at the actual public MCP boundary, without a browser or a sender."""
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from bct.core.models import Work
from bct.core.store import Store
from bct.loop_solo_start import missing_solo_start_fields
from bct.mcp_server import build_mcp
from bct.trace_timing import TRACE_ID
from test_persistent_loop_public import NoEffects


class SoloStartInputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.receipts = root / "solo-start-input"
        self.store = Store(root / "state.sqlite")
        self.store.create_work(Work("private-work", "private-title", (str(root),),
                                    frozenset({"browser"}), "bct-mcp-local"))
        self.server = build_mcp(SimpleNamespace(store=self.store, operations=NoEffects()), compact_catalogue=True)

    async def call(self, **args):
        result = await self.server.call_tool("bct_loop_recipe", {"action": "start_solo", **args})
        return result.structured_content

    def assert_receipt(self, response, missing):
        receipt = response["input_receipt"]
        self.assertEqual(receipt["state"], "RECORDED")
        self.assertEqual(receipt["missing_fields"], sorted(missing))
        record = json.loads((self.receipts / (receipt["receipt_id"] + ".json")).read_bytes())
        self.assertEqual(set(record), {"action", "receipt_id", "mcp_trace_id", "observed_at_unix_ns", "missing_fields"})
        self.assertEqual(record["action"], "start_solo")
        self.assertEqual(record["receipt_id"], receipt["receipt_id"])
        self.assertEqual(record["missing_fields"], sorted(missing))
        self.assertNotIn("private-", json.dumps(record))
        return record

    async def test_omitted_null_and_blank_report_independently_even_with_valid_conditions(self):
        plan = {"completion_conditions": {"private-req": {"description": "private-check",
                 "test_target": "checks.Result.test_result", "source_head": "a" * 40}},
                "initial_plan": {"plan_id": "private-plan", "active_stage_id": "private-stage",
                 "stages": [{"id": "private-stage", "goal": "g", "work": "w", "deliverable": "d",
                             "acceptance": "a", "depends_on": [], "requirements": ["private-req"]}]}}
        async def attempt(trace, **fields):
            token = TRACE_ID.set(trace)
            try:
                return await self.call(work_id="private-work", entry_context_id="private-entry", plan=plan, **fields)
            finally:
                TRACE_ID.reset(token)
        first, second = await asyncio.gather(
            attempt("a" * 32, instruction_text="private-instruction", direction_text=None, overall_plan="  "),
            attempt("b" * 32, direction_text="private-direction", overall_plan="private-plan"))
        self.assertEqual(first["reason"], "LOOP_START_PLAN_REQUIRED")
        self.assertEqual(second["reason"], first["reason"])
        one = self.assert_receipt(first, ["direction_text", "overall_plan"])
        two = self.assert_receipt(second, ["instruction_text"])
        self.assertEqual((one["mcp_trace_id"], two["mcp_trace_id"]), ("a" * 32, "b" * 32))
        self.assertNotEqual(one["receipt_id"], two["receipt_id"])
        with self.store._readonly() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM loop_recipe_v2_runs").fetchone()[0], 0)

    async def test_empty_call_names_every_unprovided_input(self):
        result = await self.call()
        self.assert_receipt(result, ["work_id", "entry_context_id", "instruction_text", "direction_text",
                                     "overall_plan", "plan.completion_conditions", "plan.initial_plan"])

    async def test_nested_paths_never_store_request_keys_values_or_stage_ids(self):
        result = await self.call(work_id="private-work", entry_context_id="private-entry",
                                 instruction_text="private-instruction", direction_text="private-direction",
                                 overall_plan="private-plan", plan={
            "completion_conditions": {"private-text-as-a-key": {"description": "private-description"}},
            "initial_plan": {"active_stage_id": "private-stage", "stages": [
                {"id": "private-stage", "goal": "private-goal", "depends_on": [], "requirements": []}]}})
        self.assert_receipt(result, ["plan.completion_conditions.*.test_target", "plan.completion_conditions.*.source_head",
                                     "plan.initial_plan.plan_id", "plan.initial_plan.stages[].work",
                                     "plan.initial_plan.stages[].deliverable", "plan.initial_plan.stages[].acceptance",
                                     "plan.initial_plan.stages[].requirements"])

    async def test_write_failure_stays_explicit_and_keeps_original_validation_error(self):
        self.receipts.touch()
        result = await self.call()
        self.assertEqual(result["reason"], "LOOP_SOLO_START_CONDITIONS_REQUIRED")
        self.assertEqual(result["input_receipt"]["state"], "WRITE_FAILED")
        self.assertNotIn("receipt_id", result["input_receipt"])

    def test_legacy_top_level_conditions_use_their_actual_location(self):
        names = missing_solo_start_fields({"completion_conditions": {"private-req": {"description": "ok"}}})
        self.assertIn("completion_conditions.*.test_target", names)
        self.assertNotIn("plan.completion_conditions", names)
