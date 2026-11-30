from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bct import BCT
from bct.core.models import (
    AuthorizationError, ConflictError, FeatureRequest, FeatureResult, Outcome,
    Principal, UnknownEffectError,
)


class CountingFeature:
    capability = "write"

    def __init__(self):
        self.calls = 0

    def prepare(self, *, work, arguments):
        resource = str(arguments.get("resource", "counter"))
        return FeatureRequest(self.capability, resource, dict(arguments), ("counter:" + resource,))

    def execute(self, request):
        self.calls += 1
        return FeatureResult(Outcome.APPLIED, {"calls": self.calls})


class UnknownFeature(CountingFeature):
    def execute(self, request):
        self.calls += 1
        raise UnknownEffectError("lost result after dispatch")


class UnverifiedReadFeature(CountingFeature):
    capability = "read"

    def __init__(self):
        super().__init__()
        self.store = None
        self.claim_seen_during_measurement = None

    def execute(self, request):
        self.calls += 1
        if self.store is not None:
            self.claim_seen_during_measurement = any(
                row["operation_id"] == request.operation_id
                for row in self.store.claim_diagnostics()
            )
        raise UnknownEffectError("READ_OBSERVATION_TIMEOUT")


class UnexpectedFeature(CountingFeature):
    def execute(self, request):
        self.calls += 1
        raise RuntimeError("local feature contract failure")


class UnknownChromeTabFeature:
    capability = "desktop_chrome_tab_select"

    def prepare(self, *, work, arguments):
        return FeatureRequest(
            self.capability, "select:chrome-tab", dict(arguments),
            ("desktop-control:interactive-session",),
        )

    def execute(self, request):
        raise UnknownEffectError(
            "DESKTOP_SESSION_AGENT_EFFECT_UNKNOWN:CHROME_TAB_ACTION_CHANGED_FOREGROUND"
        )


class ProvenChromeTabReconcileFeature:
    capability = "desktop_chrome_tab_reconcile"

    def prepare(self, *, work, arguments):
        return FeatureRequest(
            self.capability, "reconcile:chrome-tab:" + arguments["original_operation_id"],
            dict(arguments), ("desktop-control-reconcile:" + arguments["original_operation_id"],),
        )

    def execute(self, request):
        return FeatureResult(
            Outcome.APPLIED, {"reconciled": True},
            reconciled_operation_ids=(request.arguments["original_operation_id"],),
        )


class BlockingFeature(CountingFeature):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def execute(self, request):
        self.calls += 1
        self.started.set()
        if not self.release.wait(5):
            raise RuntimeError("test release timeout")
        return FeatureResult(Outcome.APPLIED, {"calls": self.calls})


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.policy = self.root / "bct.toml"
        self.policy.write_text(
            '[policy]\nnormal_actions=["read","write","test","git_commit",'
            '"desktop_chrome_tab_select","desktop_chrome_tab_reconcile"]\n'
            'approval_actions=["deploy"]\n', encoding="utf-8"
        )
        self.bct = BCT(state_path=self.root / "state.sqlite", policy_path=self.policy)
        actions = frozenset({
            "read", "write", "test", "git_commit",
            "desktop_chrome_tab_select",
        })
        self.owner = Principal("owner", "test", actions)
        self.other = Principal("other", "test", actions)
        self.bct.create_work(work_id="work-1", request_summary="test", roots=[str(self.root)],
                             actions=sorted(actions), principal=self.owner)

    def tearDown(self):
        self.temp.cleanup()

    def replace_feature(self, feature):
        self.bct.operations._features[feature.capability] = feature

    def test_unknown_claim_after_reservation_prevents_dispatch(self):
        feature = CountingFeature()
        self.replace_feature(feature)
        operations = self.bct.operations
        store = operations.store
        original_begin = operations._begin

        def begin_with_late_unknown(**kwargs):
            result = original_begin(**kwargs)
            store.begin_operation(operation_id="late-source", work=store.get_work("work-1"),
                principal_id="owner", request_digest="late", capability="write", target="other",
                resources=("counter:other",), policy_revision="test")
            store.finish_operation(operation_id="late-source", outcome=Outcome.UNKNOWN,
                                   error="uncertain", evidence={}, release_claims=False)
            return result

        with patch.object(operations, "_begin", side_effect=begin_with_late_unknown):
            receipt = operations.run(principal=self.owner, work_id="work-1", operation_id="guarded",
                capability="write", arguments={}, require_clear_unknown_claims=True)
        self.assertEqual(receipt.outcome, Outcome.NOT_APPLIED)
        self.assertEqual(receipt.error, "LOOP_SOLO_RECONCILIATION_REQUIRED")
        self.assertEqual(feature.calls, 0)
        with store._readonly() as db:
            claims = [row[0] for row in db.execute("SELECT operation_id FROM resource_claims WHERE unresolved=1")]
        self.assertEqual(claims, ["late-source"])
        journal = store.get_effect_journal_for(operation_id="guarded", work_id="work-1", principal_id="owner")
        self.assertNotIn("DISPATCH_INTENT", {item["stage"] for item in journal})

    def test_recover_already_persisted_receipt_after_unexpected_exception(self):
        # Simulates a lost response after the feature itself atomically committed
        # the original result. Recovery must not replace APPLIED with UNKNOWN.
        class PersistThenRaise(CountingFeature):
            def __init__(self, store):
                super().__init__()
                self.store = store

            def execute(self, request):
                self.calls += 1
                self.store.finish_operation(
                    operation_id=request.operation_id,
                    outcome=Outcome.APPLIED,
                    evidence={"source": "exact-original-commit"},
                    error=None, release_claims=True,
                )
                raise RuntimeError("transport lost after durable commit")

        feature = PersistThenRaise(self.bct.store)
        self.replace_feature(feature)
        result = self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="receipt-recovery",
            capability="write", arguments={"resource": "receipt"},
        )
        self.assertEqual(Outcome.APPLIED, result.outcome)
        self.assertEqual("exact-original-commit", result.evidence["source"])
        self.assertEqual(1, feature.calls)
        original = self.bct.store.get_operation_for(
            operation_id="receipt-recovery", work_id="work-1",
            principal_id=self.owner.principal_id,
        )
        self.assertEqual(Outcome.APPLIED, original.outcome)
        self.assertFalse(any(x["operation_id"] == "receipt-recovery"
                             for x in self.bct.store.monitor_snapshot()["unresolved_claims"]))

    def test_duplicate_operation_executes_once(self):
        feature = CountingFeature()
        self.replace_feature(feature)
        first = self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="op-1",
            capability="write", arguments={"resource": "x"},
        )
        second = self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="op-1",
            capability="write", arguments={"resource": "x"},
        )
        self.assertEqual(Outcome.APPLIED, first.outcome)
        self.assertTrue(second.duplicate)
        self.assertEqual(1, feature.calls)

    def test_exact_chrome_tab_reconcile_releases_only_proven_unknown_claim(self):
        self.assertNotIn(
            "desktop_chrome_tab_reconcile", self.bct.store.get_work("work-1").actions,
        )
        self.replace_feature(UnknownChromeTabFeature())
        original = self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="tab-unknown",
            capability="desktop_chrome_tab_select", arguments={"ordinal": 2},
        )
        self.assertEqual(Outcome.UNKNOWN, original.outcome)
        self.replace_feature(ProvenChromeTabReconcileFeature())
        reconciled = self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="tab-reconcile",
            capability="desktop_chrome_tab_reconcile",
            arguments={"original_operation_id": "tab-unknown"},
        )
        self.assertEqual(Outcome.APPLIED, reconciled.outcome)
        unresolved = self.bct.store.monitor_snapshot()["unresolved_claims"]
        self.assertFalse(any(item["operation_id"] == "tab-unknown" for item in unresolved))

    def test_background_begin_and_resume_execute_exactly_once(self):
        feature = CountingFeature()
        self.replace_feature(feature)
        call = {
            "principal": self.owner, "work_id": "work-1", "operation_id": "background-1",
            "capability": "write", "arguments": {"resource": "background"},
        }
        created, pending = self.bct.operations.begin(**call)
        repeated, duplicate = self.bct.operations.begin(**call)
        self.assertTrue(created)
        self.assertFalse(repeated)
        self.assertEqual("RUNNING", pending.state.value)
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(0, feature.calls)

        completed = self.bct.operations.resume(**call)
        completed_again = self.bct.operations.resume(**call)
        self.assertEqual(Outcome.APPLIED, completed.outcome)
        self.assertTrue(completed_again.duplicate)
        self.assertEqual(1, feature.calls)

    def test_background_resume_without_begin_is_not_applied(self):
        feature = CountingFeature()
        self.replace_feature(feature)
        result = self.bct.operations.resume(
            principal=self.owner, work_id="work-1", operation_id="background-unprepared",
            capability="write", arguments={"resource": "unprepared"},
        )
        self.assertEqual(Outcome.NOT_APPLIED, result.outcome)
        self.assertEqual("BACKGROUND_OPERATION_NOT_PREPARED", result.error)
        self.assertEqual(0, feature.calls)

    def test_same_operation_id_with_different_request_is_denied(self):
        self.replace_feature(CountingFeature())
        self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-1",
                                capability="write", arguments={"resource": "x"})
        with self.assertRaises(ConflictError):
            self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-1",
                                    capability="write", arguments={"resource": "y"})

    def test_trusted_successor_continues_terminal_work_and_reads_receipt(self):
        self.replace_feature(CountingFeature())
        self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-1",
                                capability="write", arguments={"resource": "x"})
        continued = self.bct.operations.run(
            principal=self.other, work_id="work-1", operation_id="op-2",
            capability="write", arguments={"resource": "y"},
        )
        self.assertEqual(Outcome.APPLIED, continued.outcome)
        work = self.bct.store.get_work("work-1")
        self.assertEqual("other", work.owner_principal_id)
        self.assertEqual(2, work.assignment_epoch)
        prior = self.bct.store.get_operation_for(
            operation_id="op-1", work_id="work-1",
            principal_id=self.other.principal_id,
        )
        self.assertEqual(Outcome.APPLIED, prior.outcome)

    def test_trusted_successor_cannot_take_over_active_operation(self):
        self.replace_feature(CountingFeature())
        created, _ = self.bct.operations.begin(
            principal=self.owner, work_id="work-1", operation_id="active-op",
            capability="write", arguments={"resource": "x"},
        )
        self.assertTrue(created)
        with self.assertRaisesRegex(ConflictError, "WORK_HAS_ACTIVE_OPERATION"):
            self.bct.operations.run(
                principal=self.other, work_id="work-1", operation_id="op-after-active",
                capability="write", arguments={"resource": "y"},
            )

    def test_work_actions_are_descriptive_not_a_second_permission_gate(self):
        feature = CountingFeature()
        feature.capability = "read"
        self.replace_feature(feature)
        self.bct.create_work(
            work_id="narrow-declaration", request_summary="descriptive scope",
            roots=[str(self.root)], actions=["write"], principal=self.owner,
        )
        work = self.bct.store.get_work("narrow-declaration")
        self.assertNotIn("read", work.actions)
        # The principal capability and reviewed policy remain authoritative;
        # the Work action list does not add another blocking boundary.
        result = self.bct.operations.run(
            principal=self.owner, work_id="narrow-declaration",
            operation_id="read-outside-declared-scope",
            capability="read", arguments={"resource": "status"},
        )
        self.assertEqual(Outcome.APPLIED, result.outcome)

    def test_unreliable_read_measurement_is_not_external_unknown(self):
        from bct.core.operations import _is_measurement_only_request
        feature = UnverifiedReadFeature()
        feature.store = self.bct.store
        self.replace_feature(feature)
        result = self.bct.operations.run(
            principal=self.owner, work_id="work-1",
            operation_id="read-measurement-unverified", capability="read",
            arguments={"resource": "target-info"},
        )
        self.assertEqual(Outcome.NOT_APPLIED, result.outcome)
        self.assertEqual("MEASUREMENT_UNVERIFIED",
                         result.evidence["classification"])
        self.assertFalse(result.evidence["measurement_trusted"])
        self.assertFalse(result.evidence["target_state_inferred"])
        self.assertEqual(1, feature.calls)
        self.assertIs(False, feature.claim_seen_during_measurement)
        self.assertFalse(any(
            item["operation_id"] == "read-measurement-unverified"
            for item in self.bct.store.claim_diagnostics()
        ))
        saved = self.bct.store.get_operation_for(
            operation_id="read-measurement-unverified",
            work_id="work-1", principal_id=self.owner.principal_id,
        )
        self.assertEqual(Outcome.NOT_APPLIED, saved.outcome)
        self.assertEqual("MEASUREMENT_UNVERIFIED",
                         saved.evidence["classification"])
        replay = self.bct.operations.run(
            principal=self.owner, work_id="work-1",
            operation_id="read-measurement-unverified", capability="read",
            arguments={"resource": "target-info"},
        )
        self.assertTrue(replay.duplicate)
        self.assertEqual(1, feature.calls)
        journal = self.bct.store.get_effect_journal_for(
            operation_id="read-measurement-unverified",
            work_id="work-1", principal_id=self.owner.principal_id,
        )
        self.assertTrue(any(
            item["stage"] == "EFFECT_RESULT_OBSERVED"
            and item["detail"].get("outcome") == "NOT_APPLIED"
            for item in journal
        ))
        self.assertTrue(_is_measurement_only_request(FeatureRequest(
            "browser", "state", {"command": "state"},
            ("rcc:read",), {"mutating": False},
        )))
        for capability in ("test", "verify"):
            self.assertTrue(_is_measurement_only_request(FeatureRequest(
                capability, "bounded-measurement", {"kind": "unittest"},
                ("test:isolated",), {},
            )))
        self.assertFalse(_is_measurement_only_request(FeatureRequest(
            "execute", "arbitrary-command", {"command": "unknown"},
            ("execution:arbitrary",), {},
        )))
        self.assertFalse(_is_measurement_only_request(FeatureRequest(
            "browser", "send", {"command": "send-to-tab"},
            ("rcc:send",), {"mutating": False},
        )))
        self.assertFalse(_is_measurement_only_request(FeatureRequest(
            "write", "mutation", {"mutating": False},
            ("file:mutation",), {"mutating": False},
        )))

    def test_finished_unknown_does_not_block_next_operation(self):
        feature = UnknownFeature()
        self.replace_feature(feature)
        first = self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-1",
                                        capability="write", arguments={"resource": "x"})
        self.assertEqual(Outcome.UNKNOWN, first.outcome)
        second = self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-2",
                                         capability="write", arguments={"resource": "x"})
        self.assertEqual(Outcome.UNKNOWN, second.outcome)
        self.assertEqual(2, feature.calls)
        replay = self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-1",
                                         capability="write", arguments={"resource": "x"})
        self.assertTrue(replay.duplicate)
        self.assertEqual(Outcome.UNKNOWN, replay.outcome)
        self.assertEqual(2, feature.calls)

    def test_unknown_receipt_does_not_block_unrelated_work_or_reexecute_exact_operation(self):
        unknown = UnknownFeature()
        self.replace_feature(unknown)
        options = dict(principal=self.owner, work_id="work-1", operation_id="original",
                       capability="write", arguments={"resource": "unknown-target"})
        first = self.bct.operations.run(**options)
        self.assertEqual(Outcome.UNKNOWN, first.outcome)
        self.assertEqual(1, unknown.calls)
        self.bct.create_work(work_id="independent", request_summary="independent",
                             roots=[str(self.root)], actions=["write"], principal=self.owner)
        counter = CountingFeature()
        self.replace_feature(counter)
        other = self.bct.operations.run(principal=self.owner, work_id="independent",
                                        operation_id="independent-op", capability="write",
                                        arguments={"resource": "another-target"})
        self.assertEqual(Outcome.APPLIED, other.outcome)
        self.assertEqual(1, counter.calls)
        original = self.bct.operations.run(**options)
        self.assertEqual(Outcome.UNKNOWN, original.outcome)
        self.assertTrue(original.duplicate)
        self.assertEqual(1, counter.calls)

    def test_generic_feature_exception_is_failed_not_unknown_and_releases_claim(self):
        feature = UnexpectedFeature()
        self.replace_feature(feature)
        failed = self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="contract-failure",
            capability="write", arguments={"resource": "x"},
        )
        self.assertEqual(Outcome.FAILED, failed.outcome)
        self.assertEqual("FEATURE_CONTRACT_FAILURE", failed.evidence["phase"])
        self.assertTrue(failed.evidence["unknown_requires_explicit_signal"])
        self.assertFalse(any(
            item["operation_id"] == "contract-failure"
            for item in self.bct.store.claim_diagnostics()
        ))
        successor = self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="after-contract-failure",
            capability="write", arguments={"resource": "x"},
        )
        self.assertEqual(Outcome.FAILED, successor.outcome)
        self.assertEqual(2, feature.calls)
    def test_concurrent_writer_for_same_resource_is_not_claim_blocked(self):
        feature = BlockingFeature()
        self.replace_feature(feature)
        result = []

        def first_writer():
            result.append(self.bct.operations.run(
                principal=self.owner, work_id="work-1", operation_id="op-1",
                capability="write", arguments={"resource": "x"},
            ))

        thread = threading.Thread(target=first_writer)
        thread.start()
        self.assertTrue(feature.started.wait(5))
        contender = threading.Thread(target=lambda: result.append(self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="op-2",
            capability="write", arguments={"resource": "x"},
        )))
        contender.start()
        feature.release.set()
        thread.join(5)
        contender.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(contender.is_alive())
        self.assertEqual([Outcome.APPLIED, Outcome.APPLIED],
                         sorted(item.outcome for item in result))
        self.assertEqual(2, feature.calls)

    def test_same_work_running_claim_is_not_an_execution_gate(self):
        feature = BlockingFeature()
        self.replace_feature(feature)
        results = []

        def first_writer():
            results.append(self.bct.operations.run(
                principal=self.owner, work_id="work-1", operation_id="running-owner",
                capability="write", arguments={"resource": "shared"},
            ))

        thread = threading.Thread(target=first_writer)
        thread.start()
        self.assertTrue(feature.started.wait(5))
        contender = threading.Thread(target=lambda: results.append(self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="blocked-contender",
            capability="write", arguments={"resource": "shared"},
        )))
        contender.start()
        feature.release.set()
        thread.join(5)
        contender.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(contender.is_alive())
        self.assertEqual(2, feature.calls)
        self.assertEqual([Outcome.APPLIED, Outcome.APPLIED],
                         sorted(item.outcome for item in results))
        self.assertEqual(Outcome.APPLIED, self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="after-release",
            capability="write", arguments={"resource": "shared"},
        ).outcome)

    def test_terminal_unknown_retirement_keeps_original_receipt(self):
        feature = UnknownFeature()
        self.replace_feature(feature)
        self.bct.operations.run(principal=self.owner, work_id="work-1",
                                operation_id="unknown-owner", capability="write",
                                arguments={"resource": "unknown-resource"})
        result = self.bct.operations.run(principal=self.owner, work_id="work-1",
                                         operation_id="successor", capability="write",
                                         arguments={"resource": "unknown-resource"})
        self.assertEqual(Outcome.UNKNOWN, result.outcome)
        original = self.bct.store.get_operation_for(
            operation_id="unknown-owner", work_id="work-1",
            principal_id=self.owner.principal_id,
        )
        self.assertEqual(Outcome.UNKNOWN, original.outcome)
        self.assertEqual(2, feature.calls)
    def test_foreign_running_claim_does_not_block_independent_work(self):
        feature = BlockingFeature()
        self.replace_feature(feature)
        self.bct.create_work(work_id="other-work", request_summary="other",
                             roots=[str(self.root)], actions=["write"], principal=self.other)
        t = threading.Thread(target=lambda: self.bct.operations.run(
            principal=self.owner, work_id="work-1", operation_id="secret-owner",
            capability="write", arguments={"resource": "secret-resource"},
        ))
        t.start()
        self.assertTrue(feature.started.wait(5))
        contender_results = []
        contender = threading.Thread(target=lambda: contender_results.append(
            self.bct.operations.run(principal=self.other, work_id="other-work",
                                    operation_id="foreign-contender", capability="write",
                                    arguments={"resource": "secret-resource"})
        ))
        contender.start()
        feature.release.set()
        t.join(5)
        contender.join(5)
        self.assertFalse(t.is_alive())
        self.assertFalse(contender.is_alive())
        self.assertEqual([Outcome.APPLIED], [item.outcome for item in contender_results])
        self.assertEqual(2, feature.calls)

    def test_finished_foreign_unknown_releases_only_exact_resource_claim(self):
        self.replace_feature(UnknownFeature())
        self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="old-unknown",
                                capability="write", arguments={"resource": "shared"})
        self.bct.create_work(work_id="other-work", request_summary="other",
                             roots=[str(self.root)], actions=["write"], principal=self.other)
        next_result = self.bct.operations.run(principal=self.other, work_id="other-work",
                                              operation_id="fresh-work", capability="write",
                                              arguments={"resource": "shared"})
        self.assertEqual(Outcome.UNKNOWN, next_result.outcome)
        old = self.bct.store.get_operation_for(operation_id="old-unknown", work_id="work-1",
                                                principal_id=self.owner.principal_id)
        self.assertEqual(Outcome.UNKNOWN, old.outcome)
    def test_node_properties_and_connection_are_independent_of_work(self):
        node = self.bct.identity.create_node(node_id="node-1", name="EXEC1", role="EXEC", group="A")
        connection = self.bct.identity.replace_connection(
            connection_id="browser-1", node_id="node-1", kind="browser",
            instance="tab-1", endpoint="conversation-1", expected_generation=None,
        )
        updated = self.bct.identity.update_node(
            node_id="node-1", expected_revision=node["revision"],
            name="Builder", role="REVIEW", group="B",
        )
        replaced = self.bct.identity.replace_connection(
            connection_id="browser-1", node_id="node-1", kind="browser",
            instance="tab-2", endpoint="conversation-2",
            expected_generation=connection["generation"],
        )
        work = self.bct.store.get_work("work-1")
        self.assertEqual("owner", work.owner_principal_id)
        self.assertEqual("Builder", updated["name"])
        self.assertEqual(2, replaced["generation"])
        with self.assertRaises(ConflictError):
            self.bct.identity.replace_connection(
                connection_id="browser-1", node_id="node-1", kind="browser",
                instance="tab-3", endpoint="conversation-3", expected_generation=1,
            )

    def test_handoff_retires_finished_unknown_without_losing_receipt(self):
        self.replace_feature(UnknownFeature())
        self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-1",
                                capability="write", arguments={"resource": "x"})
        handed = self.bct.identity.handoff_work(work_id="work-1", old_principal_id="owner",
                                                new_principal_id="other", expected_epoch=1)
        self.assertEqual("other", handed.owner_principal_id)
        self.assertEqual(2, handed.assignment_epoch)
        db = self.bct.store._connect()
        try:
            row = db.execute("SELECT unresolved FROM resource_claims "
                             "WHERE operation_id='op-1'").fetchone()
        finally:
            db.close()
        self.assertIsNotNone(row)
        self.assertEqual(1, row[0])
    def test_handoff_after_terminal_released_operation(self):
        self.replace_feature(CountingFeature())
        self.bct.operations.run(principal=self.owner, work_id="work-1", operation_id="op-1",
                                capability="write", arguments={"resource": "x"})
        handed = self.bct.identity.handoff_work(work_id="work-1", old_principal_id="owner",
                                                new_principal_id="other", expected_epoch=1)
        self.assertEqual("other", handed.owner_principal_id)
        self.assertEqual(2, handed.assignment_epoch)
        prior = self.bct.store.get_operation_for(operation_id="op-1", work_id="work-1",
                                                  principal_id="other")
        self.assertEqual(Outcome.APPLIED, prior.outcome)


if __name__ == "__main__":
    unittest.main()
