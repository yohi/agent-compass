import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import compass
import evaluation


ROOT = Path(__file__).resolve().parents[1]
FIXED_AGENTS_SHA256 = "da9e09741ac4addf099de7c1b382eb986af74337701faae58f3291011c6a9f8d"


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
        return evaluation.run_case(
            "bp-001-root-agent-command-contract",
            ROOT,
            commit=self.current_commit(),
            environment=evaluation.current_environment(),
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

    def test_run_executes_local_artifact_check_without_claiming_effectiveness(self):
        evidence = self.evidence()
        self.assertEqual(evidence["execution_status"], "executed")
        self.assertEqual(evidence["result"], "supported")
        self.assertEqual(evidence["practice_id"], "BP-001")
        self.assertEqual(evidence["target_commit"], self.current_commit())
        self.assertEqual(evidence["environment"], evaluation.current_environment())
        self.assertEqual(evidence["input_sha256"], FIXED_AGENTS_SHA256)
        self.assertNotIn("model", evidence)
        self.assertNotIn(str(ROOT), json.dumps(evidence))

    def test_run_rejects_input_symlink_that_escapes_evaluation_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").symlink_to(ROOT / "AGENTS.md")
            commit = self.current_commit()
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
        self.assertEqual(result["target_commit"], self.current_commit())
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
        self.assertEqual(candidate["evidence"]["target_commit"], self.current_commit())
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
