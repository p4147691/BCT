"""No-live protected RCC extension installer and BCT deploy route acceptance."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bct import rcc_protected_install as ri
from bct.core.models import PreconditionError, Principal, Work
from bct.features.deploy import DeployFeature, DeploymentProfiles
from bct.service import BCT


def _aggregate(files: list[dict]) -> str:
    return ri._aggregate(files)


class ProtectedRccRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.live = self.base / "chrome" / "extension"
        self.source = self.base / "candidate"
        self.reference = self.base / "rollback-source"
        self.journal = self.base / "journal"
        self.policy_manifest = self.base / "release.json"
        self.pub = b"safe-rcc-test-public-key-n73"
        alphabet = "abcdefghijklmnop"
        self.extension_id = "".join(alphabet[n] for b in hashlib.sha256(self.pub).digest()[:16]
                          for n in (b >> 4, b & 15))
        manifest = lambda ver: {
            "manifest_version": 3, "name": "BCT RCC",
            "version": ver, "key": base64.b64encode(self.pub).decode("ascii")
        }
        self.live.mkdir(parents=True)
        self.source.mkdir(parents=True)
        for folder,version in ((self.live,"1.0.59"),(self.source,"1.0.60")):
            (folder/"manifest.json").write_text(json.dumps(manifest(version)), encoding="utf-8")
            for n in range(56):
                (folder/f"f{n:02d}.txt").write_text(f"{n}:{version}",encoding="utf-8")
        (self.source/"domain").mkdir()
        (self.source/"domain"/"node_favicon_notify_service.js").write_text("pass",encoding="utf-8")
        shutil.copytree(self.live,self.reference)
        self.release = {
            "rollbackBaseline": self._inv(self.live),
            "candidateInventory": self._inv(self.source)
        }
        self.policy_manifest.write_text(json.dumps(self.release),encoding="utf-8")
        self.prev_id=ri.EXTENSION_ID
        ri.EXTENSION_ID=self.extension_id
        self.addCleanup(lambda: setattr(ri,"EXTENSION_ID",self.prev_id))

    @staticmethod
    def _inv(folder):
        files=ri._inventory(folder)
        return {"fileCount":len(files),"files":files,"aggregateSha256":_aggregate(files)}

    def inspect(self, op="N73-TEST-01"):
        return ri.inspect(op,live=self.live,candidate=self.source,
                          backup_source=self.reference,
                          manifest_file=self.policy_manifest,journal_root=self.journal)

    def install(self, plan, approve=lambda _:True):
        return ri.install(plan,authorization=approve,live=self.live,
                          candidate=self.source,backup_source=self.reference,
                          manifest_file=self.policy_manifest,journal_root=self.journal)

    def rollback(self, op,approve=lambda _:True):
        return ri.rollback(op,authorization=approve,live=self.live,
                           manifest_file=self.policy_manifest,journal_root=self.journal)

    def test_solo_source_release_is_pinned_for_the_same_id_install_lifecycle(self):
        digest = "031ef5c65a808e0a15ff8e687c88e96d31d9fbd3c2f7092044e0fc9a35084655"
        operations = ("inspect", "install", "rollback", "verify-installed")
        routes = [DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest)
                  for action in operations]
        for route in routes:
            self.assertEqual(route, routes[0])
            self.assertEqual(route["pinned_manifest_sha256"], digest)
            self.assertEqual(route["live"], ri.EXACT_INSTALLED)
            self.assertEqual(route["candidate_version"], "1.0.70")
            self.assertEqual(route["installed_version"], "1.0.70")
            self.assertIn("RCC_SOLO_SOURCE_IDENTITY_20261201", str(route["manifest_file"]))
            self.assertNotEqual(route["journal_root"], ri.COMPOSER_REBIND_JOURNAL)
        other = DeployFeature._rcc_route_config("rcc-install-composer-rebind", "0" * 64)
        self.assertNotEqual(other["pinned_manifest_sha256"], "0" * 64)
        self.assertNotEqual(other["manifest_file"], routes[0]["manifest_file"])

    def test_nested_user_release_keeps_its_own_manifest_and_journal(self):
        digest = "75a4b5608df1dcbc2a023d8d342e2ad0d1bf8965ffbc729978a5ff98dd42eb80"
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["live"], ri.EXACT_INSTALLED)
        self.assertEqual((route["installed_version"], route["candidate_version"]), ("1.0.70", "1.0.70"))
        self.assertIn("RCC_NESTED_USER_SOURCE_20261201", str(route["manifest_file"]))
        previous = DeployFeature._rcc_route_config("rcc-install-composer-rebind",
            "031ef5c65a808e0a15ff8e687c88e96d31d9fbd3c2f7092044e0fc9a35084655")
        self.assertNotEqual(previous["journal_root"], route["journal_root"])
        self.assertNotEqual(previous["manifest_file"], route["manifest_file"])

    def test_first_submit_candidate_keeps_distinct_pinned_manifest_and_journal(self):
        digest = "73f3a0baba36888bd5ac9f229fcddc0a53ae44348d5aabd8f2bfd46224bf4a59"
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["live"], ri.EXACT_INSTALLED)
        self.assertIn("RCC_SOLO_FIRST_SUBMIT_20261201", str(route["manifest_file"]))
        prior = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind",
            "75a4b5608df1dcbc2a023d8d342e2ad0d1bf8965ffbc729978a5ff98dd42eb80")
        self.assertNotEqual(route["journal_root"], prior["journal_root"])

    def test_native_composer_candidate_preserves_first_submit_rollback(self):
        digest = "cfbaa2d6a52d1d4496dbf05d6bd360efbcf7a6cc42a0303d1749e50d130965f0"
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        previous = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", "73f3a0baba36888bd5ac9f229fcddc0a53ae44348d5aabd8f2bfd46224bf4a59")
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["live"], previous["live"])
        self.assertEqual(route["backup_source"].parent.name, "RCC_SOLO_NATIVE_COMPOSER_497")
        self.assertNotEqual(route["journal_root"], previous["journal_root"])
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)

    def test_provisional_candidate_uses_exact_rollback_and_private_journal(self):
        digest = "62148b1f7f19011623d94a8177c153e967d8e9f7732904f58d26b6e975875735"
        previous = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind",
            "cfbaa2d6a52d1d4496dbf05d6bd360efbcf7a6cc42a0303d1749e50d130965f0")
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["backup_source"].parent.name, "RCC_SOLO_PROVISIONAL_498")
        self.assertEqual(route["live"], previous["live"])
        self.assertNotEqual(route["journal_root"], previous["journal_root"])
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)

    def test_replacement_candidate_has_an_independent_rollback_journal(self):
        digest = "02923a39c6eb9f658723abc379315dea2d99d715114816f86786143b05102490"
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["backup_source"].parent.name, "RCC_SOLO_REPLACEMENT_499")
        self.assertEqual(route["journal_root"].name, "rcc-guarded-install-solo-replacement-499")
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)

    def test_origin_candidate_routes_to_verified_stage_and_separate_journal(self):
        digest = "654fbc2da0c96ca95291b6b847b1a1fb8e8872f4d8d6bf912b89e6c66eb63dbb"
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["backup_source"].parent.name, "RCC_SOLO_ORIGIN_501")
        self.assertEqual(route["journal_root"].name, "rcc-guarded-install-solo-origin-501")
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)

    def test_terminal_candidate_routes_to_verified_stage_and_separate_journal(self):
        digest = "899f3c7de69d4342fdf788f0f3b7e6ffa39a4ea30272b4c11045b43ae429d0cd"
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["backup_source"].parent.name, "RCC_SOLO_TERMINAL_502")
        self.assertEqual(route["journal_root"].name, "rcc-guarded-install-solo-terminal-502")
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)

    def test_joint_solo_release_pins_all_actions_to_the_same_transition(self):
        digest = "b2dad396f0c0a7323447ff72bfc40110ff07ef8cbd2a08eb1b6e76b671c3cc06"
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind", digest)
        self.assertEqual(route["pinned_manifest_sha256"], digest)
        self.assertEqual(route["manifest_file"].parent.name, "RCC_SOLO_JOINT_D06D3390")
        self.assertEqual(route["journal_root"].name, "rcc-guarded-install-solo-joint-d06d3390")
        for action in ("install", "verify-installed", "rollback"):
            self.assertEqual(DeployFeature._rcc_route_config(f"rcc-{action}-composer-rebind", digest), route)
        other = DeployFeature._rcc_route_config("rcc-install-composer-rebind", "0" * 64)
        self.assertNotEqual(other["pinned_manifest_sha256"], digest)
        self.assertNotEqual(other["journal_root"], route["journal_root"])

    def test_pr388_versioned_61_candidate_and_legacy_route_remain_separate(self):
        old_route = DeployFeature._rcc_route_config("rcc-inspect")
        new_route = DeployFeature._rcc_route_config("rcc-inspect-pr388")
        self.assertEqual(old_route["candidate_version"], "1.0.60")
        self.assertEqual(new_route["candidate_version"], "1.0.61")
        self.assertEqual(new_route["manifest_file"], ri.PR388_MANIFEST)
        self.assertEqual(new_route["candidate"], ri.PR388_STAGE)
        self.assertNotEqual(old_route["journal_root"], new_route["journal_root"])
        manifest_path = self.source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["version"] = "1.0.61"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.release["candidateInventory"] = self._inv(self.source)
        self.policy_manifest.write_text(json.dumps(self.release), encoding="utf-8")
        with self.assertRaisesRegex(PreconditionError, "RCC_INSTALL_CANDIDATE_IDENTITY_MISMATCH"):
            self.inspect()
        plan = ri.inspect("N73-TEST-PR388",
            live=self.live, candidate=self.source, backup_source=self.reference,
            manifest_file=self.policy_manifest, journal_root=self.journal,
            candidate_version="1.0.61")
        self.assertEqual(plan["candidate_files"], 58)
        self.assertFalse(self.journal.exists())

    def test_semantic_turn_route_is_exact_63_and_separate(self):
        route = DeployFeature._rcc_route_config("rcc-inspect-semantic-turn")
        self.assertEqual(route["candidate_version"], "1.0.63")
        self.assertEqual(route["installed_version"], "1.0.63")
        self.assertEqual(route["manifest_file"], ri.SEMANTIC_TURN_MANIFEST)
        self.assertEqual(route["candidate"], ri.SEMANTIC_TURN_STAGE)
        self.assertEqual(route["backup_source"], ri.SEMANTIC_TURN_ROLLBACK)
        self.assertEqual(route["journal_root"], ri.SEMANTIC_TURN_JOURNAL)
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.SEMANTIC_TURN_MANIFEST_SHA256,
        )

    def test_submit_activation_fence_route_is_exact_63_and_separate(self):
        route = DeployFeature._rcc_route_config(
            "rcc-inspect-submit-activation-fence"
        )
        self.assertEqual(route["candidate_version"], "1.0.63")
        self.assertEqual(route["installed_version"], "1.0.63")
        self.assertEqual(
            route["manifest_file"], ri.SUBMIT_ACTIVATION_FENCE_MANIFEST
        )
        self.assertEqual(
            route["candidate"], ri.SUBMIT_ACTIVATION_FENCE_STAGE
        )
        self.assertEqual(
            route["backup_source"], ri.SUBMIT_ACTIVATION_FENCE_ROLLBACK
        )
        self.assertEqual(
            route["journal_root"], ri.SUBMIT_ACTIVATION_FENCE_JOURNAL
        )
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.SUBMIT_ACTIVATION_FENCE_MANIFEST_SHA256,
        )

    def test_rendered_prompt_provenance_route_is_exact_63_and_separate(self):
        route = DeployFeature._rcc_route_config(
            "rcc-inspect-rendered-prompt-provenance"
        )
        self.assertEqual(route["candidate_version"], "1.0.63")
        self.assertEqual(route["installed_version"], "1.0.63")
        self.assertEqual(
            route["manifest_file"], ri.RENDERED_PROMPT_PROVENANCE_MANIFEST
        )
        self.assertEqual(
            route["candidate"], ri.RENDERED_PROMPT_PROVENANCE_STAGE
        )
        self.assertEqual(
            route["backup_source"], ri.RENDERED_PROMPT_PROVENANCE_ROLLBACK
        )
        self.assertEqual(
            route["journal_root"], ri.RENDERED_PROMPT_PROVENANCE_JOURNAL
        )
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.RENDERED_PROMPT_PROVENANCE_MANIFEST_SHA256,
        )

    def test_rendered_markdown_identity_route_upgrades_exact_63_to_64(self):
        route = DeployFeature._rcc_route_config(
            "rcc-inspect-rendered-markdown-identity"
        )
        self.assertEqual(route["candidate_version"], "1.0.64")
        self.assertEqual(route["installed_version"], "1.0.63")
        self.assertEqual(
            route["manifest_file"], ri.RENDERED_MARKDOWN_IDENTITY_MANIFEST
        )
        self.assertEqual(
            route["candidate"], ri.RENDERED_MARKDOWN_IDENTITY_STAGE
        )
        self.assertEqual(
            route["backup_source"], ri.RENDERED_MARKDOWN_IDENTITY_ROLLBACK
        )
        self.assertEqual(
            route["journal_root"], ri.RENDERED_MARKDOWN_IDENTITY_JOURNAL
        )
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.RENDERED_MARKDOWN_IDENTITY_MANIFEST_SHA256,
        )

    def test_rename_resilience_route_upgrades_exact_64_to_65(self):
        route = DeployFeature._rcc_route_config("rcc-inspect-rename-resilience")
        self.assertEqual(route["candidate_version"], "1.0.65")
        self.assertEqual(route["installed_version"], "1.0.64")
        self.assertEqual(route["manifest_file"], ri.RENAME_RESILIENCE_MANIFEST)
        self.assertEqual(route["candidate"], ri.RENAME_RESILIENCE_STAGE)
        self.assertEqual(route["backup_source"], ri.RENAME_RESILIENCE_ROLLBACK)
        self.assertEqual(route["journal_root"], ri.RENAME_RESILIENCE_JOURNAL)
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.RENAME_RESILIENCE_MANIFEST_SHA256,
        )

    def test_command_namespace_route_upgrades_exact_65_to_66(self):
        route = DeployFeature._rcc_route_config("rcc-inspect-command-namespace")
        self.assertEqual(route["candidate_version"], "1.0.66")
        self.assertEqual(route["installed_version"], "1.0.65")
        self.assertEqual(route["manifest_file"], ri.COMMAND_NAMESPACE_MANIFEST)
        self.assertEqual(route["candidate"], ri.COMMAND_NAMESPACE_STAGE)
        self.assertEqual(route["backup_source"], ri.COMMAND_NAMESPACE_ROLLBACK)
        self.assertEqual(route["journal_root"], ri.COMMAND_NAMESPACE_JOURNAL)
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.COMMAND_NAMESPACE_MANIFEST_SHA256,
        )

    def test_canonical_wire_route_upgrades_exact_66_to_67(self):
        route = DeployFeature._rcc_route_config("rcc-inspect-canonical-wire")
        self.assertEqual(route["candidate_version"], "1.0.67")
        self.assertEqual(route["installed_version"], "1.0.66")
        self.assertEqual(route["manifest_file"], ri.CANONICAL_WIRE_MANIFEST)
        self.assertEqual(route["candidate"], ri.CANONICAL_WIRE_STAGE)
        self.assertEqual(route["backup_source"], ri.CANONICAL_WIRE_ROLLBACK)
        self.assertEqual(route["journal_root"], ri.CANONICAL_WIRE_JOURNAL)
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.CANONICAL_WIRE_MANIFEST_SHA256,
        )

    def test_dot_title_rename_row_target_updates_exact_69_to_69(self):
        route = DeployFeature._rcc_route_config("rcc-inspect-dot-title-rename")
        self.assertEqual(route["candidate_version"], "1.0.69")
        self.assertEqual(route["installed_version"], "1.0.69")
        self.assertEqual(
            ri.DOT_TITLE_RENAME_ROOT,
            Path(r"D:\BCT\data\RCC_DOT_CUSTOM_NAME_V17_20261109"),
        )
        self.assertEqual(
            ri.DOT_TITLE_RENAME_STAGE.name,
            "candidate_1_0_69_custom_name_v17",
        )
        self.assertEqual(
            ri.DOT_TITLE_RENAME_ROLLBACK.name,
            "rollback_installed_1_0_69_custom_name_v16",
        )
        self.assertEqual(
            ri.DOT_TITLE_RENAME_MANIFEST_SHA256,
            "e109f28ae01fbdaa5bd24a824725929bcffcda659e702523f5db71d0220c62d7",
        )
        self.assertEqual(
            ri.DOT_TITLE_RENAME_JOURNAL.name,
            "rcc-guarded-install-dot-custom-name-v17",
        )
        self.assertEqual(route["manifest_file"], ri.DOT_TITLE_RENAME_MANIFEST)
        self.assertEqual(route["candidate"], ri.DOT_TITLE_RENAME_STAGE)
        self.assertEqual(route["backup_source"], ri.DOT_TITLE_RENAME_ROLLBACK)
        self.assertEqual(route["journal_root"], ri.DOT_TITLE_RENAME_JOURNAL)
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.DOT_TITLE_RENAME_MANIFEST_SHA256,
        )

    def test_composer_rebind_route_upgrades_exact_69_to_70(self):
        route = DeployFeature._rcc_route_config("rcc-inspect-composer-rebind")
        self.assertEqual(route["candidate_version"], "1.0.70")
        self.assertEqual(route["installed_version"], "1.0.69")
        self.assertEqual(
            ri.COMPOSER_REBIND_ROOT,
            Path(r"D:\BCT\data\RCC_COMPOSER_REBIND_20261110"),
        )
        self.assertEqual(route["manifest_file"], ri.COMPOSER_REBIND_MANIFEST)
        self.assertEqual(route["candidate"], ri.COMPOSER_REBIND_STAGE)
        self.assertEqual(route["backup_source"], ri.COMPOSER_REBIND_ROLLBACK)
        self.assertEqual(route["journal_root"], ri.COMPOSER_REBIND_JOURNAL)
        self.assertEqual(
            route["pinned_manifest_sha256"],
            ri.COMPOSER_REBIND_MANIFEST_SHA256,
        )

    def test_composer_rebind_keeps_the_original_pin_and_accepts_exact_visible_editor_pin(self):
        for action in ("inspect", "install", "verify-installed", "rollback"):
            operation = f"rcc-{action}-composer-rebind"
            original = DeployFeature._rcc_route_config(operation, ri.COMPOSER_REBIND_MANIFEST_SHA256)
            visible = DeployFeature._rcc_route_config(operation, ri.VISIBLE_EDITOR_MANIFEST_SHA256)
            self.assertEqual(original["manifest_file"], ri.COMPOSER_REBIND_MANIFEST)
            self.assertEqual(visible["manifest_file"].parent, ri.VISIBLE_EDITOR_ROOT)
            self.assertEqual(visible["journal_root"], ri.VISIBLE_EDITOR_JOURNAL)
            self.assertEqual((visible["installed_version"], visible["candidate_version"]), ("1.0.70", "1.0.70"))
            self.assertEqual(DeployFeature._rcc_route_config(operation, "0" * 64), original)

    def test_protected_inspect_accepts_composer_rebind_69_to_70(self):
        for folder in (self.live, self.reference):
            (folder / "f56.txt").write_text("56:1.0.69", encoding="utf-8")
        for folder, version in (
            (self.live, "1.0.69"),
            (self.reference, "1.0.69"),
            (self.source, "1.0.70"),
        ):
            manifest_path = folder / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["version"] = version
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.release = {
            "rollbackBaseline": self._inv(self.live),
            "candidateInventory": self._inv(self.source),
        }
        self.policy_manifest.write_text(json.dumps(self.release), encoding="utf-8")
        plan = ri.inspect(
            "N73-TEST-COMPOSER-REBIND",
            live=self.live,
            candidate=self.source,
            backup_source=self.reference,
            manifest_file=self.policy_manifest,
            journal_root=self.journal,
            candidate_version="1.0.70",
            installed_version="1.0.69",
        )
        self.assertEqual(plan["installed_files"], 58)
        self.assertEqual(plan["candidate_files"], 58)
        self.assertFalse(self.journal.exists())

    def test_protected_plan_accepts_canonical_wire_candidate_67(self):
        identities = {
            self.live: (self.extension_id, "1.0.66"),
            self.source: (self.extension_id, "1.0.67"),
            self.reference: (self.extension_id, "1.0.66"),
        }
        with patch.object(ri, "_identity", side_effect=lambda path: identities[path]), \
                patch.object(ri, "_exact"):
            plan = ri._plan(
                "N73-TEST-CANONICAL-WIRE",
                live=self.live,
                candidate=self.source,
                backup_source=self.reference,
                manifest_file=self.policy_manifest,
                journal=self.journal / "N73-TEST-CANONICAL-WIRE.json",
                candidate_version="1.0.67",
                installed_version="1.0.66",
            )
        self.assertEqual(plan["candidate_files"], 58)

    def test_protected_plan_accepts_dot_title_rename_candidate_69(self):
        identities = {
            self.live: (self.extension_id, "1.0.69"),
            self.source: (self.extension_id, "1.0.69"),
            self.reference: (self.extension_id, "1.0.69"),
        }
        with patch.object(ri, "_identity", side_effect=lambda path: identities[path]), \
                patch.object(ri, "_exact"):
            plan = ri._plan(
                "N73-TEST-DOT-TITLE-RENAME",
                live=self.live,
                candidate=self.source,
                backup_source=self.reference,
                manifest_file=self.policy_manifest,
                journal=self.journal / "N73-TEST-DOT-TITLE-RENAME.json",
                candidate_version="1.0.69",
                installed_version="1.0.69",
            )
        self.assertEqual(plan["candidate_files"], 58)

    def test_protected_plan_accepts_command_namespace_candidate_66(self):
        identities = {
            self.live: (self.extension_id, "1.0.65"),
            self.source: (self.extension_id, "1.0.66"),
            self.reference: (self.extension_id, "1.0.65"),
        }
        with patch.object(ri, "_identity", side_effect=lambda path: identities[path]), \
                patch.object(ri, "_exact"):
            plan = ri._plan(
                "N73-TEST-COMMAND-NAMESPACE",
                live=self.live,
                candidate=self.source,
                backup_source=self.reference,
                manifest_file=self.policy_manifest,
                journal=self.journal / "N73-TEST-COMMAND-NAMESPACE.json",
                candidate_version="1.0.66",
                installed_version="1.0.65",
            )
        self.assertEqual(plan["candidate_files"], 58)

    def test_protected_plan_accepts_rename_resilience_candidate_65(self):
        identities = {
            self.live: (self.extension_id, "1.0.64"),
            self.source: (self.extension_id, "1.0.65"),
            self.reference: (self.extension_id, "1.0.64"),
        }
        with patch.object(ri, "_identity", side_effect=lambda path: identities[path]), \
                patch.object(ri, "_exact"):
            plan = ri._plan(
                "N73-TEST-RC43",
                live=self.live,
                candidate=self.source,
                backup_source=self.reference,
                manifest_file=self.policy_manifest,
                journal=self.journal / "N73-TEST-RC43.json",
                candidate_version="1.0.65",
                installed_version="1.0.64",
            )
        self.assertEqual(plan["candidate_files"], 58)

    def test_protected_plan_accepts_rendered_markdown_candidate_64(self):
        identities = {
            self.live: (self.extension_id, "1.0.63"),
            self.source: (self.extension_id, "1.0.64"),
            self.reference: (self.extension_id, "1.0.63"),
        }
        with patch.object(ri, "_identity", side_effect=lambda path: identities[path]), \
                patch.object(ri, "_exact"):
            plan = ri._plan(
                "N73-TEST-RC42",
                live=self.live,
                candidate=self.source,
                backup_source=self.reference,
                manifest_file=self.policy_manifest,
                journal=self.journal / "N73-TEST-RC42.json",
                candidate_version="1.0.64",
                installed_version="1.0.63",
            )
        self.assertEqual(plan["candidate_files"], 58)

    def test_01_exact_read_only_preflight_57_58_identity(self):
        plan=self.inspect()
        self.assertEqual((plan["installed_files"],plan["candidate_files"]),(57,58))
        self.assertEqual(plan["extension_id"],self.extension_id)
        self.assertFalse(self.journal.exists())

    def test_02_without_trusted_bct_authorization_installs_nothing(self):
        plan=self.inspect()
        with self.assertRaisesRegex(PreconditionError,"AUTHORIZATION_REQUIRED"):
            self.install(plan,approve=None)
        self.assertEqual(ri._inventory(self.live),self.release["rollbackBaseline"]["files"])

    def test_03_no_implicit_browser_reload_and_exact_stage_preservation(self):
        plan=self.inspect()
        result=self.install(plan)
        self.assertEqual(result["state"],"INSTALLED_AWAITING_RELOAD")
        self.assertFalse(result["reload_performed"])
        self.assertEqual(ri._inventory(self.live),self.release["candidateInventory"]["files"])
        self.assertEqual(ri._inventory(self.base/"chrome"/".rcc-previous-N73-TEST-01"),
                         self.release["rollbackBaseline"]["files"])
        self.assertEqual(ri._inventory(self.journal/"backup-N73-TEST-01"),
                         self.release["rollbackBaseline"]["files"])
        self.assertTrue((self.journal/"N73-TEST-01.json").is_file())

    def test_03b_post_install_candidate_verification_is_separate_and_read_only(self):
        self.install(self.inspect())
        result = ri.verify_installed(
            "N73-VERIFY-01", "N73-TEST-01", live=self.live,
            manifest_file=self.policy_manifest, journal_root=self.journal,
        )
        self.assertEqual("INSTALLED_CANDIDATE_VERIFIED", result["state"])
        self.assertTrue(result["read_only"])
        self.assertEqual(58, result["candidate_files"])
        self.assertFalse(result["reload_performed"])
        self.assertEqual(ri._inventory(self.live), self.release["candidateInventory"]["files"])

    def test_03c_post_install_candidate_verification_rejects_tamper(self):
        self.install(self.inspect())
        (self.live / "f01.txt").write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(PreconditionError, "PAYLOAD_DIGEST_MISMATCH"):
            ri.verify_installed(
                "N73-VERIFY-TAMPER", "N73-TEST-01", live=self.live,
                manifest_file=self.policy_manifest, journal_root=self.journal,
            )

    def test_04_exact_rollback_original_57_and_no_automatic_reload(self):
        self.install(self.inspect())
        result=self.rollback("N73-TEST-01")
        self.assertEqual(result["state"],"ROLLBACK_AWAITING_RELOAD")
        self.assertFalse(result["reload_performed"])
        self.assertEqual(ri._inventory(self.live),self.release["rollbackBaseline"]["files"])
        self.assertEqual(ri._inventory(self.base/"chrome"/".rcc-rejected-N73-TEST-01"),
                         self.release["candidateInventory"]["files"])

    def test_05_duplicate_install_and_rollback_fail_closed(self):
        plan=self.inspect()
        self.install(plan)
        with self.assertRaises(PreconditionError):
            self.install(plan)
        self.rollback("N73-TEST-01")
        with self.assertRaises(PreconditionError):
            self.rollback("N73-TEST-01")

    def test_06_modified_manifest_and_payload_deny_preflight(self):
        (self.source/"f01.txt").write_text("tampered",encoding="utf-8")
        with self.assertRaisesRegex(PreconditionError,"DIGEST_MISMATCH"):
            self.inspect()

    def test_07_wrong_extension_identity_denied(self):
        (self.source/"manifest.json").write_text(json.dumps({
            "manifest_version": 3,"version":"1.0.60",
            "key":base64.b64encode(b"other-key").decode()
        }),encoding="utf-8")
        with self.assertRaisesRegex(PreconditionError,"IDENTITY_MISMATCH"):
            self.inspect()

    def test_08_missing_target_or_ambiguous_install_journal_deny(self):
        plan=self.inspect()
        self.journal.mkdir()
        (self.journal/"another-operation.json").write_text("{}",encoding="utf-8")
        with self.assertRaisesRegex(PreconditionError,"PREVIOUS_STATE"):
            self.install(plan)

    def test_09_interrupted_two_rename_transition_is_unknown_and_not_replayed(self):
        plan=self.inspect()
        original_rename=ri.os.rename
        count=0
        def interrupted(src,dst):
            nonlocal count
            count+=1
            if count==2: raise OSError("interrupted")
            return original_rename(src,dst)
        with patch.object(ri.os,"rename",side_effect=interrupted):
            with self.assertRaisesRegex(Exception,"RECONCILIATION"):
                self.install(plan)
        state=json.loads((self.journal/"N73-TEST-01.json").read_text(encoding="utf-8"))
        self.assertEqual(state["state"],"ORIGINAL_QUARANTINED")
        self.assertFalse(self.live.exists())
        self.assertTrue(Path(state["previous"]).exists())
        with self.assertRaises(PreconditionError):
            self.install(plan)

    def test_11_real_bct_deploy_operation_inspect_install_and_rollback(self):
        from bct.service import BCT
        from bct.core.models import Principal, Outcome
        from bct.features.deploy import DeployFeature
        policy=self.base / "bct.toml"
        policy.write_text(
            '[policy]\nnormal_actions=["deploy"]\napproval_actions=[]\n',
            encoding="utf-8",
        )
        bct=BCT(state_path=self.base/"bct-state.sqlite", policy_path=policy)
        principal=Principal("supervisor-test","isolated",frozenset({"deploy"}))
        bct.create_work(
            work_id="rcc-temp-protected", request_summary="No live effects",
            roots=[str(self.base)], actions=["deploy"], principal=principal,
        )
        head=subprocess.check_output(
            ["git","rev-parse","HEAD"],cwd=Path(__file__).resolve().parents[1],
            text=True,encoding="utf-8",
        ).strip()
        params={
            "expected_source_head":head,
            "expected_installed_aggregate":self.release["rollbackBaseline"]["aggregateSha256"],
            "expected_candidate_aggregate":self.release["candidateInventory"]["aggregateSha256"],
            "expected_manifest_sha256":ri._sha(self.policy_manifest.read_bytes()),
            "instance_id":"b"*32,
        }
        def effect(op_id,operation,original=None):
            args={"operation":operation,**params}
            if original:
                args["install_operation_id"]=original
            return bct.operations.run(
                principal=principal,work_id="rcc-temp-protected",
                operation_id=op_id,capability="deploy",arguments=args,
            )
        with patch.object(ri,"EXACT_INSTALLED",self.live),\
             patch.object(ri,"EXACT_STAGE",self.source),\
             patch.object(ri,"EXACT_ROLLBACK",self.reference),\
             patch.object(ri,"EXACT_MANIFEST",self.policy_manifest),\
             patch.object(ri,"EXACT_JOURNAL",self.journal),\
             patch.object(DeployFeature,"RCC_SOURCE_ROOT",Path(__file__).resolve().parents[1]):
            inspected=effect("rcc-inspect-1","rcc-inspect")
            self.assertEqual(inspected.outcome,Outcome.APPLIED,inspected.as_dict())
            self.assertFalse(self.journal.exists())
            installed=effect("rcc-install-1","rcc-install")
            self.assertEqual(installed.outcome,Outcome.APPLIED)
            self.assertEqual(ri._inventory(self.live),self.release["candidateInventory"]["files"])
            self.assertTrue(installed.evidence["effect"]=="FILES_INSTALLED_PENDING_RELOAD")
            self.assertEqual(installed.evidence["reload"],"NOT_PERFORMED")
            self.assertTrue(effect("rcc-install-1","rcc-install").duplicate)
            verified=effect("rcc-verify-1","rcc-verify-installed","rcc-install-1")
            self.assertEqual(verified.outcome,Outcome.APPLIED)
            self.assertTrue(verified.evidence["installed_candidate_verified"])
            self.assertEqual(
                verified.output["candidate_aggregate"],
                self.release["candidateInventory"]["aggregateSha256"],
            )
            restored=effect("rcc-rollback-1","rcc-rollback","rcc-install-1")
            self.assertEqual(restored.outcome,Outcome.APPLIED)
            self.assertEqual(ri._inventory(self.live),self.release["rollbackBaseline"]["files"])
            self.assertEqual(restored.evidence["reload"],"NOT_PERFORMED")

    def test_10_work_root_and_strict_argument_protection(self):
        work=Work("w","prepare",(str(self.base),),frozenset({"deploy"}),"trusted")
        with patch.object(ri,"EXACT_INSTALLED",self.live),\
             patch.object(ri,"EXACT_MANIFEST",self.policy_manifest):
            args={
                "operation":"rcc-inspect","expected_source_head":"a"*40,
                "expected_installed_aggregate":self.release["rollbackBaseline"]["aggregateSha256"],
                "expected_candidate_aggregate":self.release["candidateInventory"]["aggregateSha256"],
                "expected_manifest_sha256":ri._sha(self.policy_manifest.read_bytes()),
                "instance_id":"b"*32
            }
            prepared=DeployFeature._prepare_rcc(work,"rcc-inspect",args)
            self.assertEqual(prepared.capability,"deploy")
            self.assertEqual(prepared.arguments["operation"],"rcc-inspect")
            with self.assertRaises(PreconditionError):
                DeployFeature._prepare_rcc(
                    work,"rcc-inspect",{**args,"unapproved_path":"D:/somewhere"}
                )
            with self.assertRaises(PreconditionError):
                DeployFeature._prepare_rcc(
                    Work("wrong","wrong",(str(self.base/"else"),),
                         frozenset({"deploy"}),"trusted"),
                    "rcc-inspect",args,
                )


if __name__ == "__main__":
    unittest.main()
