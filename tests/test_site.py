import copy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import build_site
import check_portal as health
import compass
import evaluation
import generator

class SiteTests(unittest.TestCase):
    def test_static_api_keeps_evaluation_cases_and_evidence_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "site"
            build_site.build(output, strict_history=False)
            self.assertTrue((output / "api/v1/evaluation-cases.json").is_file())
            self.assertTrue((output / "api/v1/evaluation-evidence.json").is_file())
            cases = json.loads(
                (output / "api/v1/evaluation-cases.json").read_text(encoding="utf-8")
            )
            evidence = json.loads(
                (output / "api/v1/evaluation-evidence.json").read_text(encoding="utf-8")
            )
            data = json.loads((output / "data.json").read_text(encoding="utf-8"))
            manifest = json.loads(
                (output / "api/v1/manifest.json").read_text(encoding="utf-8")
            )
            api_bytes = {
                path: (output / path).read_bytes()
                for path in (
                    "api/v1/evaluation-cases.json",
                    "api/v1/evaluation-evidence.json",
                )
            }

        self.assertEqual(cases["schema_version"], 1)
        self.assertEqual(cases["evaluation_cases"][0]["practice_id"], "BP-001")
        self.assertEqual(evidence["schema_version"], 1)
        self.assertEqual(
            {record["evaluation_id"] for record in evidence["evaluations"]},
            {
                "EV-c5b87d9e4e2c2f9fcee27ef7",
                "EV-c2799028dd995bc6e08a8694",
                "EV-ed3be7166288661660d2172a",
                "EV-d515bbf25cab78d35b0fa9cd",
            },
        )
        self.assertEqual(data["evaluation_cases"], cases["evaluation_cases"])
        self.assertEqual(data["evaluation_evidence"], evidence["evaluations"])
        runtime = next(
            record for record in evidence["evaluations"]
            if record["evaluation_id"] == "EV-d515bbf25cab78d35b0fa9cd"
        )
        self.assertEqual(runtime["provenance"], "reported_runtime_observation")
        self.assertEqual(runtime["execution_attestation"], "unverified")
        self.assertEqual(runtime["execution_status"], "UNKNOWN")
        self.assertEqual(runtime["result"], "not_verified")
        self.assertEqual(runtime["observations"]["permission_check"], "not_checked")
        methods = {item["method"] for item in cases["evaluation_cases"]}
        self.assertTrue({
            "static_instruction_artifact_check",
            "fixed_command_execution",
            "reported_runtime_observation",
        }.issubset(methods))
        app_source = (build_site.ROOT / "web/app.js").read_text(encoding="utf-8")
        self.assertIn("Static Artifact", app_source)
        self.assertIn("Command Execution", app_source)
        self.assertIn("Runtime Observation", app_source)
        self.assertIn("reported_runtime_observation", app_source)
        self.assertIn("execution_attestation", app_source)
        for path, raw in api_bytes.items():
            self.assertEqual(
                manifest["files"][path],
                {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()},
            )

    def test_root_agent_commands_use_python3_launcher(self):
        instructions = (build_site.ROOT / "AGENTS.md").read_text(encoding="utf-8")
        command_lines = instructions.split("## Commands\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(
            command_lines[:3],
            [
                "- python3 compass.py validate",
                "- python3 compass.py render --check",
                "- python3 -m unittest discover -s tests -v",
            ],
        )

    def test_public_build_rejects_self_consistent_evidence_for_missing_commit(self):
        source_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=build_site.ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        old_commit = "29ee7a9ef5b34c17d8c1c015c49a1ef2bf60a73a"
        old_agents = evaluation.read_case_blob(build_site.ROOT, old_commit, "AGENTS.md")
        with tempfile.TemporaryDirectory() as tmp:
            evaluation_root = Path(tmp)
            (evaluation_root / "AGENTS.md").write_bytes(old_agents)
            evidence = evaluation.run_case(
                "bp-001-root-agent-command-contract",
                evaluation_root,
                commit=old_commit,
                environment=evaluation.current_environment(),
                git_root=build_site.ROOT,
            )
        evidence["target_commit"] = "f" * 40
        evidence["observations_sha256"] = evaluation._digest(evidence["observations"])
        evidence["evaluation_id"] = evaluation._evaluation_id(
            evidence["case_id"], evidence["target_commit"], evidence["input_sha256"],
            evidence["observations_sha256"], evidence["environment"],
        )
        evidence["evidence_ref"] = "local-evaluation:" + evidence["evaluation_id"]
        evidence["evidence_sha256"] = evaluation._evidence_digest(evidence)
        original_snapshot = build_site.registry_snapshot

        def snapshot_with_forged_evidence(repo, commit, destination):
            result = original_snapshot(repo, commit, destination)
            registry = result / "registry" / "evaluation-evidence.json"
            registry.write_text(
                json.dumps({"schema_version": 1, "evaluations": [evidence]}),
                encoding="utf-8",
            )
            return result

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "site"
            with (
                patch.object(build_site, "attribution_commit", return_value=source_commit),
                patch.object(build_site, "registry_snapshot", side_effect=snapshot_with_forged_evidence),
                self.assertRaisesRegex(ValueError, "target commit is unavailable"),
            ):
                build_site.build(output, strict_history=True)
            self.assertFalse(output.exists())

    def test_public_portal_color_schemes_have_distinct_palettes(self):
        stylesheet = (build_site.ROOT / "web" / "style.css").read_text(
            encoding="utf-8",
        )
        light, dark = stylesheet.split(
            '@media(prefers-color-scheme:dark){:root:not([data-theme]){',
            maxsplit=1,
        )

        for token in (
            "--bg",
            "--surface",
            "--ink",
            "--muted",
            "--line",
            "--accent",
            "--accent-soft",
            "--shadow",
        ):
            with self.subTest(token=token):
                self.assertIn(token + ":", light)
                self.assertIn(token + ":", dark)

        self.assertIn("--bg:#fffaf9", light)
        self.assertIn("--accent:#a51f35", light)
        self.assertIn("--bg:#12090b", dark)
        self.assertIn("--accent:#ff6b7a", dark)

    def test_semantic_badge_roles_have_distinct_theme_aware_colors(self):
        stylesheet = (build_site.ROOT / "web" / "style.css").read_text(
            encoding="utf-8",
        )
        light_match = re.search(r":root\{([^{}]*)\}", stylesheet)
        dark_match = re.search(r':root\[data-theme="dark"\]\{([^{}]*)\}', stylesheet)
        self.assertIsNotNone(light_match)
        self.assertIsNotNone(dark_match)
        light = dict(re.findall(r"(--[\w-]+):([^;}]*)", light_match.group(1)))
        dark = dict(re.findall(r"(--[\w-]+):([^;}]*)", dark_match.group(1)))
        roles = ("target", "category", "status", "evaluation")
        all_tokens_present = True

        for role in roles:
            with self.subTest(role=role):
                self.assertIn(".tag-" + role + "{", stylesheet)
                background = "--badge-" + role + "-bg"
                foreground = "--badge-" + role + "-ink"
                for token in (background, foreground):
                    all_tokens_present &= token in light and token in dark
                    self.assertIn(token, light)
                    self.assertIn(token, dark)

        if all_tokens_present:
            for role in roles:
                background = "--badge-" + role + "-bg"
                self.assertNotEqual(light[background], dark[background])
            light_backgrounds = [light["--badge-" + role + "-bg"] for role in roles]
            self.assertEqual(len(set(light_backgrounds)), len(roles))

    def test_site_build_cli_honors_pinned_utc_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            for day in ("2027-02-27", "2027-02-28"):
                with self.subTest(day=day):
                    output = Path(tmp) / day
                    result = subprocess.run(
                        [
                            sys.executable,
                            str(build_site.ROOT / "build_site.py"),
                            "--output",
                            str(output),
                            "--today-utc",
                            day,
                        ],
                        cwd=build_site.ROOT,
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    public = json.loads(
                        (output / "api/v1/model-selection.json")
                        .read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        public["selection_sha256"],
                        json.loads((output / "data.json").read_text())[
                            "model_selection_sha256"
                        ],
                    )

    def test_model_variable_endpoint_defaults_to_no_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "site"
            build_site.build(output, strict_history=False)
            endpoint = json.loads(
                (output / "api/v1/model-variables.json").read_text(
                    encoding="utf-8",
                ),
            )

        self.assertEqual(endpoint, {"schema_version": 1, "variables": {}})

    def test_deployment_manifest_verifies_the_published_variable_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            published = root / "published"
            changed = root / "changed"
            build_site.build(
                published,
                model_variables={"GROQ_MODEL": "published-model"},
                strict_history=False,
            )
            expected = (published / "api/v1/manifest.json").read_bytes()
            build_site.build(
                changed,
                model_variables={"GROQ_MODEL": "changed-after-deploy"},
                strict_history=False,
            )
            changed_manifest = (changed / "api/v1/manifest.json").read_bytes()
            served = {
                path: (published / path).read_bytes()
                for path in health.ENDPOINTS
            }
            served["api/v1/manifest.json"] = expected
            served[""] = (published / "index.html").read_bytes()

        self.assertNotEqual(expected, changed_manifest)
        self.assertEqual(
            health.verify(served.__getitem__, expected=expected),
            json.loads(expected),
        )

    def test_deployment_manifest_verification_rejects_mismatch_and_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "site"
            build_site.build(
                output,
                model_variables={"GROQ_MODEL": "published-model"},
                strict_history=False,
            )
            expected = (output / "api/v1/manifest.json").read_bytes()
            served = {
                path: (output / path).read_bytes()
                for path in health.ENDPOINTS
            }
            served["api/v1/manifest.json"] = expected
            served[""] = (output / "index.html").read_bytes()

        with self.assertRaises(health.PublishedManifestMismatch):
            health.verify(served.__getitem__, expected=expected + b" ")

        legacy_manifest = json.loads(expected)
        del legacy_manifest["files"]["api/v1/model-variables.json"]
        served["api/v1/manifest.json"] = json.dumps(legacy_manifest).encode()
        with self.assertRaisesRegex(
            ValueError,
            "manifest missing endpoint: api/v1/model-variables.json",
        ):
            health.verify(served.__getitem__)
        served["api/v1/manifest.json"] = expected

        served["api/v1/model-variables.json"] = b'{"schema_version":1}'
        with self.assertRaisesRegex(ValueError, "endpoint digest mismatch"):
            health.verify(served.__getitem__, expected=expected)

    def test_site_build_pinned_date_changes_synthetic_expiry_manifest(self):
        selection = copy.deepcopy(build_site.model_selection.load())
        source = next(
            row for row in selection["sources"]
            if row["id"] == "openai-selection"
        )
        evidence = next(
            row for row in selection["evidence"] if row["id"] == "MS-003"
        )
        content = "Synthetic active evidence ending at the reviewed boundary."
        source_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        source.update({
            "verification_state": "ACTIVE",
            "inspected": "2026-11-29",
            "expires": "2027-02-27",
            "content_sha256": source_hash,
            "last_attempt_at": "2026-11-29T12:00:00Z",
            "last_error": None,
        })
        evidence.update({
            "reviewed": "2026-11-29",
            "state": "ACTIVE",
            "state_reason": None,
            "source_sha256": source_hash,
            "evidence_locator": {
                "unit": "unicode-codepoint",
                "start": 0,
                "end": len(content),
                "excerpt_sha256": source_hash,
            },
        })
        selection = build_site.model_selection.validate(selection)

        snapshots = {}
        manifests = {}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                build_site.model_selection,
                "load",
                return_value=selection,
            ):
                for day in ("2027-02-27", "2027-02-28"):
                    output = Path(tmp) / day
                    metadata = build_site.build(
                        output,
                        today_utc=day,
                        strict_history=False,
                    )
                    snapshots[day] = json.loads(
                        (output / "api/v1/model-selection.json")
                        .read_text(encoding="utf-8")
                    )
                    manifests[day] = json.loads(
                        (output / "api/v1/manifest.json")
                        .read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        metadata["model_selection_sha256"],
                        snapshots[day]["selection_sha256"],
                    )

        self.assertEqual(
            [row["id"] for row in snapshots["2027-02-27"]["evidence"]],
            ["MS-003"],
        )
        self.assertEqual(snapshots["2027-02-28"]["evidence"], [])
        self.assertNotEqual(
            snapshots["2027-02-27"]["selection_sha256"],
            snapshots["2027-02-28"]["selection_sha256"],
        )
        self.assertNotEqual(
            manifests["2027-02-27"]["files"]["api/v1/model-selection.json"],
            manifests["2027-02-28"]["files"]["api/v1/model-selection.json"],
        )

    def test_public_build_and_generator_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "site"
            metadata = build_site.build(dest, strict_history=False)
            s, t, p = compass.load_registry()
            g = generator.load_generation(t, p)
            self.assertEqual(len(metadata["practices"]), len(p))
            count = len(g["harnesses"]) * (1 + sum(v["kind"] in {"model", "family"}
                                                    for v in t.values())) * (1 + len(g["frameworks"])) * 2
            self.assertEqual(len(metadata["profiles"]), count)
            self.assertEqual(set(x.name for x in dest.iterdir()),
                             {"index.html", "style.css", "app.js", "audit.js",
                               "bundles", "data.json", ".nojekyll", "knowledge", "api", "skills",
                               "llms.txt", "llms.ja.txt", "llms-full.txt", "llms-full.ja.txt",
                               "changelog.html", "changelog.js"})
            for item in metadata["profiles"].values():
                raw = (dest / item["path"]).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), item["sha256"])
                self.assertEqual(set(json.loads(raw)),
                                 {"AGENTS.draft.md", "CONFIGURATION.md", "EVIDENCE.md"})
            for lang in ("ja", "en"):
                key = "opencode|kimi-k3|superpowers|" + lang
                bundle = json.loads((dest / metadata["profiles"][key]["path"]).read_bytes())
                self.assertEqual(bundle, generator.generate(s, t, p, g, "opencode",
                                                            "kimi-k3", "superpowers", lang))
            with self.assertRaises(FileExistsError):
                build_site.build(dest, strict_history=False)

    def test_public_cursor_generator_bundles_mark_suspended_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "site"
            metadata = build_site.build(dest, strict_history=False)
            for language, suspension_note in (
                ("en", "monitoring suspended; historical evidence"),
                ("ja", "監視停止中・履歴上の根拠"),
            ):
                with self.subTest(language=language):
                    profile = metadata["profiles"][f"cursor|||{language}"]
                    bundle = json.loads((dest / profile["path"]).read_text(encoding="utf-8"))
                    evidence = bundle["EVIDENCE.md"]
                    bp012 = evidence.split("## BP-012 — author-guidance", 1)[1].split(
                        "\n## ", 1,
                    )[0]
                    self.assertIn(suspension_note, bp012)
                    self.assertIn(
                        "- [cursor-rules](https://prod.cursor.com/docs/rules) "
                        "— inspected 2026-11-27",
                        bp012,
                    )

    def test_history_dependent_workflows_fetch_complete_git_history(self):
        workflows = (
            "validate.yml",
            "monitor.yml",
            "maintenance.yml",
            "advisory.yml",
            "pilot.yml",
            "portal-health.yml",
            "adopt.yml",
            "auto-adopt.yml",
            "register.yml",
            "validate-adoption.yml",
        )
        for name in workflows:
            with self.subTest(workflow=name):
                text = (build_site.ROOT / ".github/workflows" / name).read_text(
                    encoding="utf-8",
                )
                self.assertIn("      - uses: actions/checkout@", text)
                checkout_step = text.split(
                    "      - uses: actions/checkout@", 1,
                )[1].split("\n      - ", 1)[0]
                self.assertRegex(checkout_step, r"(?m)^\s+fetch-depth:\s*0$")

    def test_changelog_metadata_manifest_and_full_pages_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "site"
            metadata = build_site.build(dest, strict_history=False)
            manifest = json.loads((dest / "api/v1/manifest.json").read_text())
            self.assertTrue((dest / "api/v1/changelog.json").is_file())
            changelog = json.loads((dest / "api/v1/changelog.json").read_text())
            changelog_html = (dest / "changelog.html").read_text()
            index = (dest / "index.html").read_text()
            expected_head = subprocess.run(
                ["git", "-C", str(build_site.ROOT), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        if metadata["source_commit"] is None:
            self.assertFalse(metadata["knowledge_history_complete"])
        else:
            self.assertEqual(metadata["source_commit"], expected_head)
        self.assertEqual(metadata["model_selection_sha256"],
                         metadata["model_selection"]["selection_sha256"])
        self.assertIn("last_knowledge_update", metadata)
        self.assertIn("latest_change_summary", metadata)
        self.assertNotIn("portal_published_at", metadata)
        self.assertEqual(changelog["schema_version"], 1)
        self.assertIn("history_complete", changelog)
        self.assertEqual(
            metadata["knowledge_history_complete"],
            changelog["history_complete"],
        )
        self.assertIn("latest_knowledge_update", changelog)
        self.assertIn("api/v1/changelog.json", manifest["files"])
        self.assertIn("changelog.html", manifest["files"])
        self.assertIn('id="changelog-list"', changelog_html)
        for element_id in (
            "knowledge-updated", "latest-change-summary", "software-version",
            "registry-digest", "selection-digest", "source-commit",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertTrue(any(
            entry.get("timeline") == "software"
            and entry.get("release_label") == "Unreleased"
            for entry in changelog["entries"]
        ))
        workflow = (build_site.ROOT / ".github/workflows/pages.yml").read_text()
        self.assertIn("fetch-depth: 0", workflow)
        self.assertIn("ref: ${{ github.sha }}", workflow)

    def test_invalid_profile_path(self):
        with self.assertRaises(ValueError):
            build_site.bundle_name("../bad", None, None, "ja")

    def test_source_commit_refuses_a_dirty_registry_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "registry").mkdir(parents=True)
            for args in (["init", "-q"], ["config", "user.email", "t@invalid"],
                         ["config", "user.name", "T"]):
                subprocess.run(["git", "-C", str(repo), *args], check=True)
            (repo / "registry" / "sources.json").write_text("[]\n")
            subprocess.run(["git", "-C", str(repo), "add", "registry/sources.json"],
                           check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"],
                           env={"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@invalid",
                                "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@invalid"},
                           cwd=repo, check=True)
            clean = build_site.attribution_commit(repo)
            self.assertIsNotNone(clean)
            (repo / "registry" / "sources.json").write_text("[{}]\n")
            # A modified registry file is no longer the committed tree.
            self.assertIsNone(build_site.attribution_commit(repo))

    def test_strict_build_refuses_dirty_registry_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(build_site, "attribution_commit", return_value=None):
                with self.assertRaises(ValueError):
                    build_site.build(Path(tmp) / "strict")
            dest = Path(tmp) / "preview"
            with patch.object(build_site, "attribution_commit", return_value=None):
                metadata = build_site.build(dest, strict_history=False)
            published = json.loads((dest / "data.json").read_text(encoding="utf-8"))
            # The preview publishes without claiming any commit identity.
            self.assertIsNone(metadata["source_commit"])
            self.assertIsNone(published["source_commit"])
            self.assertFalse(metadata["knowledge_history_complete"])

    def test_strict_build_rejects_registry_head_change_during_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = "a" * 40
            second = "b" * 40
            with patch.object(
                build_site,
                "attribution_commit",
                side_effect=[first, second],
            ), patch.object(build_site, "registry_snapshot", return_value=build_site.ROOT):
                with self.assertRaisesRegex(ValueError, "changed during"):
                    build_site.build(Path(tmp) / "raced")

    def test_registry_snapshot_reads_the_pinned_commit_not_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "registry").mkdir(parents=True)
            for relative in build_site.REGISTRY_INPUTS:
                path = repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('[{"id":"committed"}]\n')
            for args in (["init", "-q"], ["config", "user.email", "t@invalid"],
                         ["config", "user.name", "T"]):
                subprocess.run(["git", "-C", str(repo), *args], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "registry"],
                           check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"],
                           cwd=repo, check=True)
            commit = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            (repo / "registry" / "practices.json").write_text('[{"id":"worktree"}]\n')

            snapshot = build_site.registry_snapshot(repo, commit, Path(tmp) / "snapshot")

            self.assertEqual(
                (snapshot / "registry" / "practices.json").read_text(),
                '[{"id":"committed"}]\n',
            )


if __name__ == "__main__":
    unittest.main()
