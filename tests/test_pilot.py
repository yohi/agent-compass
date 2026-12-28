import copy
from contextlib import contextmanager, redirect_stdout
import hashlib
from http.client import HTTPMessage
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import evaluation
import pilot
from evaluation_test_helpers import reseal_with_unavailable_commit


class PilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = pilot.load_manifest()
        cls.registry = pilot.registry()

    def fixture(self):
        project = copy.deepcopy(self.manifest["projects"][0])
        case = copy.deepcopy(self.manifest["case"])
        raw = ("# Project\n- Preserve secrets.\n" + case["replace_before"] + "\n").encode()
        evidence = b"fixture evidence"
        project["blob"] = pilot.blob_sha(raw)
        case["evidence"]["blob"] = pilot.blob_sha(evidence)
        return project, case, raw, evidence

    @staticmethod
    def invoke_main(argv):
        try:
            return pilot.main(argv)
        except SystemExit as exc:
            return exc.code

    @staticmethod
    def runtime_observation_input():
        return {
            "schema_version": 1,
            "practice_id": "BP-002",
            "claim": (
                "A reported OpenCode session explicitly loaded the scoped Skill "
                "and returned its reusable instructions."
            ),
            "case_id": "bp-002-opencode-skill-load-observation",
            "harness_id": "opencode",
            "harness_version": "UNKNOWN",
            "harness_version_source": "unknown",
            "skill_id": "code-search",
            "skill_source_sha256": "a" * 64,
            "explicit_load": "observed",
            "trigger_info": "unknown",
            "permission_check": "not_checked",
            "scope": {
                "kind": "harness_skill",
                "harness_id": "opencode",
                "skill_id": "code-search",
            },
            "observed_at": "2026-12-28T09:00:00Z",
            "limitations": ["Reported only; not independently attested."],
        }

    def test_blob_and_variant(self):
        project, case, raw, _ = self.fixture()
        changed = pilot.variant(raw, case)
        self.assertEqual(changed, raw.replace(case["replace_before"].encode(),
                                              case["replace_after"].encode()))
        self.assertIn(b"Preserve secrets.", changed)
        self.assertIn(b"run all four commands fresh", changed)
        with self.assertRaises(ValueError):
            pilot.variant(b"no anchor", case)
        with self.assertRaises(ValueError):
            pilot.variant(raw + raw, case)

    def test_fetch_pinned_retries_transient_service_unavailable(self):
        project, _, raw, _ = self.fixture()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.geturl.return_value = (
            f"https://raw.githubusercontent.com/{project['repo']}/{project['commit']}/AGENTS.md"
        )
        response.read.return_value = raw
        opener = Mock()
        opener.open.side_effect = [
            HTTPError(
                "https://raw.githubusercontent.com/",
                503,
                "Service Unavailable",
                HTTPMessage(),
                io.BytesIO(b"temporary"),
            ),
            response,
        ]
        with (
            patch.object(pilot, "build_opener", return_value=opener),
            patch.object(pilot.time, "sleep"),
        ):
            result = pilot.fetch_pinned(project, "AGENTS.md", project["blob"])
        self.assertEqual(result, raw)
        self.assertEqual(opener.open.call_count, 2)

    def test_pinned_url_rejects_path_traversal_segments(self):
        project, _, _, _ = self.fixture()
        with self.assertRaisesRegex(ValueError, "invalid pinned URL path"):
            pilot.pinned_url(project, "../AGENTS.md")

    def test_real_auditor_profile_and_no_replace_claim(self):
        project, _, raw, _ = self.fixture()
        result = pilot.evaluate(project, raw, self.registry)
        self.assertEqual(result["input"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(result["verdict"], "NOT_ASSESSED")
        self.assertEqual(result["model_effectiveness"], "NOT_RUN")
        self.assertFalse(result["generic_draft"]["replacement_allowed"])
        with self.assertRaises(ValueError):
            pilot.evaluate(project, raw + b"changed", self.registry)

    def test_prepare_new_directory_only(self):
        project, case, raw, evidence = self.fixture()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "new"
            manifest = pilot.prepare(directory, project, case, raw, evidence)
            self.assertEqual((directory / "baseline.AGENTS.md").read_bytes(), raw)
            self.assertEqual((directory / "candidate.AGENTS.md").read_bytes(), pilot.variant(raw, case))
            self.assertEqual(manifest["execution_status"], "NOT_RUN")
            with self.assertRaises(FileExistsError):
                pilot.prepare(directory, project, case, raw, evidence)
            with self.assertRaises(ValueError):
                pilot.prepare(Path(tmp) / "invalid", project, case, raw, b"changed")
            self.assertFalse((Path(tmp) / "invalid").exists())

    def test_eval_list_is_offline_and_shows_case_identity(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertIsNone(self.invoke_main(["eval", "list"]))
        self.assertIn("bp-001-root-agent-command-contract", output.getvalue())
        self.assertIn("BP-001", output.getvalue())

    def test_eval_reports_command_evidence_without_claiming_reexecution(self):
        cases = evaluation.load_cases(pilot.ROOT / "registry/evaluation-cases.json")
        case = next(
            item for item in cases["cases"]
            if item["id"] == "bp-001-root-validation-command-execution-current-python"
        )
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=pilot.ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        test_command = (sys.executable, "-c", "print('fixed test fixture')")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.object(
                    evaluation,
                    "_command_checkout_state",
                    return_value=(pilot.ROOT.resolve(), commit, ""),
                ),
                patch.dict(
                    evaluation.COMMANDS,
                    {
                        "validate": test_command,
                        "render-check": test_command,
                        "unittest": test_command,
                    },
                ),
            ):
                evidence = evaluation._run_command_case(
                    case,
                    pilot.ROOT,
                    commit=commit,
                    environment=evaluation.current_environment(),
                    git_root=pilot.ROOT,
                )
            path = root / "evidence.json"
            path.write_text(json.dumps(evidence), encoding="utf-8")
            validation_output = io.StringIO()
            candidate_output = io.StringIO()
            with redirect_stdout(validation_output):
                self.assertIsNone(self.invoke_main(["eval", "validate", "--evidence", str(path)]))
            with redirect_stdout(candidate_output):
                self.assertIsNone(self.invoke_main(["eval", "candidate", "--evidence", str(path)]))
        validation = json.loads(validation_output.getvalue())
        candidate = json.loads(candidate_output.getvalue())
        self.assertTrue(validation["valid"])
        self.assertEqual(validation["evidence_kind"], "command_execution")
        self.assertEqual(validation["execution_attestation"], "unverified")
        self.assertEqual(validation["command_reexecution"], "not_performed")
        self.assertEqual(candidate["evidence_kind"], "command_execution")
        self.assertEqual(candidate["deterministic_reproduction"], "not_performed")
        self.assertEqual(candidate["execution_attestation"], "unverified")
        self.assertEqual(
            candidate["evidence"]["observations"][0]["execution_status"],
            "completed",
        )
        self.assertEqual(
            candidate["evidence"]["execution_attestation"],
            "unverified",
        )
        self.assertEqual(candidate["decision"], "no_change")
        self.assertFalse(candidate["automatic_write"])

    def test_eval_validate_does_not_claim_reproduction_for_nonexecuted_v1_static(self):
        cases = evaluation.load_cases(pilot.ROOT / "registry/evaluation-cases.json")
        case = next(
            item for item in cases["cases"]
            if item["id"] == "bp-001-root-agent-command-contract"
        )
        commit = "29ee7a9ef5b34c17d8c1c015c49a1ef2bf60a73a"
        evidence = {
            "schema_version": 1,
            "evaluation_id": "",
            "practice_id": case["practice_id"],
            "case_id": case["id"],
            "claim": case["claim"],
            "scope": case["scope"],
            "method": case["method"],
            "execution_status": "NOT_RUN",
            "result": "not_verified",
            "provenance": "local_execution",
            "target_commit": commit,
            "environment": evaluation.current_environment(),
            "input_sha256": case["input"]["sha256"],
            "case_sha256": evaluation._case_digest(case),
            "observations": [],
            "observations_sha256": evaluation._digest([]),
            "executed_at": "2026-12-28T09:00:00Z",
            "limitations": case["limitations"],
            "reproduction": case["reproduction"],
            "evidence_ref": "",
            "evidence_sha256": "",
        }
        evidence["evaluation_id"] = evaluation._evaluation_id(
            evidence["case_id"],
            evidence["target_commit"],
            evidence["input_sha256"],
            evidence["observations_sha256"],
            evidence["environment"],
        )
        evidence["evidence_ref"] = "local-evaluation:" + evidence["evaluation_id"]
        evidence["evidence_sha256"] = evaluation._evidence_digest(evidence)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            path.write_text(json.dumps(evidence), encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertIsNone(self.invoke_main([
                    "eval", "validate", "--evidence", str(path),
                ]))
        validation = json.loads(output.getvalue())
        self.assertTrue(validation["valid"])
        self.assertEqual(validation["evidence_kind"], "static_artifact")
        self.assertEqual(validation["deterministic_reproduction"], "not_performed")

    def test_eval_observe_wraps_closed_input_without_running_probe(self):
        observation = self.runtime_observation_input()
        with tempfile.TemporaryDirectory() as tmp:
            input_path = Path(tmp) / "input.json"
            output_path = Path(tmp) / "evidence.json"
            input_path.write_text(json.dumps(observation), encoding="utf-8")
            real_run = subprocess.run

            def git_run(args, **kwargs):
                if args == ["git", "status", "--porcelain"]:
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                return real_run(args, **kwargs)

            with (
                patch.object(pilot.subprocess, "run", side_effect=git_run),
                patch.object(evaluation, "_execute_command", side_effect=AssertionError("probe executed")),
            ):
                result = self.invoke_main([
                    "eval", "observe", "--input", str(input_path),
                    "--output", str(output_path),
                ])
            self.assertIsNone(result)
            evidence = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertEqual(evidence["provenance"], "reported_runtime_observation")
            self.assertEqual(evidence["execution_attestation"], "unverified")
            self.assertEqual(evidence["execution_status"], "UNKNOWN")

    def test_eval_observe_rejects_dirty_worktree_before_recording(self):
        observation = self.runtime_observation_input()
        with tempfile.TemporaryDirectory() as tmp:
            input_path = Path(tmp) / "input.json"
            output_path = Path(tmp) / "evidence.json"
            input_path.write_text(json.dumps(observation), encoding="utf-8")
            git_run, _ = self.mock_eval_run_git(status=" M registry/evaluation-cases.json\n")
            with (
                git_run,
                self.assertRaisesRegex(ValueError, "observation requires a clean worktree"),
                patch.object(evaluation, "record_runtime_observation") as record,
            ):
                self.invoke_main([
                    "eval", "observe", "--input", str(input_path),
                    "--output", str(output_path),
                ])
            record.assert_not_called()
            self.assertFalse(output_path.exists())

    @staticmethod
    def mock_eval_run_git(*, status=""):
        commit = "a" * 40
        registry = pilot.compass.load_registry()

        def run(args, **kwargs):
            if args == ["git", "rev-parse", "HEAD"]:
                stdout = commit + "\n"
            elif args == ["git", "status", "--porcelain"]:
                stdout = status
            else:
                raise AssertionError(f"unexpected subprocess command: {args}")
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

        @contextmanager
        def patched_git_and_registry():
            with (
                patch.object(pilot.compass, "load_registry", return_value=registry),
                patch.object(pilot.subprocess, "run", side_effect=run),
            ):
                yield

        return patched_git_and_registry(), commit

    def test_eval_run_prints_evidence_to_stdout(self):
        evidence = {
            "case_id": "bp-001-root-agent-command-contract",
            "target_commit": "a" * 40,
            "result": "supported",
        }
        git_run, commit = self.mock_eval_run_git()
        output = io.StringIO()
        with (
            git_run,
            patch.object(pilot.evaluation, "run_case", return_value=evidence) as run_case,
            redirect_stdout(output),
        ):
            self.assertIsNone(
                self.invoke_main(["eval", "run", "--case", evidence["case_id"]])
            )
        self.assertEqual(json.loads(output.getvalue()), evidence)
        run_case.assert_called_once_with(
            evidence["case_id"],
            pilot.ROOT,
            commit=commit,
            environment=evaluation.current_environment(),
        )

    def test_eval_run_rejects_dirty_worktree_before_running_case(self):
        git_run, _ = self.mock_eval_run_git(status=" M pilot.py\n")
        with (
            git_run,
            patch.object(pilot.evaluation, "run_case") as run_case,
            self.assertRaisesRegex(ValueError, "evaluation requires a clean worktree"),
        ):
            self.invoke_main([
                "eval", "run", "--case", "bp-001-root-agent-command-contract"
            ])
        run_case.assert_not_called()

    def test_eval_run_does_not_replace_existing_output_file(self):
        evidence = {
            "case_id": "bp-001-root-agent-command-contract",
            "target_commit": "a" * 40,
            "result": "supported",
        }
        git_run, _ = self.mock_eval_run_git()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            prior_contents = b"keep this existing evidence\n"
            path.write_bytes(prior_contents)
            with (
                git_run,
                patch.object(pilot.evaluation, "run_case", return_value=evidence),
                self.assertRaises(FileExistsError),
            ):
                self.invoke_main([
                    "eval", "run", "--case", evidence["case_id"],
                    "--output", str(path),
                ])
            self.assertEqual(path.read_bytes(), prior_contents)

    def test_eval_run_discards_command_evidence_if_checkout_changes_before_save(self):
        git_run, commit = self.mock_eval_run_git()
        evidence = {
            "schema_version": 2,
            "evidence_kind": "command_execution",
            "case_id": "bp-001-root-validation-command-execution-current-python",
            "target_commit": commit,
            "result": "supported",
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            with (
                git_run,
                patch.object(pilot.evaluation, "run_case", return_value=evidence),
                patch.object(
                    pilot.evaluation,
                    "_require_command_checkout",
                    side_effect=ValueError("command execution target commit differs from checkout HEAD"),
                ) as require_checkout,
                self.assertRaisesRegex(ValueError, "differs from checkout HEAD"),
            ):
                self.invoke_main([
                    "eval", "run", "--case", evidence["case_id"],
                    "--output", str(path),
                ])
            require_checkout.assert_called_once_with(pilot.ROOT, commit, pilot.ROOT)
            self.assertFalse(path.exists())

    def test_eval_candidate_validates_evidence_without_mutating_practices(self):
        current_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=pilot.ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        def completed_command(command_id):
            digest = hashlib.sha256(b"").hexdigest()
            return {
                "id": command_id,
                "command_id": command_id,
                "execution_status": "completed",
                "exit_code": 0,
                "elapsed_ms": 1,
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                "stdout_sha256": digest,
                "stderr_sha256": digest,
            }

        with (
            patch.object(
                evaluation,
                "_command_checkout_state",
                return_value=(pilot.ROOT.resolve(), current_commit, ""),
            ),
            patch.object(evaluation, "_execute_command", side_effect=completed_command),
        ):
            evidence = evaluation.run_case(
                "bp-001-root-validation-command-execution-current-python",
                pilot.ROOT,
                commit=current_commit,
                environment=evaluation.current_environment(),
                git_root=pilot.ROOT,
            )
        practices_file = pilot.ROOT / "registry/practices.json"
        model_selection_file = pilot.ROOT / "registry/model-selection.json"
        before_bytes = (practices_file.read_bytes(), model_selection_file.read_bytes())
        _, _, practices_before = pilot.compass.load_registry()
        before = copy.deepcopy(practices_before)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            path.write_text(json.dumps(evidence), encoding="utf-8")
            validation_output = io.StringIO()
            with redirect_stdout(validation_output):
                self.assertIsNone(
                    self.invoke_main(["eval", "validate", "--evidence", str(path)])
                )
            validation = json.loads(validation_output.getvalue())
            self.assertTrue(validation["valid"])
            self.assertEqual(validation["deterministic_reproduction"], "not_performed")
            self.assertEqual(validation["execution_attestation"], "unverified")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertIsNone(
                    self.invoke_main(["eval", "candidate", "--evidence", str(path)])
                )
        candidate = json.loads(output.getvalue())
        self.assertEqual(candidate["case_result"], "supported")
        self.assertEqual(candidate["decision"], "no_change")
        self.assertEqual(
            candidate["practice_local_eval"],
            pilot.compass.load_registry()[2]["BP-001"]["local_eval"],
        )
        self.assertNotIn("proposed_local_eval", candidate)
        self.assertFalse(candidate["automatic_write"])
        self.assertEqual(candidate["deterministic_reproduction"], "not_performed")
        self.assertEqual(candidate["execution_attestation"], "unverified")
        _, _, practices_after = pilot.compass.load_registry()
        self.assertEqual(practices_after, before)
        self.assertEqual(
            before_bytes, (practices_file.read_bytes(), model_selection_file.read_bytes())
        )

    def test_eval_validate_rejects_self_consistent_unavailable_commit(self):
        current_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=pilot.ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()
        digest = hashlib.sha256(b"").hexdigest()
        command_result = {
            "id": "validate",
            "command_id": "validate",
            "execution_status": "completed",
            "exit_code": 0,
            "elapsed_ms": 1,
            "stdout_bytes": 0,
            "stderr_bytes": 0,
            "stdout_sha256": digest,
            "stderr_sha256": digest,
        }
        with (
            patch.object(
                evaluation,
                "_command_checkout_state",
                return_value=(pilot.ROOT.resolve(), current_commit, ""),
            ),
            patch.object(evaluation, "_execute_command", return_value=command_result),
        ):
            evidence = evaluation.run_case(
                "bp-001-root-validation-command-execution-current-python",
                pilot.ROOT,
                commit=current_commit,
                environment=evaluation.current_environment(),
                git_root=pilot.ROOT,
            )
        reseal_with_unavailable_commit(evidence)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            path.write_text(json.dumps(evidence), encoding="utf-8")
            for command in ("validate", "candidate"):
                with self.subTest(command=command):
                    result = subprocess.run(
                        [
                            sys.executable, "pilot.py", "eval", command,
                            "--evidence", str(path),
                        ],
                        cwd=pilot.ROOT, text=True, capture_output=True,
                        check=False, timeout=10,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("target commit is unavailable", result.stderr)


if __name__ == "__main__":
    unittest.main()
