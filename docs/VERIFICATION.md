# Bounded verification

If an existing connector still caches the old tool list, call `bct_test` with
`arguments.operation="verify"` and the same steps. This routes to exactly the same
verify capability, permissions, digest and receipt; it does not grant verification
through test-only scope. New catalogues expose `bct_verify` directly.

Create one work allowing `verify` and each requested child (`read`, `test`,
`github_pr_status`). Submit `bct_verify` with a unique operation ID and this shape:

```json
{
  "steps": [
    {"id": "source", "capability": "read", "arguments": {"path": "D:\\project\\module.py"}},
    {"id": "compile", "capability": "test", "arguments": {
      "cwd": "D:\\project", "kind": "py_compile", "targets": ["module.py"], "timeout_s": 60
    }}
  ]
}
```

Then retrieve `bct_operation_get(work_id, operation_id, wait_seconds=25)`. Reconnect and
retrieve the same ID if transport is lost. RUNNING means wait/inspect, not resubmit under
a new ID. FINISHED/UNKNOWN means investigate existing evidence; never retry the effect.
The receipt is a permanent observation, not a current source or CI approval token.

Each prepared step is also stored in the SQLite `operation_steps` journal before the first
child is dispatched. `bct_operation_get` returns this as `step_journal`, including the stable
step request digest, `PENDING/RUNNING/FINISHED/SKIPPED` state, outcome, bounded evidence and
timestamps. A process loss can therefore distinguish completed steps from the exact in-flight
step. It does not make that in-flight effect safe to retry: `RUNNING` without a terminal
checkpoint remains unresolved until capability-specific reconciliation proves the effect.

## Fixed recipes

Versioned recipes use the same `verify` capability, policy checks, claims, worker and receipt.
They are server-owned plans rather than caller-defined control flow. V1 exposes:

- `local-python-validation` version `1`: one bounded batch metadata read followed by one
  existing `py_compile` or `unittest` step.
- `pr-readiness` version `1`: one exact-head required-check observation/wait.

Submit a fixed recipe with `recipe_id`, exact `recipe_version`, and `inputs` instead of
`steps`. Unknown recipe names, versions and input fields fail before an operation is recorded.
The normalized plan receives a stable SHA-256 `plan_digest` in its final evidence.

```json
{
  "recipe_id": "local-python-validation",
  "recipe_version": 1,
  "inputs": {
    "paths": ["D:\\project\\module.py"],
    "cwd": "D:\\project",
    "kind": "py_compile",
    "targets": ["module.py"],
    "timeout_s": 60
  }
}
```

Recipes do not support arbitrary YAML, loops, conditions, nested recipes, writes, Git
mutations, merge or deployment. Those remain separate capabilities with their existing
approval and exact-effect contracts.

For CI, add a `github_pr_status` step with repository, number, exact expected_head,
required_checks, and optional wait_seconds up to 300. Standalone CI waits use the same
existing capability. A pending check at the deadline is PENDING, not PASS. Verification
stops on it. A later fresh read may use a new operation ID after the prior wait completes.
Merge independently rechecks the exact head and required checks; old receipts cannot
authorize merging a changed PR.

Reads return metadata only in this recipe. Single reads are wrapped in the existing
bounded batch contract. Use `bct_scoped_read(operation=batch)` separately for file contents.
Test PASS/FAIL/TIMEOUT, file hashes and CI details are returned together as durable
step evidence. Test output and file bodies are not persisted. Tests execute project
code under the existing test permissions and are not an OS sandbox.

Use `bct_status` for a compact fresh snapshot; `compact=false` returns full bounded
history. Avoid repeatedly looking up completed receipts already present in context.
Do not cache live state, permissions, or deployment preconditions for authorization.

Verification has at most eight steps, one durable operation and the union of the
existing child claims. Steps are sequential and stop on failure; it is not an atomic
rollback transaction and does not claim exactly-once external effects. Tests with
unverified side effects and crashed workers require review rather than automatic retry.

## Solo Loop: typed file-pinned evidence

A solo completion condition can use the original Git/unittest shape without
changes:

    {"description":"verify total","test_target":"checks.Result.test_total","source_head":"<full Git SHA>"}

For a project without Git, the alternative is explicit and never interpreted
as a legacy Git condition:

    {"description":"verify receiver", "test_kind":"node_test",
     "test_target":"receiver.test.cjs",
     "source_files":{"receiver.test.cjs":"<64 lowercase hex digits>",
                     "receiver.cjs":"<64 lowercase hex digits>"}}

The pins are SHA-256 of raw file bytes, not text normalized for newlines.
Register the exact intended pins in plan.completion_conditions before start;
for an output whose exact bytes are predictable the pin may be registered
before it exists. Include the test entry point and relevant source files.
The manifest is bounded to 64 named files and 64 MiB total per observation.
Only these files are attested, not every transitive import or environment
dependency. If the intended pinned bytes change, the existing immutable
objective cannot silently be repinned; start a new reviewed objective.

Use bct_test with arguments.kind=node_test, arguments.cwd set to the authorized
project directory, arguments.targets=["receiver.test.cjs"], and
arguments.source_files equal to the condition's manifest. This invokes the
installed Node runtime with its built-in TAP runner; no npm scripts, shell
expansion or caller-supplied executable are used. The runtime must be installed
and support node --test. Node counts a script test file as one test when it has
no explicit node:test cases; use meaningful assertions in that file.
The test receipt includes kind, exact target, actual matching pins, test_count,
status and returncode only when appropriate. A nonzero exit, no passing test
summary, skip/todo/cancellation, timeout, missing or changed pin prevents PASS.

For exact byte artifacts (not behavioral verification), use test_kind and
arguments.kind=file_sha256 with one target file and only that file's expected
SHA-256 in source_files. No subprocess executes in this mode.

Both modes resolve the cwd within the authorized Work, reject relative-path
escapes/reparse paths, and compare file bytes before and after. Node tests are
ordinary authorized project code, not an OS sandbox. A receipt attests the
observed execution/bytes, not continuous immutability after the observation.
A PASS receipt from the current Watch must match the exact kind, target and
pins; an earlier Watch, another Work/principal/assignment epoch, unrelated
test, different hash or mere APPLIED status does not qualify. Original
request review, plan continuity and final response observation are unchanged.
Existing Git/unittest receipts must still attest the clean Git HEAD and
executed test source paths; file receipts cannot satisfy those conditions.
