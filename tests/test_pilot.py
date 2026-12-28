import copy
from contextlib import redirect_stdout
import hashlib
from http.client import HTTPMessage
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import evaluation
import pilot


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
            self.assertTrue(json.loads(validation_output.getvalue())["valid"])
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertIsNone(
                    self.invoke_main(["eval", "candidate", "--evidence", str(path)])
                )
        candidate = json.loads(output.getvalue())
        self.assertEqual(candidate["proposed_local_eval"], "supported")
        self.assertFalse(candidate["automatic_write"])
        _, _, practices_after = pilot.compass.load_registry()
        self.assertEqual(practices_after, before)
        self.assertEqual(
            before_bytes, (practices_file.read_bytes(), model_selection_file.read_bytes())
        )


if __name__ == "__main__":
    unittest.main()
