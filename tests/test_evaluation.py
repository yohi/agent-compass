import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

import compass

evaluation = None
if importlib.util.find_spec("evaluation"):
    import evaluation


ROOT = Path(__file__).resolve().parents[1]
FIXED_AGENTS_SHA256 = "da9e09741ac4addf099de7c1b382eb986af74337701faae58f3291011c6a9f8d"


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(evaluation, "evaluation module is not implemented")

    @classmethod
    def setUpClass(cls):
        cls.cases = (evaluation.load_cases(ROOT / "registry/evaluation-cases.json")
                     if evaluation is not None else None)
        _, _, cls.practices = compass.load_registry()

    def evidence(self):
        return evaluation.run_case(
            "bp-001-root-agent-command-contract",
            ROOT,
            commit="2040d6ea06c2d931a7fd2ecb8df37819848fb59b",
            environment={"python": "3.15.2", "os": "Linux"},
        )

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
        self.assertEqual(evidence["target_commit"], "2040d6ea06c2d931a7fd2ecb8df37819848fb59b")
        self.assertEqual(evidence["environment"], {"python": "3.15.2", "os": "Linux"})
        self.assertEqual(evidence["input_sha256"], FIXED_AGENTS_SHA256)
        self.assertNotIn("model", evidence)
        self.assertNotIn(str(ROOT), json.dumps(evidence))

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
        try:
            evaluation.validate_evidence(evidence, self.cases, self.practices)
        except Exception as exc:
            self.assertIsInstance(exc, ValueError)
        else:
            self.fail("invalid evaluation identity was accepted")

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
        self.assertEqual(candidate["proposed_local_eval"], "supported")
        self.assertFalse(candidate["automatic_write"])
        self.assertIn("evidence", candidate)
        self.assertEqual(
            candidate["evidence"]["target_commit"],
            "2040d6ea06c2d931a7fd2ecb8df37819848fb59b",
        )
        self.assertEqual(
            candidate["evidence"]["claim"],
            "The repository root AGENTS.md contains the declared local validation commands.",
        )
        self.assertEqual(candidate["evidence"]["scope"]["path"], "AGENTS.md")
        self.assertNotIn(str(ROOT), json.dumps(candidate))
        self.assertEqual(self.practices["BP-001"], before)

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
