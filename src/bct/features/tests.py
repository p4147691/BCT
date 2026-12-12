from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from bct.core.models import FeatureRequest, FeatureResult, Outcome, PreconditionError, Work

from .common import resolve_in_work
from bct.loop_evidence import FILE_TEST_KINDS
from .file_tests import prepare_file_test, execute_file_test


# Run the ordinary unittest CLI with a result that records executed source files.
# Using -c preserves the CLI's checkout-root module resolution.
_UNITTEST_WITH_SOURCES = """
import inspect
import json
import pathlib
import sys
import unittest

report = pathlib.Path(sys.argv.pop(1))
executed = []

class SourceResult(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        try:
            method = getattr(test, test._testMethodName)
            executed.append([inspect.getsourcefile(subject)
                             for subject in (type(test), method, inspect.unwrap(method))])
        except (AttributeError, TypeError, ValueError):
            executed.append([])

try:
    unittest.main(module=None, testRunner=unittest.TextTestRunner(resultclass=SourceResult))
finally:
    report.write_text(json.dumps(executed), encoding="utf-8")
"""


def _git_test_output(cwd: str, *args) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=cwd, encoding="utf-8", stderr=subprocess.DEVNULL, timeout=5,
    ).strip()


def _executed_sources(cwd: str, head: str, report: Path, count: int) -> list[str]:
    """Prove the executed classes and methods resolve to blobs at the tested commit."""
    root = Path(cwd).resolve()
    try:
        executed = json.loads(report.read_text(encoding="utf-8"))
        if len(executed) != count or any(len(paths) != 3 for paths in executed):
            return []
        paths = {Path(file).resolve().relative_to(root).as_posix()
                 for sources in executed for file in sources}
        for path in paths:
            blob = _git_test_output(cwd, "rev-parse", f"{head}:{path}")
            actual = _git_test_output(cwd, "hash-object", f"--path={path}", "--", path)
            if actual != blob:
                return []
        return sorted(paths)
    except (OSError, UnicodeError, ValueError, TypeError, subprocess.SubprocessError):
        return []


def _clean_test_head(cwd: str) -> str:
    """Attest the commit only for a clean checkout tested from its root."""
    try:
        if Path(_git_test_output(cwd, "rev-parse", "--show-toplevel")).resolve() != Path(cwd).resolve():
            return ""
        if _git_test_output(cwd, "status", "--porcelain", "--untracked-files=normal"):
            return ""
        return _git_test_output(cwd, "rev-parse", "HEAD")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ""


class TestFeature:
    capability = "test"
    _kinds = {"py_compile", "unittest"} | FILE_TEST_KINDS

    def prepare(self, *, work: Work, arguments: dict[str, Any]) -> FeatureRequest:
        cwd = resolve_in_work(work, str(arguments.get("cwd") or ""), must_exist=True)
        if not cwd.is_dir():
            raise PreconditionError("TEST_CWD_NOT_DIRECTORY")
        kind = str(arguments.get("kind") or "")
        targets = arguments.get("targets")
        timeout = float(arguments.get("timeout_s", 60))
        if kind not in self._kinds:
            raise PreconditionError("TEST_KIND_NOT_ALLOWED")
        if not isinstance(targets, list) or not targets or len(targets) > 64:
            raise PreconditionError("TEST_TARGETS_INVALID")
        if timeout <= 0 or timeout > 600:
            raise PreconditionError("TEST_TIMEOUT_INVALID")
        if kind in FILE_TEST_KINDS:
            pins = prepare_file_test(kind, targets, arguments.get("source_files"))
            return FeatureRequest(self.capability, str(cwd),
                {"kind": kind, "targets": targets, "source_files": pins, "timeout_s": timeout},
                ("test:" + str(cwd).casefold(),))
        if "source_files" in arguments:
            raise PreconditionError("FILE_TEST_PINS_REQUIRE_EXPLICIT_KIND")
        normalized: list[str] = []
        for target in targets:
            if not isinstance(target, str) or not target or target.startswith("-"):
                raise PreconditionError("TEST_TARGET_INVALID")
            if kind == "py_compile":
                path = resolve_in_work(work, str(cwd / target), must_exist=True)
                if path.suffix.lower() != ".py":
                    raise PreconditionError("PY_COMPILE_REQUIRES_PY_FILES")
                normalized.append(str(path))
            else:
                if any(separator in target for separator in ("/", "\\")) or not all(
                    part.isidentifier() for part in target.split(".")
                ):
                    raise PreconditionError("BAD_TEST_MODULE")
                normalized.append(target)
        return FeatureRequest(
            self.capability, str(cwd), {"kind": kind, "targets": normalized, "timeout_s": timeout},
            ("test:" + str(cwd).casefold(),),
        )

    def execute(self, request: FeatureRequest) -> FeatureResult:
        kind = request.arguments["kind"]
        if kind in FILE_TEST_KINDS:
            return execute_file_test(request)
        targets = request.arguments["targets"]
        argv = [sys.executable, "-m", "py_compile", *targets] if kind == "py_compile" else [
            sys.executable, "-m", "unittest", "-q", *targets
        ]
        with tempfile.TemporaryDirectory(prefix="bct-pycache-") as cache:
            environment = os.environ.copy()
            environment["PYTHONPYCACHEPREFIX"] = cache
            src = Path(request.target) / "src"
            if src.is_dir():
                environment["PYTHONPATH"] = str(src) + os.pathsep + environment.get("PYTHONPATH", "")
            source_head = _clean_test_head(request.target) if kind == "unittest" else ""
            report = Path(cache) / "unittest-sources.json"
            if source_head:
                argv = [sys.executable, "-c", _UNITTEST_WITH_SOURCES, str(report), "-q", *targets]
            started = time.perf_counter()
            try:
                process = subprocess.run(
                    argv, cwd=request.target, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=request.arguments["timeout_s"], shell=False, env=environment,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                status = "PASS" if process.returncode == 0 else "FAIL"
                measured = re.search(r"(?m)^Ran ([1-9][0-9]*) tests? in ", process.stderr)
                verification = {}
                if (source_head and status == "PASS" and measured
                        and re.search(r"(?m)^OK$", process.stderr)
                        and _clean_test_head(request.target) == source_head):
                    sources = _executed_sources(request.target, source_head, report, int(measured[1]))
                    if sources:
                        verification = {"source_head": source_head, "targets": targets,
                                        "test_source_paths": sources}
                return FeatureResult(Outcome.APPLIED, {
                    **verification, "kind": kind, "status": status, "returncode": process.returncode,
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                    "stdout_chars": len(process.stdout), "stderr_chars": len(process.stderr),
                }, output={"stdout": process.stdout[-65536:], "stderr": process.stderr[-65536:]})
            except subprocess.TimeoutExpired as exc:
                stdout = str(exc.stdout or "")
                stderr = str(exc.stderr or "")
                return FeatureResult(Outcome.APPLIED, {
                    "kind": kind, "status": "TIMEOUT", "returncode": None,
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                    "stdout_chars": len(stdout), "stderr_chars": len(stderr),
                }, output={"stdout": stdout[-65536:], "stderr": stderr[-65536:]})
