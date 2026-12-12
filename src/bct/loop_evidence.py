"""Explicit file-pinned evidence bindings; legacy Git/unittest stays separate."""
from __future__ import annotations

import re

FILE_TEST_KINDS = frozenset({"node_test", "file_sha256"})
FILE_CONDITION_FIELDS = ("description", "test_kind", "test_target", "source_files")
FILE_CONDITION_GUIDANCE = (
    "For Git/unittest conditions use description, test_target (exact dotted unittest selector) "
    "and source_head (full Git SHA). Alternatively use description, test_kind (node_test or "
    "file_sha256), test_target (one project-relative forward-slash file path), and source_files "
    "(object mapping declared project-relative source/artifact paths, including test_target, "
    "to lowercase SHA-256 of the exact bytes). For file_sha256 pin just the target artifact. "
    "For node_test pin the test and all relevant project sources; the receipt attests only declared files. "
)
FILE_RUN_GUIDANCE = (
    "For node_test or file_sha256 run bct_test with arguments.kind equal to test_kind, "
    "arguments.cwd inside the Work, arguments.targets exactly [test_target], and "
    "arguments.source_files exactly the condition's source_files. The runner checks the pinned "
    "bytes before and after execution; node_test must execute at least one passing test and "
    "have no skipped, todo, failed or cancelled tests. file_sha256 checks bytes only, not behavior. "
)


def is_file_test_kind(value):
    return isinstance(value, str) and value in FILE_TEST_KINDS


def relative_file(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 512:
        raise ValueError("invalid relative file")
    if any(c in value for c in '\\:*?"<>|\0') or any(
            not part or part in {".", ".."} or part.endswith((" ", ".")) or
            part.startswith("-") or any(ord(c) < 32 for c in part)
            for part in value.split("/")):
        raise ValueError("invalid relative file")
    return value


def file_pins(kind, target, source_files):
    """Canonical, bounded exact binding shared by Loop and the test capability."""
    if not is_file_test_kind(kind):
        raise ValueError("invalid file test kind")
    relative_file(target)
    if kind == "node_test" and (not target.endswith((".js", ".cjs", ".mjs"))
                                or any(c in target for c in "[]{}!")):
        raise ValueError("node test requires a JavaScript file")
    if not isinstance(source_files, dict) or not 1 <= len(source_files) <= 64:
        raise ValueError("invalid source_files")
    pins = {}
    folded = set()
    for path, digest in source_files.items():
        relative_file(path)
        if path.casefold() in folded or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("invalid source_files")
        folded.add(path.casefold())
        pins[path] = digest
    if target not in pins or (kind == "file_sha256" and len(pins) != 1):
        raise ValueError("target must be pinned")
    return dict(sorted(pins.items()))


def receipt_matches(condition, evidence):
    """A successful observation alone is not a passing condition."""
    if not isinstance(condition, dict) or evidence.get("status") != "PASS" or evidence.get("returncode") != 0:
        return False
    kind = condition.get("test_kind", "unittest")
    if evidence.get("kind") != kind or evidence.get("targets") != [condition.get("test_target")]:
        return False
    if kind == "unittest":
        return (evidence.get("source_head") == condition.get("source_head") and
                bool(evidence.get("test_source_paths")))
    if is_file_test_kind(kind):
        count = evidence.get("test_count")
        return (evidence.get("source_files") == condition.get("source_files") and
                type(count) is int and count > 0 and
                (kind != "file_sha256" or count == 1))
    return False
