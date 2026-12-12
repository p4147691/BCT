"""File-pinned test capability and evidence binding, with no Git repository."""
import hashlib
from pathlib import Path
import shutil
import tempfile
import unittest

from bct.core.models import PreconditionError, Work
from bct.features.tests import TestFeature
from bct.loop_evidence import file_pins, receipt_matches
from bct.loop_solo_start import missing_solo_start_fields
from bct.persistent_loop_runtime import _solo_conditions
from bct.loop_turns import LoopTurns
from bct.loop_recipe_contracts import LoopContractError


class FileEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = Work("file", "isolated", (str(self.root),), frozenset({"test"}), "owner")
        self.feature = TestFeature()

    def put(self, name, body):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return hashlib.sha256(body).hexdigest()

    def run_test(self, kind, target, pins):
        request = self.feature.prepare(work=self.work, arguments={
            "cwd": str(self.root), "kind": kind, "targets": [target],
            "source_files": pins, "timeout_s": 10})
        return self.feature.execute(request).evidence

    def test_hash_checks_exact_bytes_and_no_git(self):
        expected = self.put("summary.txt", "한글\n두 번째 줄\r\n".encode("utf-8"))
        pins = {"summary.txt": expected}
        condition = {"description": "exact bytes", "test_kind": "file_sha256",
                     "test_target": "summary.txt", "source_files": pins}
        receipt = self.run_test("file_sha256", "summary.txt", pins)
        self.assertEqual(receipt["status"], "PASS")
        self.assertTrue(receipt_matches(condition, receipt))
        self.assertFalse((self.root / ".git").exists())
        self.assertFalse(receipt_matches({**condition, "test_kind": "node_test"}, receipt))
        self.put("summary.txt", b"changed")
        bad = self.run_test("file_sha256", "summary.txt", pins)
        self.assertEqual(bad["status"], "FAIL")
        self.assertNotIn("source_files", bad)

    def test_condition_validation_and_no_legacy_downgrade(self):
        pin = {"checks.cjs": "a" * 64}
        condition = {"description": "test", "test_kind": "node_test",
                     "test_target": "checks.cjs", "source_files": pin}
        normalized = _solo_conditions({"completion_conditions": {"r": condition}}, {})
        self.assertEqual(normalized["r"]["planning_protocol"], "evidence-v2")
        self.assertIn("node_test", LoopTurns.validate_plan("plan", normalized)[1])
        names = missing_solo_start_fields({"plan": {"completion_conditions": {"r": {
            "description": "test", "test_kind": "node_test", "test_target": "checks.cjs"}}}})
        self.assertIn("plan.completion_conditions.*.source_files", names)
        self.assertNotIn("plan.completion_conditions.*.source_head", names)
        with self.assertRaises(LoopContractError):
            LoopTurns.validate_plan("plan", {"r": {**condition, "source_head": "b" * 40}})
        legacy = {"description": "legacy", "test_target": "checks.Result.test_result", "source_head": "b" * 40}
        self.assertFalse(receipt_matches(legacy, {"kind": "node_test", "status": "PASS",
            "returncode": 0, "targets": [legacy["test_target"]], "source_files": pin, "test_count": 1}))
        for path in ("../outside.cjs", "/absolute.cjs", "C:/outside.cjs", "a/../b.cjs", "-bad.cjs",
                     "a\\b.cjs", "a//b.cjs", "a:stream.cjs", "a?.cjs"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                file_pins("node_test", path, {path: "a" * 64})
        for pins in ({}, {"other.cjs": "a" * 64}, {"checks.cjs": "bad"},
                     {"checks.cjs": "a" * 64, "CHECKS.cjs": "b" * 64}):
            with self.subTest(pins=pins), self.assertRaises(ValueError):
                file_pins("node_test", "checks.cjs", pins)

    def test_scope_and_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as outside:
            foreign = Path(outside) / "foreign.txt"
            foreign.write_bytes(b"foreign")
            with self.assertRaises(PreconditionError):
                self.feature.prepare(work=self.work, arguments={"cwd": outside, "kind": "file_sha256",
                    "targets": ["foreign.txt"], "source_files": {"foreign.txt": hashlib.sha256(b"foreign").hexdigest()}})
            link = self.root / "link.txt"
            try:
                link.symlink_to(foreign)
            except OSError:
                return
            receipt = self.run_test("file_sha256", "link.txt", {"link.txt": hashlib.sha256(b"foreign").hexdigest()})
            self.assertEqual(receipt["status"], "FAIL")
            self.assertNotIn("source_files", receipt)

    @unittest.skipUnless(shutil.which("node"), "Node runtime unavailable")
    def test_node_real_assertions_and_invalid_evidence(self):
        source = self.put("value.cjs", b"module.exports = 'hello';")
        body = b"const assert = require('node:assert/strict'); assert.equal(require('./value.cjs'), 'hello');"
        test = self.put("checks.cjs", body)
        pins = {"checks.cjs": test, "value.cjs": source}
        condition = {"description": "real assert", "test_kind": "node_test", "test_target": "checks.cjs", "source_files": pins}
        good = self.run_test("node_test", "checks.cjs", pins)
        self.assertEqual(good["status"], "PASS", good)
        self.assertTrue(receipt_matches(condition, good))
        self.assertFalse(receipt_matches({**condition, "source_files": {"checks.cjs": test}}, good))
        self.assertFalse(receipt_matches(condition, {**good, "test_count": 0}))
        self.put("value.cjs", b"module.exports = 'changed';")
        self.assertEqual(self.run_test("node_test", "checks.cjs", pins)["reason"], "SOURCE_HASH_MISMATCH")
        for name, script in (
            ("fail", b"require('node:assert/strict').equal(1, 2);"),
            ("skip", b"require('node:test')('skip', {skip:true}, () => {});"),
            ("todo", b"require('node:test')('todo', {todo:true}, () => {});"),
            ("mutate", b"require('node:fs').writeFileSync(__filename, 'changed');"),
        ):
            with self.subTest(name=name):
                path = name + ".cjs"
                digest = self.put(path, script)
                bad = self.run_test("node_test", path, {path: digest})
                self.assertEqual(bad["status"], "FAIL", bad)
                self.assertNotIn("source_files", bad)

    @unittest.skipUnless(shutil.which("node"), "Node runtime unavailable")
    def test_wrong_hash_prevents_execution(self):
        self.put("checks.cjs", b"require('node:fs').writeFileSync('marker.txt', 'ran');")
        receipt = self.run_test("node_test", "checks.cjs", {"checks.cjs": "0" * 64})
        self.assertEqual(receipt["reason"], "SOURCE_HASH_MISMATCH")
        self.assertFalse((self.root / "marker.txt").exists())
