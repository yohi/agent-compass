import json
import importlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

try:
    changelog = importlib.import_module("knowledge_changelog")
    check_portal = importlib.import_module("check_portal")
except ModuleNotFoundError:
    changelog = None
    check_portal = None


def practice(ident, *, status="recommended", text=None):
    return {
        "id": ident,
        "target": "common",
        "category": "workflow",
        "status": status,
        "en": text or "Fixture guidance.",
        "ja": "合成ガイダンス。",
        "evidence": ["fixture-source"],
        "scope": "Synthetic local history only.",
        "local_eval": "not_verified",
        "reviewed": "2026-12-01",
    }


def _can_verify_repository_history(repository, head):
    shallow = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "--is-shallow-repository"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if shallow != "false":
        return False
    commits = subprocess.run(
        ["git", "-C", str(repository), "rev-list", "--first-parent", head],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    return set(changelog.VERIFIED_PR_MERGES) <= set(commits)


class GitFixture:
    def __init__(self, parent):
        self.path = Path(parent) / "repo"
        self.path.mkdir()
        self.git("init", "-q")
        self.git("checkout", "-q", "-b", "main")
        self.git("config", "user.name", "History Fixture")
        self.git("config", "user.email", "history@example.invalid")

    def git(self, *args, date="2026-12-01T12:00:00+00:00", env_overrides=None):
        env = dict(os.environ)
        env.update({
            "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_DATE": date,
        })
        env.update(env_overrides or {})
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()

    def write_json(self, relative, value):
        path = self.path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def commit(self, message, *, date="2026-12-01T12:00:00+00:00"):
        self.git("add", "-A", date=date)
        self.git("commit", "-q", "-m", message, date=date)
        return self.head()

    def head(self):
        return self.git("rev-parse", "HEAD")

    def baseline(self, *, selection=False):
        self.write_json("registry/practices.json", [practice("BP-000")])
        self.write_json("registry/sources.json", [{
            "id": "fixture-source",
            "publisher": "Fixture",
            "url": "https://fixture.example/source",
            "target": "common",
            "kind": "official",
            "checked": "2026-12-01",
            "format": "html",
        }])
        self.write_json("registry/targets.json", [{
            "id": "common",
            "kind": "common",
            "name": "Shared guidance",
        }])
        self.write_json("registry/generation.json", {
            "schema_version": 1,
            "harnesses": {},
            "frameworks": [],
            "placements": [],
        })
        if selection:
            self.write_json("registry/model-selection.json", {
                "schema_version": 2,
                "sources": [{
                    "id": "selection-source",
                    "publisher": "Fixture",
                    "url": "https://fixture.example/model-selection",
                    "verification_state": "ACTIVE",
                    "inspected": "2026-12-01",
                }],
                "evidence": [{
                    "id": "MS-001",
                    "source": "selection-source",
                    "state": "ACTIVE",
                    "state_reason": None,
                }],
            })
        return self.commit("Initialize baseline inventory")


class KnowledgeChangelogTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(changelog, "knowledge_changelog module is required")

    def test_repository_history_guard_requires_verified_merge_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            head = repo.baseline()
            self.assertFalse(_can_verify_repository_history(repo.path, head))

    def test_root_inventory_is_baseline_and_first_parent_merge_counts_each_add_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            baseline = repo.baseline()
            repo.git("checkout", "-q", "-b", "feature/knowledge")
            added = [practice(f"BP-{index:03d}", text=f"Guidance {index}.")
                     for index in range(1, 23)]
            repo.write_json("registry/practices.json", [practice("BP-000"), *added])
            feature = repo.commit(
                "Add approved batch", date="2026-12-02T12:00:00+00:00",
            )
            repo.git("checkout", "-q", "main")
            repo.git(
                "merge", "--no-ff", "feature/knowledge",
                "-m", "Merge pull request #17 from yohi/feature/knowledge",
                date="2026-12-03T12:00:00+00:00",
                env_overrides={
                    "GIT_AUTHOR_NAME": "GitHub",
                    "GIT_AUTHOR_EMAIL": "noreply@github.com",
                    "GIT_COMMITTER_NAME": "GitHub",
                    "GIT_COMMITTER_EMAIL": "noreply@github.com",
                },
            )
            merge = repo.head()
            head = repo.head()

            result = changelog.history(repo.path, head)
            repeated = changelog.history(repo.path, head)

        self.assertEqual(result, repeated)
        self.assertTrue(result["history_complete"])
        self.assertEqual(result["latest_knowledge_update"], "2026-12-03T12:00:00Z")
        practice_additions = [
            entry for entry in result["entries"]
            if entry["record_type"] == "practice" and entry["change_type"] == "added"
        ]
        self.assertEqual(len(practice_additions), 22)
        self.assertEqual(result["counts"]["knowledge"], 22)
        self.assertNotIn("BP-000", {entry["record_id"] for entry in result["entries"]})
        self.assertEqual({entry["commit"] for entry in practice_additions}, {merge})
        self.assertTrue(all(
            {"record_type": "practice", "change_type": "added", "count": 22}
            in entry["commit_change_counts"]
            for entry in practice_additions
        ))
        self.assertEqual(
            result["latest_change_summary"]["en"],
            "22 practices added in the latest knowledge commit.",
        )
        self.assertNotIn(feature, {entry["commit"] for entry in result["entries"]})
        self.assertTrue(all(entry["pull_request"] is None
                            for entry in practice_additions))
        self.assertTrue(all(len(entry["id"]) == 64 for entry in practice_additions))
        self.assertTrue(all(entry["source_links"][0]["url"]
                            == "https://fixture.example/source"
                            for entry in practice_additions))
        self.assertNotEqual(baseline, merge)

    def test_pr_shaped_commit_subject_needs_github_merge_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            repo.git("checkout", "-q", "-b", "feature/fake-pr")
            repo.write_json("registry/practices.json", [
                practice("BP-000"), practice("BP-099"),
            ])
            repo.commit("Add practice", date="2026-12-02T12:00:00+00:00")
            repo.git("checkout", "-q", "main")
            repo.git(
                "merge", "--no-ff", "feature/fake-pr",
                "-m", "Merge pull request #99 from yohi/fake-pr",
                date="2026-12-03T12:00:00+00:00",
            )
            head = repo.head()

            result = changelog.history(repo.path, head)

        row = next(entry for entry in result["entries"]
                   if entry.get("record_id") == "BP-099")
        self.assertIsNone(row["pull_request"])

    def test_forged_github_merge_identity_does_not_create_pr_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            repo.git("checkout", "-q", "-b", "feature/fake-pr")
            repo.write_json("registry/practices.json", [
                practice("BP-000"), practice("BP-099"),
            ])
            repo.commit("Add practice", date="2026-12-02T12:00:00+00:00")
            repo.git("checkout", "-q", "main")
            repo.git(
                "merge", "--no-ff", "feature/fake-pr",
                "-m", "Merge pull request #99 from yohi/fake-pr",
                date="2026-12-03T12:00:00+00:00",
                env_overrides={
                    "GIT_AUTHOR_NAME": "GitHub",
                    "GIT_AUTHOR_EMAIL": "noreply@github.com",
                    "GIT_COMMITTER_NAME": "GitHub",
                    "GIT_COMMITTER_EMAIL": "noreply@github.com",
                },
            )

            result = changelog.history(repo.path, repo.head())

        row = next(entry for entry in result["entries"]
                   if entry.get("record_id") == "BP-099")
        self.assertIsNone(row["pull_request"])

    def test_available_first_parent_history_bootstraps_verified_pr_merges(self):
        repository = Path(__file__).resolve().parents[1]
        head = subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        if not _can_verify_repository_history(repository, head):
            self.skipTest("verified merge bootstrap integration requires complete history")

        result = changelog.history(repository, head)
        by_commit = {}
        for entry in result["entries"]:
            if entry["timeline"] == "knowledge":
                by_commit.setdefault(entry["commit"], []).append(entry)

        self.assertTrue(by_commit["fd9c0a407d83ac2021007ca839f088dfac799b67"])
        self.assertTrue(by_commit["2a34a53ca1a073d4bac07a1466474382ef5ed8c4"])
        self.assertEqual(
            {entry["pull_request"]["number"]
             for entry in by_commit["fd9c0a407d83ac2021007ca839f088dfac799b67"]},
            {4},
        )
        self.assertEqual(
            {entry["pull_request"]["number"]
             for entry in by_commit["2a34a53ca1a073d4bac07a1466474382ef5ed8c4"]},
            {17},
        )

    def test_superseded_status_labels_a_retirement(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            repo.write_json("registry/practices.json", [
                practice("BP-000"),
                practice("BP-001", text="Replacement guidance."),
            ])
            repo.commit("Add replacement practice", date="2026-12-02T12:00:00+00:00")
            repo.write_json("registry/practices.json", [
                practice("BP-000", status="superseded"),
                practice("BP-001", text="Replacement guidance."),
            ])
            repo.commit("Supersede the replaced practice", date="2026-12-03T12:00:00+00:00")
            head = repo.head()
            result = changelog.history(repo.path, head)

        typed = {
            (entry["record_type"], entry["change_type"], entry["record_id"])
            for entry in result["entries"]
        }
        # A superseded status is a retirement event, not a content update.
        self.assertNotIn(("practice", "updated", "BP-000"), typed)
        self.assertIn(("practice", "retired", "BP-000"), typed)

    def test_latest_change_summary_follows_first_parent_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            # The first change carries a forward-dated timestamp and two adds.
            repo.write_json("registry/practices.json", [
                practice("BP-000"),
                practice("BP-001", text="Forward-dated marker."),
                practice("BP-002", text="Forward-dated marker."),
            ])
            repo.commit(
                "Add forward-dated markers", date="2026-12-09T12:00:00+00:00",
            )
            # The newest first-parent change is back-dated earlier in real time
            # and updates one practice instead of adding new ones.
            repo.write_json("registry/practices.json", [
                practice("BP-000"),
                practice("BP-001", text="Updated by the back-dated change."),
                practice("BP-002", text="Forward-dated marker."),
            ])
            repo.commit(
                "Update the practice", date="2026-12-02T12:00:00+00:00",
            )
            head = repo.head()
            result = changelog.history(repo.path, head)

        # First-parent order, not a timestamp max, selects the latest summary.
        self.assertEqual(result["latest_knowledge_update"], "2026-12-02T12:00:00Z")
        self.assertEqual(
            result["latest_change_summary"]["en"],
            "1 practice updated in the latest knowledge commit.",
        )

    def test_selection_lifecycle_fields_are_explicitly_projected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline(selection=True)
            repo.write_json("registry/model-selection.json", {
                "schema_version": 2,
                "sources": [{
                    "id": "selection-source",
                    "publisher": "Fixture",
                    "url": "https://fixture.example/model-selection",
                    "verification_state": "WITHDRAWN",
                    "inspected": "2026-12-01",
                }],
                "evidence": [{
                    "id": "MS-001",
                    "source": "selection-source",
                    "state": "WITHDRAWN",
                    "state_reason": "withdrawn",
                }],
            })
            repo.commit("Withdraw selection evidence", date="2026-12-05T12:00:00+00:00")
            head = repo.head()
            result = changelog.history(repo.path, head)

        evidence_entry = next(
            entry for entry in result["entries"]
            if entry["record_type"] == "selection_evidence"
        )
        source_entry = next(
            entry for entry in result["entries"]
            if entry["record_type"] == "selection_source"
        )
        # The lifecycle enums that drive the entry label are explicit in the
        # projected record; trust-adjacent internals stay hidden.
        self.assertEqual(evidence_entry["after"]["state"], "WITHDRAWN")
        self.assertEqual(evidence_entry["after"]["state_reason"], "withdrawn")
        self.assertEqual(source_entry["after"]["verification_state"], "WITHDRAWN")
        self.assertNotIn("trust_anchor_id", source_entry["after"])
        self.assertNotIn("trust_anchor_id", evidence_entry["after"])
        self.assertNotIn("evidence_locator", evidence_entry["after"])

    def test_update_retirement_withdrawal_and_inspection_metadata_are_typed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline(selection=True)
            repo.write_json("registry/practices.json", [
                practice("BP-000"),
                practice("BP-001", text="Original guidance."),
            ])
            repo.commit("Seed guidance record", date="2026-12-01T18:00:00+00:00")

            repo.write_json("registry/practices.json", [
                practice("BP-000"),
                practice("BP-001", text="Updated guidance."),
            ])
            repo.commit("Update guidance", date="2026-12-02T12:00:00+00:00")

            repo.write_json("registry/practices.json", [
                practice("BP-000"),
                practice("BP-001", status="deprecated", text="Updated guidance."),
            ])
            repo.commit("Retire guidance", date="2026-12-03T12:00:00+00:00")

            repo.write_json("registry/sources.json", [{
                "id": "fixture-source",
                "publisher": "Fixture",
                "url": "https://fixture.example/source",
                "target": "common",
                "kind": "official",
                "checked": "2026-12-04",
                "format": "html",
            }])
            repo.commit("Inspect source", date="2026-12-04T12:00:00+00:00")

            repo.write_json("registry/model-selection.json", {
                "schema_version": 2,
                "sources": [{
                    "id": "selection-source",
                    "publisher": "Fixture",
                    "url": "https://fixture.example/model-selection",
                    "verification_state": "WITHDRAWN",
                    "inspected": "2026-12-01",
                }],
                "evidence": [{
                    "id": "MS-001",
                    "source": "selection-source",
                    "state": "WITHDRAWN",
                    "state_reason": "withdrawn",
                }],
            })
            repo.commit("Withdraw selection evidence", date="2026-12-05T12:00:00+00:00")

            result = changelog.history(repo.path, repo.head())

        typed = {
            (entry["record_type"], entry["change_type"], entry["record_id"])
            for entry in result["entries"]
        }
        self.assertIn(("practice", "updated", "BP-001"), typed)
        self.assertIn(("practice", "retired", "BP-001"), typed)
        self.assertIn(("source", "inspection_metadata", "fixture-source"), typed)
        self.assertIn(("selection_evidence", "withdrawn", "MS-001"), typed)
        self.assertEqual(result["latest_knowledge_update"], "2026-12-05T12:00:00Z")
        evidence_entry = next(
            entry for entry in result["entries"]
            if entry["record_type"] == "selection_evidence"
        )
        source_entry = next(
            entry for entry in result["entries"]
            if entry["record_type"] == "selection_source"
        )
        # Lifecycle enums are explicitly projected; trust anchors stay hidden.
        self.assertIn("state", evidence_entry["after"])
        self.assertIn("state_reason", evidence_entry["after"])
        self.assertIn("verification_state", source_entry["after"])
        self.assertNotIn("trust_anchor_id", source_entry["after"])

    def test_unmerged_prepared_candidate_is_ignored_and_software_build_keeps_knowledge_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            repo.write_json("registry/practices.json", [
                practice("BP-000"), practice("BP-001", text="Merged guidance."),
            ])
            repo.commit("Add merged guidance", date="2026-12-02T12:00:00+00:00")
            known_head = repo.head()
            initial = changelog.history(repo.path, known_head)

            repo.git("checkout", "-q", "-b", "draft/pr-99")
            repo.write_json("registry/practices.json", [
                practice("BP-000"), practice("BP-099"),
            ])
            repo.write_json("state/candidates/stale.json", {
                "candidate_id": "f" * 64,
                "target": "BP-099",
            })
            unmerged = repo.commit(
                "Prepared proposal for PR #99",
                date="2026-12-02T12:00:00+00:00",
            )
            repo.git("checkout", "-q", "main")
            history_before_software = changelog.history(repo.path, known_head)
            meta_before = changelog.snapshot_metadata(
                history_before_software, "a" * 64, "b" * 64, known_head,
            )

            changelog_file = repo.path / "CHANGELOG.md"
            changelog_file.write_text(
                "# Changelog\n\n## 0.12.0 — Unreleased\n\n- Offline update.\n",
                encoding="utf-8",
            )
            software_head = repo.commit(
                "Document portal work", date="2026-12-03T12:00:00+00:00",
            )
            history_after_software = changelog.history(repo.path, software_head)
            meta_after = changelog.snapshot_metadata(
                history_after_software, "a" * 64, "b" * 64, software_head,
            )

        self.assertEqual(initial, history_before_software)
        self.assertTrue(history_before_software["entries"])
        self.assertEqual(history_before_software["latest_knowledge_update"],
                         "2026-12-02T12:00:00Z")
        self.assertNotIn(unmerged, {entry["commit"] for entry in history_before_software["entries"]})
        self.assertEqual(meta_before["source_commit"], known_head)
        self.assertEqual(meta_after["source_commit"], software_head)
        self.assertEqual(meta_after["last_knowledge_update"], meta_before["last_knowledge_update"])
        self.assertEqual(meta_after["registry_sha256"], "a" * 64)
        self.assertEqual(meta_after["model_selection_sha256"], "b" * 64)
        self.assertNotIn("portal_published_at", meta_after)

    def test_unreleased_software_entry_is_not_assigned_a_date(self):
        entries = changelog.software_entries(
            "# Changelog\n\n"
            "## 0.12.0 — Unreleased\n\n"
            "- Add deterministic knowledge history.\n\n"
            "## 0.11.0 — 2026-11-27\n\n"
            "- Previous release.\n\n"
            "## 0.10.0 — 2026-99-99\n\n"
            "- Invalid date label.\n"
        )

        self.assertEqual(entries[0]["version"], "0.12.0")
        self.assertEqual(entries[0]["release_label"], "Unreleased")
        self.assertIsNone(entries[0]["release_date"])
        self.assertEqual(entries[0]["summary"]["en"], "Add deterministic knowledge history.")
        self.assertEqual(entries[1]["release_date"], "2026-11-27")
        self.assertIsNone(entries[2]["release_date"])

    def test_history_requires_an_exact_full_commit_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            head = repo.head()

            with self.assertRaises(ValueError):
                changelog.history(repo.path, head[:12])

    def test_task_eight_software_change_stays_under_unreleased(self):
        repository = Path(__file__).resolve().parents[1]
        entries = changelog.software_entries(
            (repository / "CHANGELOG.md").read_text(encoding="utf-8"),
        )
        feature = next(
            row for row in entries
            if "deterministic knowledge history" in row["summary"]["en"].lower()
        )

        self.assertEqual(feature["release_label"], "Unreleased")
        self.assertIsNone(feature["release_date"])

    def test_shallow_history_fails_strictly_or_is_marked_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            repo.write_json("registry/practices.json", [
                practice("BP-000"), practice("BP-001"),
            ])
            repo.commit("Add one practice", date="2026-12-02T12:00:00+00:00")
            shallow = Path(tmp) / "shallow"
            subprocess.run(
                ["git", "clone", "-q", "--depth=1", "--branch", "main",
                 "file://" + str(repo.path), str(shallow)],
                check=True,
                capture_output=True,
                text=True,
            )
            head = subprocess.run(
                ["git", "-C", str(shallow), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            with self.assertRaises(ValueError):
                changelog.history(shallow, head, strict=True)
            preview = changelog.history(shallow, head, strict=False)

        self.assertFalse(preview["history_complete"])
        self.assertIsInstance(preview["entries"], list)

    def test_serialized_history_stays_within_the_portal_byte_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            repo.write_json("registry/practices.json", [
                practice("BP-000"),
                *[practice(f"BP-{index:03d}", text=f"Added guidance {index}.")
                  for index in range(1, 9)],
            ])
            repo.commit("Add guidance batch", date="2026-12-02T12:00:00+00:00")
            head = repo.head()

            with patch.object(changelog, "MAX_SERIALIZED_BYTES", 2048):
                with self.assertRaises(ValueError):
                    changelog.history(repo.path, head, strict=True)
                preview = changelog.history(repo.path, head, strict=False)

        self.assertFalse(preview["history_complete"])
        self.assertTrue(preview["entries"])
        self.assertIsNotNone(preview["latest_change_summary"])
        # The exact serialized form the portal publishes must fit the bound.
        raw = (json.dumps(preview, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")) + "\n").encode("utf-8")
        self.assertLessEqual(len(raw), 2048)

    def test_entry_limit_is_enforced_while_history_is_generated(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = GitFixture(tmp)
            repo.baseline()
            practices = [practice("BP-000")]
            for index in range(1, 9):
                practices.append(practice(f"BP-{index:03d}", text=f"Added guidance {index}."))
                repo.write_json("registry/practices.json", practices)
                head = repo.commit(
                    f"Add guidance {index}",
                    date=f"2026-12-{index + 1:02d}T12:00:00+00:00",
                )

            original_entry = changelog._entry
            with patch.object(changelog, "MAX_ENTRIES", 2), patch.object(
                changelog, "_entry", wraps=original_entry,
            ) as build_entry:
                with self.assertRaisesRegex(ValueError, "exceeds the configured bound"):
                    changelog.history(repo.path, head, strict=True)
                self.assertEqual(build_entry.call_count, 3)

                preview = changelog.history(repo.path, head, strict=False)

        self.assertFalse(preview["history_complete"])
        self.assertEqual(
            {row["record_id"] for row in preview["entries"]},
            {"BP-007", "BP-008"},
        )

    def test_generation_and_portal_share_the_serialized_byte_bound(self):
        self.assertEqual(changelog.MAX_SERIALIZED_BYTES, check_portal.MAX)
        self.assertGreater(changelog.MAX_SERIALIZED_BYTES, 0)


if __name__ == "__main__":
    unittest.main()
