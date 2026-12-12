"""Scoped file hash checks and explicit Node test execution."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from bct.core.models import FeatureResult, Outcome, PreconditionError
from bct.loop_evidence import file_pins
from .common import is_reparse_point

_MAX_SOURCE_BYTES = 64 * 1024 * 1024
_MAX_TEST_OUTPUT_BYTES = 1024 * 1024


def observed_files(cwd, pins):
    """Hash the named regular files, not arbitrary symlink/reparse targets."""
    root = Path(cwd)
    if is_reparse_point(root):
        raise ValueError("reparse root")
    total = 0
    observed = {}
    for name in pins:
        path = root
        for part in name.split("/"):
            path = path / part
            if is_reparse_point(path):
                raise ValueError("reparse source")
        if not path.is_file() or not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
            raise ValueError("source not a scoped regular file")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > _MAX_SOURCE_BYTES:
                    raise ValueError("source byte limit")
                digest.update(chunk)
        observed[name] = digest.hexdigest()
    return observed


def prepare_file_test(kind, targets, source_files):
    if len(targets) != 1:
        raise PreconditionError("FILE_TEST_SINGLE_TARGET_REQUIRED")
    try:
        pins = file_pins(kind, targets[0], source_files)
    except (ValueError, TypeError) as exc:
        raise PreconditionError("FILE_TEST_BINDING_INVALID") from exc
    return pins


def _node_count(stdout):
    # Node's TAP runner prefixes test-authored stdout with '# '; only the
    # runner's own unprefixed summary lines count. Require exactly one summary.
    stats = {}
    for key in ("tests", "pass", "fail", "cancelled", "skipped", "todo"):
        matches = re.findall(rf"(?m)^# {key} ([0-9]+)\r?$", stdout)
        if len(matches) != 1:
            return 0
        stats[key] = int(matches[0])
    if stats["tests"] == stats["pass"] and not any(stats[k] for k in ("fail", "cancelled", "skipped", "todo")):
        return stats["tests"]
    return 0


def execute_file_test(request):
    args = request.arguments
    kind, targets = args["kind"], args["targets"]
    pins = file_pins(kind, targets[0], args["source_files"])
    started = time.perf_counter()
    stdout = stderr = ""
    count = 0
    code = None
    status = "FAIL"
    reason = "SOURCE_HASH_MISMATCH"
    try:
        before = observed_files(request.target, pins)
        if before == pins:
            if kind == "file_sha256":
                count, code = 1, 0
            else:
                node = shutil.which("node")
                if not node:
                    raise OSError("NODE_NOT_FOUND")
                env = os.environ.copy()
                for key in ("NODE_OPTIONS", "NODE_PATH", "NODE_V8_COVERAGE"):
                    env.pop(key, None)
                with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                    process = subprocess.run(
                        [node, "--test", "--test-reporter=tap", "--", "./" + targets[0]],
                        cwd=request.target, stdout=output, stderr=errors, stdin=subprocess.DEVNULL,
                        timeout=args["timeout_s"], shell=False, env=env,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    output.seek(0)
                    errors.seek(0)
                    stdout_raw = output.read(_MAX_TEST_OUTPUT_BYTES + 1)
                    stderr_raw = errors.read(_MAX_TEST_OUTPUT_BYTES + 1)
                    stdout = stdout_raw.decode("utf-8", errors="replace")
                    stderr = stderr_raw.decode("utf-8", errors="replace")
                    code = process.returncode
                bounded = max(len(stdout_raw), len(stderr_raw)) <= _MAX_TEST_OUTPUT_BYTES
                count = _node_count(stdout) if code == 0 and bounded else 0
            if not count:
                reason = "TEST_NOT_FULLY_PASSED"
            elif observed_files(request.target, pins) != pins:
                reason = "SOURCE_CHANGED_DURING_TEST"
            else:
                status, reason = "PASS", ""
    except subprocess.TimeoutExpired:
        status, reason = "TIMEOUT", "TEST_TIMEOUT"
    except (OSError, ValueError):
        reason = "SOURCE_OR_RUNNER_UNAVAILABLE"
    evidence = {"kind": kind, "status": status, "returncode": code,
                "targets": targets, "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "stdout_chars": len(stdout), "stderr_chars": len(stderr)}
    if status == "PASS":
        evidence.update(source_files=pins, test_count=count)
    else:
        evidence["reason"] = reason
    return FeatureResult(Outcome.APPLIED, evidence,
                         output={"stdout": stdout[-65536:], "stderr": stderr[-65536:]})
