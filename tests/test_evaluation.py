import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import compass
import evaluation


ROOT = Path(__file__).resolve().parents[1]
FIXED_AGENTS_SHA256 = "da9e09741ac4addf099de7c1b382eb986af74337701faae58f3291011c6a9f8d"
HISTORICAL_COMMIT = "29ee7a9ef5b34c17d8c1c015c49a1ef2bf60a73a"


class EvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = evaluation.load_cases(ROOT / "registry/evaluation-cases.json")
        _, _, cls.practices = compass.load_registry()

    @staticmethod
    def current_commit():
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()

    def evidence(self):
        raw = evaluation.read_case_blob(ROOT, HISTORICAL_COMMIT, "AGENTS.md")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(raw)
            return evaluation.run_case(
                "bp-001-root-agent-command-contract",
                root,
                commit=HISTORICAL_COMMIT,
                environment=evaluation.current_environment(),
                git_root=ROOT,
            )

    @staticmethod
    def reseal(evidence):
        evidence["observations_sha256"] = evaluation._digest(evidence["observations"])
        evidence["evaluation_id"] = evaluation._evaluation_id(
            evidence["case_id"],
            evidence["target_commit"],
            evidence["input_sha256"],
            evidence["observations_sha256"],
            evidence["environment"],
        )
        evidence["evidence_ref"] = "local-evaluation:" + evidence["evaluation_id"]
        evidence["evidence_sha256"] = evaluation._evidence_digest(evidence)
        return evidence

    def test_case_has_a_scoped_bp001_claim_and_fixed_input_identity(self):
        case = self.cases["cases"][0]
        self.assertEqual(case["practice_id"], "BP-001")
        self.assertEqual(case["scope"], {"kind": "repository_root", "path": "AGENTS.md"})
        self.assertEqual(case["input"]["sha256"], FIXED_AGENTS_SHA256)
        self.assertTrue(case["reproduction"])
        self.assertTrue(case["limitations"])

    def test_v2_case_registry_preserves_historical_case_and_adds_current_static_revision(self):
        self.assertEqual(self.cases["schema_version"], 2)
        cases = {case["id"]: case for case in self.cases["cases"]}
        historical = cases["bp-001-root-agent-command-contract"]
        self.assertEqual(
            evaluation._case_digest(historical),
            "6c8f8ff050486c387ed3968dcbea4846d0a9666bc3128558bd068b818f9db30f",
        )
        current = cases["bp-001-root-agent-command-contract-v2"]
        self.assertEqual(current["practice_id"], "BP-001")
        self.assertEqual(current["method"], "static_instruction_artifact_check")
        self.assertEqual(
            current["input"]["sha256"],
            hashlib.sha256((ROOT / "AGENTS.md").read_bytes()).hexdigest(),
        )
        self.assertEqual(
            {check["contains"] for check in current["checks"]},
            {
                "python3 compass.py validate",
                "python3 compass.py render --check",
                "python3 -m unittest discover -s tests -v",
            },
        )

    def test_load_cases_accepts_v2_registry_schema(self):
        raw = json.loads((ROOT / "registry/evaluation-cases.json").read_text(encoding="utf-8"))
        raw["schema_version"] = 2
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(evaluation.load_cases(path)["schema_version"], 2)

    def test_case_lookup_accepts_v2_registry_schema(self):
        cases = copy.deepcopy(self.cases)
        cases["schema_version"] = 2
        self.assertEqual(
            evaluation._case_by_id("bp-001-root-agent-command-contract", cases)["id"],
            "bp-001-root-agent-command-contract",
        )

    def test_command_case_declares_only_fixed_validation_command_ids(self):
        cases = {case["id"]: case for case in self.cases["cases"]}
        case = cases["bp-001-root-validation-command-execution"]
        self.assertEqual(case["method"], "fixed_command_execution")
        self.assertEqual(
            [check["command_id"] for check in case["checks"]],
            ["validate", "render-check", "unittest"],
        )

    def test_fixed_command_records_success_without_retaining_output(self):
        result = evaluation._execute_command("validate")
        self.assertEqual(result["execution_status"], "completed")
        self.assertEqual(result["exit_code"], 0)
        self.assertGreaterEqual(result["elapsed_ms"], 0)
        self.assertGreater(result["stdout_bytes"], 0)
        self.assertEqual(len(result["stdout_sha256"]), 64)
        self.assertNotIn("stdout", result)
        self.assertNotIn("stderr", result)

    def test_fixed_command_distinguishes_launch_failure_and_nonzero_exit(self):
        with patch.dict(evaluation.COMMANDS, {"validate": ("/missing/agent-compass-command",)}):
            launch = evaluation._execute_command("validate")
        with patch.dict(evaluation.COMMANDS, {"validate": (sys.executable, "-c", "raise SystemExit(7)")}):
            nonzero = evaluation._execute_command("validate")
        self.assertEqual(launch["execution_status"], "launch_failed")
        self.assertIsNone(launch["exit_code"])
        self.assertEqual(nonzero["execution_status"], "nonzero_exit")
        self.assertEqual(nonzero["exit_code"], 7)

    def test_fixed_command_distinguishes_timeout_and_output_limit(self):
        with (
            patch.dict(evaluation.COMMANDS, {"validate": (sys.executable, "-c", "import time; time.sleep(2)")}),
            patch.object(evaluation, "COMMAND_TIMEOUT_SECONDS", 0.05),
        ):
            timed_out = evaluation._execute_command("validate")
        with (
            patch.dict(evaluation.COMMANDS, {"validate": (sys.executable, "-c", "print('x' * 4096)")}),
            patch.object(evaluation, "COMMAND_OUTPUT_LIMIT_BYTES", 64),
        ):
            output_limited = evaluation._execute_command("validate")
        self.assertEqual(timed_out["execution_status"], "timed_out")
        self.assertEqual(output_limited["execution_status"], "output_limited")

    @unittest.skipUnless(os.name == "posix", "process-group termination is POSIX-specific")
    def test_fixed_command_timeout_terminates_spawned_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "child.pid"
            script = (
                "import subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(3)']); "
                "open(sys.argv[1],'w').write(str(child.pid)); time.sleep(3)"
            )
            command = (sys.executable, "-c", script, str(child_pid_file))
            with (
                patch.dict(evaluation.COMMANDS, {"validate": command}),
                patch.object(evaluation, "COMMAND_TIMEOUT_SECONDS", 0.5),
            ):
                result = evaluation._execute_command("validate")
            self.assertEqual(result["execution_status"], "timed_out")
            self.assertLess(result["elapsed_ms"], 1500)
            child_pid = int(child_pid_file.read_text(encoding="utf-8"))
            stat_path = Path("/proc") / str(child_pid) / "stat"
            deadline = time.monotonic() + 2
            while stat_path.exists() and time.monotonic() < deadline:
                try:
                    if stat_path.read_text(encoding="utf-8").split()[2] == "Z":
                        break
                except FileNotFoundError:
                    break
                time.sleep(0.02)
            self.assertTrue(
                not stat_path.exists() or stat_path.read_text(encoding="utf-8").split()[2] == "Z"
            )

    @unittest.skipUnless(os.name == "posix", "process-group termination is POSIX-specific")
    def test_fixed_command_timeout_covers_descendant_after_parent_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "child.pid"
            script = (
                "import subprocess,sys; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(3)']); "
                "open(sys.argv[1],'w').write(str(child.pid))"
            )
            command = (sys.executable, "-c", script, str(child_pid_file))
            with (
                patch.dict(evaluation.COMMANDS, {"validate": command}),
                patch.object(evaluation, "COMMAND_TIMEOUT_SECONDS", 0.5),
            ):
                result = evaluation._execute_command("validate")
            self.assertEqual(result["execution_status"], "timed_out")
            self.assertLess(result["elapsed_ms"], 1500)
            child_pid = int(child_pid_file.read_text(encoding="utf-8"))
            stat_path = Path("/proc") / str(child_pid) / "stat"
            self.assertTrue(
                not stat_path.exists() or stat_path.read_text(encoding="utf-8").split()[2] == "Z"
            )

    def test_fixed_command_rejects_unknown_command_id(self):
        with self.assertRaisesRegex(ValueError, "unsupported command"):
            evaluation._execute_command("arbitrary-shell-command")

    def test_fixed_command_does_not_inherit_unapproved_environment_values(self):
        command = (
            sys.executable,
            "-c",
            "import os; print(os.environ.get('AGENT_COMPASS_TEST_SECRET', 'missing'))",
        )
        with (
            patch.dict(evaluation.COMMANDS, {"validate": command}),
            patch.dict(os.environ, {"AGENT_COMPASS_TEST_SECRET": "do-not-pass"}),
        ):
            result = evaluation._execute_command("validate")
        self.assertEqual(
            result["stdout_sha256"],
            hashlib.sha256(b"missing\n").hexdigest(),
        )

    def test_command_evidence_validation_preserves_fixed_run_and_attestation_boundary(self):
        case = copy.deepcopy(next(
            item for item in self.cases["cases"]
            if item["id"] == "bp-001-root-validation-command-execution"
        ))
        case["checks"] = [{"id": "registry-validation-command", "command_id": "validate"}]
        commit = "29ee7a9ef5b34c17d8c1c015c49a1ef2bf60a73a"
        raw = evaluation.read_case_blob(ROOT, commit, "AGENTS.md")
        case["input"]["sha256"] = evaluation._sha256(raw)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(raw)
            evidence = evaluation._run_command_case(
                case,
                root,
                commit=commit,
                environment=evaluation.current_environment(),
                git_root=ROOT,
            )
        cases = {"schema_version": 2, "cases": [case]}
        validated = evaluation.validate_evidence(
            evidence, cases, self.practices, git_root=ROOT,
        )
        self.assertEqual(validated["schema_version"], 2)
        self.assertEqual(validated["evidence_kind"], "command_execution")
        self.assertEqual(validated["execution_attestation"], "unverified")
        self.assertEqual(validated["observations"][0]["execution_status"], "completed")
        self.assertEqual(validated["result"], "supported")
        forged = copy.deepcopy(evidence)
        forged["execution_attestation"] = "verified"
        forged["evidence_sha256"] = evaluation._evidence_digest(forged)
        with self.assertRaisesRegex(ValueError, "execution attestation"):
            evaluation.validate_evidence(forged, cases, self.practices, git_root=ROOT)

    @staticmethod
    def runtime_observation(case_id, **overrides):
        values = {
            "schema_version": 1,
            "practice_id": "BP-002" if case_id == "bp-002-opencode-skill-load-observation" else "BP-050",
            "claim": (
                "A reported OpenCode session explicitly loaded the scoped Skill and returned its reusable instructions."
                if case_id == "bp-002-opencode-skill-load-observation"
                else "A reported OpenCode session exposed the scoped Skill trigger information and records whether permission settings were checked."
            ),
            "case_id": case_id,
            "harness_id": "opencode",
            "harness_version": "UNKNOWN",
            "harness_version_source": "unknown",
            "skill_id": (
                "code-search"
                if case_id == "bp-002-opencode-skill-load-observation"
                else "verification-before-completion"
            ),
            "skill_source_sha256": "a" * 64,
            "explicit_load": "observed",
            "trigger_info": "observed",
            "permission_check": "not_checked",
            "scope": {
                "kind": "harness_skill",
                "harness_id": "opencode",
                "skill_id": (
                    "code-search"
                    if case_id == "bp-002-opencode-skill-load-observation"
                    else "verification-before-completion"
                ),
            },
            "observed_at": "2026-12-28T09:00:00Z",
            "limitations": ["Self-reported session observation; not independently attested."],
        }
        values.update(overrides)
        return values

    def test_runtime_observation_records_unknown_version_and_unchecked_permission(self):
        case_id = "bp-050-opencode-skill-trigger-permission-observation"
        cases = evaluation.load_cases(ROOT / "registry/evaluation-cases.json")
        evidence = evaluation.record_runtime_observation(
            self.runtime_observation(case_id),
            cases,
            commit=self.current_commit(),
            environment=evaluation.current_environment(),
        )
        validated = evaluation.validate_evidence(evidence, cases, self.practices, git_root=ROOT)
        self.assertEqual(validated["evidence_kind"], "runtime_observation")
        self.assertEqual(validated["provenance"], "reported_runtime_observation")
        self.assertEqual(validated["execution_attestation"], "unverified")
        self.assertEqual(validated["execution_status"], "UNKNOWN")
        self.assertEqual(validated["result"], "not_verified")
        self.assertEqual(validated["observations"]["harness_version"], "UNKNOWN")
        self.assertEqual(validated["observations"]["harness_version_source"], "unknown")
        self.assertEqual(validated["observations"]["permission_check"], "not_checked")
        candidate = evaluation.registry_candidate(
            validated, cases, self.practices, git_root=ROOT,
        )
        self.assertFalse(candidate["automatic_write"])
        self.assertEqual(
            candidate["evidence"]["observations"]["permission_check"],
            "not_checked",
        )

    def test_runtime_observation_rejects_bad_digest_scope_and_claimed_attestation(self):
        cases = evaluation.load_cases(ROOT / "registry/evaluation-cases.json")
        case_id = "bp-002-opencode-skill-load-observation"
        commit = self.current_commit()
        environment = evaluation.current_environment()
        invalid_inputs = (
            self.runtime_observation(case_id, skill_source_sha256="not-a-digest"),
            self.runtime_observation(case_id, scope={"kind": "all-harnesses"}),
            self.runtime_observation(case_id, execution_attestation="verified"),
        )
        for observation in invalid_inputs:
            with self.subTest(observation=observation):
                with self.assertRaises(ValueError):
                    evaluation.record_runtime_observation(
                        observation, cases, commit=commit, environment=environment,
                    )

    def test_runtime_cases_are_limited_to_bp002_and_bp050_skill_observations(self):
        cases = {
            case["id"]: case
            for case in evaluation.load_cases(
                ROOT / "registry/evaluation-cases.json"
            )["cases"]
        }
        bp002 = cases["bp-002-opencode-skill-load-observation"]
        bp050 = cases["bp-050-opencode-skill-trigger-permission-observation"]
        self.assertEqual(bp002["practice_id"], "BP-002")
        self.assertEqual(bp050["practice_id"], "BP-050")
        self.assertEqual(bp002["method"], "reported_runtime_observation")
        self.assertEqual(bp050["method"], "reported_runtime_observation")

    def test_run_executes_local_artifact_check_without_claiming_effectiveness(self):
        evidence = self.evidence()
        self.assertEqual(evidence["execution_status"], "executed")
        self.assertEqual(evidence["result"], "supported")
        self.assertEqual(evidence["practice_id"], "BP-001")
        self.assertEqual(evidence["target_commit"], HISTORICAL_COMMIT)
        self.assertEqual(evidence["environment"], evaluation.current_environment())
        self.assertEqual(evidence["input_sha256"], FIXED_AGENTS_SHA256)
        self.assertNotIn("model", evidence)
        self.assertNotIn(str(ROOT), json.dumps(evidence))

    def test_run_rejects_input_symlink_that_escapes_evaluation_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").symlink_to(ROOT / "AGENTS.md")
            commit = HISTORICAL_COMMIT
            environment = evaluation.current_environment()
            with self.assertRaisesRegex(ValueError, "evaluation input must stay within root"):
                evaluation.run_case(
                    "bp-001-root-agent-command-contract",
                    root,
                    commit=commit,
                    environment=environment,
                    git_root=ROOT,
                )

    def test_validation_rejects_input_digest_mismatch(self):
        evidence = self.evidence()
        evidence["input_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "input identity"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_evidence_digest_mismatch(self):
        evidence = self.evidence()
        evidence["evidence_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "evidence digest"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_non_string_evaluation_identity_cleanly(self):
        evidence = self.evidence()
        evidence["evaluation_id"] = []
        with self.assertRaisesRegex(ValueError, "evaluation identity"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_supported_result_without_execution(self):
        evidence = self.evidence()
        evidence["execution_status"] = "NOT_RUN"
        with self.assertRaisesRegex(ValueError, "NOT_RUN"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_failed_execution_as_practice_result(self):
        evidence = self.evidence()
        evidence["execution_status"] = "failed"
        evidence["result"] = "contradicted"
        with self.assertRaisesRegex(ValueError, "failed execution"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_practice_identity_mismatch(self):
        evidence = self.evidence()
        evidence["practice_id"] = "BP-002"
        with self.assertRaisesRegex(ValueError, "Practice identity"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_claim_scope_mismatch(self):
        evidence = self.evidence()
        evidence["scope"] = {"kind": "all_repositories", "path": "AGENTS.md"}
        with self.assertRaisesRegex(ValueError, "scope"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_result_conflicting_with_observations(self):
        evidence = self.evidence()
        evidence["result"] = "contradicted"
        with self.assertRaisesRegex(ValueError, "observations"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_another_commit(self):
        evidence = self.evidence()
        with self.assertRaisesRegex(ValueError, "commit"):
            evaluation.validate_evidence(
                evidence,
                self.cases,
                self.practices,
                expected_commit="a" * 40,
            )

    def test_validation_rejects_self_consistent_evidence_for_missing_commit(self):
        evidence = self.evidence()
        evidence["target_commit"] = "f" * 40
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "target commit is unavailable"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_unapproved_environment_metadata(self):
        evidence = self.evidence()
        evidence["environment"]["access_token"] = "fixture-secret"
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "invalid execution environment"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_recomputes_observations_against_commit_blob(self):
        evidence = self.evidence()
        evidence["observations"][0]["passed"] = False
        evidence["result"] = "mixed"
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "observations do not match target blob"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_commit_with_different_case_input_blob(self):
        evidence = self.evidence()
        evidence["target_commit"] = "aba41ba398847d6b6efe2cd31992c73dcd988b88"
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "input identity mismatch"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_valid_evidence_reproduces_from_current_commit_blob(self):
        evidence = self.evidence()
        result = evaluation.validate_evidence(evidence, self.cases, self.practices)
        self.assertEqual(result["target_commit"], HISTORICAL_COMMIT)
        self.assertEqual(result["result"], "supported")

    def test_blob_reader_rejects_commit_without_fixed_input_blob(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=10)
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.name=Fixture",
                 "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty",
                 "-qm", "fixture"],
                check=True,
                timeout=10,
            )
            commit = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                check=True,
                text=True,
                capture_output=True,
                timeout=10,
            ).stdout.strip()
            with self.assertRaisesRegex(ValueError, "target commit is unavailable"):
                evaluation.read_case_blob(root, commit, "AGENTS.md")

    def test_validation_rejects_synthetic_fixture_as_local_execution(self):
        evidence = self.evidence()
        evidence["provenance"] = "synthetic_fixture"
        with self.assertRaisesRegex(ValueError, "synthetic"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_candidate_is_non_mutating_and_never_changes_registry(self):
        evidence = self.evidence()
        before = copy.deepcopy(self.practices["BP-001"])
        candidate = evaluation.registry_candidate(evidence, self.cases, self.practices)
        self.assertEqual(candidate["practice_id"], "BP-001")
        self.assertEqual(candidate["case_result"], "supported")
        self.assertEqual(candidate["decision"], "no_change")
        self.assertEqual(candidate["practice_local_eval"], before["local_eval"])
        self.assertNotIn("proposed_local_eval", candidate)
        self.assertFalse(candidate["automatic_write"])
        self.assertIn("evidence", candidate)
        self.assertEqual(candidate["evidence"]["target_commit"], HISTORICAL_COMMIT)
        self.assertEqual(
            candidate["evidence"]["claim"],
            "The repository root AGENTS.md contains the declared local validation commands.",
        )
        self.assertEqual(candidate["evidence"]["scope"]["path"], "AGENTS.md")
        self.assertNotIn(str(ROOT), json.dumps(candidate))
        self.assertEqual(self.practices["BP-001"], before)

    def test_candidate_rejects_mixed_or_contradicted_case_result_as_practice_change(self):
        for result, passed in (
            ("mixed", [False, True, True]),
            ("contradicted", [False, False, False]),
        ):
            with self.subTest(result=result):
                evidence = self.evidence()
                for observation, value in zip(evidence["observations"], passed):
                    observation["passed"] = value
                evidence["result"] = result
                self.reseal(evidence)
                with self.assertRaisesRegex(ValueError, "observations do not match target blob"):
                    evaluation.registry_candidate(evidence, self.cases, self.practices)

    def test_empty_production_evidence_registry_stays_empty(self):
        data = json.loads((ROOT / "registry/evaluation-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(data, {"schema_version": 1, "evaluations": []})

    def test_validation_rejects_duplicate_or_unknown_case_fields(self):
        raw = {
            "schema_version": 1,
            "cases": [
                {
                    "id": "bad",
                    "practice_id": "BP-001",
                    "claim": "scoped claim",
                    "scope": {"kind": "repository_root", "path": "AGENTS.md"},
                    "method": "static_instruction_artifact_check",
                    "input": {"path": "AGENTS.md", "sha256": FIXED_AGENTS_SHA256},
                    "checks": [{"id": "exists", "contains": "AGENTS.md"}],
                    "limitations": ["No behavior claim."],
                    "reproduction": ["Run the check."],
                    "unexpected": True,
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "case"):
                evaluation.load_cases(path)

    def test_case_validation_rejects_non_object_input_as_a_validation_error(self):
        raw = {
            "schema_version": 1,
            "cases": [
                {
                    "id": "bad",
                    "practice_id": "BP-001",
                    "claim": "scoped claim",
                    "scope": {"kind": "repository_root", "path": "AGENTS.md"},
                    "method": "static_instruction_artifact_check",
                    "input": "AGENTS.md",
                    "checks": [{"id": "exists", "contains": "AGENTS.md"}],
                    "limitations": ["No behavior claim."],
                    "reproduction": ["Run the check."],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "input"):
                evaluation.load_cases(path)


if __name__ == "__main__":
    unittest.main()
