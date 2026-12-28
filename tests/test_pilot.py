import copy
from contextlib import redirect_stdout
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

    @staticmethod
    def mock_eval_run_git(*, status=""):
        commit = "a" * 40

        def run(args, **kwargs):
            if args == ["git", "rev-parse", "HEAD"]:
                stdout = commit + "\n"
            elif args == ["git", "status", "--porcelain"]:
                stdout = status
            else:
                raise AssertionError(f"unexpected subprocess command: {args}")
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

        return patch.object(pilot.subprocess, "run", side_effect=run), commit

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

    def test_eval_candidate_validates_evidence_without_mutating_practices(self):
        evidence = evaluation.run_case(
            "bp-001-root-agent-command-contract",
            pilot.ROOT,
            commit=subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=pilot.ROOT,
                text=True,
                capture_output=True,
                check=True,
            ).stdout.strip(),
            environment=evaluation.current_environment(),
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
            self.assertEqual(validation["deterministic_reproduction"], "verified")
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
        self.assertEqual(candidate["deterministic_reproduction"], "verified")
        self.assertEqual(candidate["execution_attestation"], "unverified")
        _, _, practices_after = pilot.compass.load_registry()
        self.assertEqual(practices_after, before)
        self.assertEqual(
            before_bytes, (practices_file.read_bytes(), model_selection_file.read_bytes())
        )

    def test_eval_validate_rejects_self_consistent_unavailable_commit(self):
        evidence = evaluation.run_case(
            "bp-001-root-agent-command-contract",
            pilot.ROOT,
            commit=subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=pilot.ROOT, text=True,
                capture_output=True, check=True,
            ).stdout.strip(),
            environment=evaluation.current_environment(),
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
