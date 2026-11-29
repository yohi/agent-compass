import copy
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest

import build_site
import model_selection as m


class ModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self.data = m.load()

    def test_exact_candidates_not_ranked(self):
        result = m.select(self.data, "long-horizon-coding",
                          ["kimi-k2.7-code", "kimi-k3", "glm-5.3-flash", "kimi"], True, "2026-11-29")
        self.assertEqual(result["comparison"], "NOT_COMPARABLE")
        self.assertIsNone(result["ranking"])
        by_id = {r["model_id"]: r for r in result["results"]}
        self.assertEqual(by_id["kimi-k2.7-code"]["status"], "CONDITIONAL")
        self.assertEqual(by_id["kimi-k3"]["status"], "CONDITIONAL")
        self.assertEqual(by_id["glm-5.3-flash"]["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(by_id["kimi"]["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(by_id["kimi-k2.7-code"]["evidence"][0]["publisher"], "Moonshot AI")

    def test_no_evidence_no_recommendation(self):
        for task, available, confirmed, today in [
            ("review", ["gpt-6.2-astra"], True, "2026-11-29"),
            ("implementation", ["gpt-6.2-sol"], False, "2026-11-29"),
            ("implementation", ["gpt-6.2-sol"], True, "2027-02-28"),
            ("implementation", ["gpt-6.2-sol"], True, "2026-11-28"),
            ("implementation", [], True, "2026-11-29"),
        ]:
            with self.subTest(task=task, today=today, confirmed=confirmed):
                result = m.select(self.data, task, available, confirmed, today)
                self.assertEqual(result["status"], "INSUFFICIENT_EVIDENCE")
                self.assertTrue(all(not r["evidence"] for r in result["results"]))
        with self.assertRaises(ValueError):
            m.select(self.data, "invented", [], True)

    def test_reject_unapproved_source_and_inherited_evidence(self):
        for field, value in [("url", "https://example.com/rank"), ("publisher", "Anonymous"),
                             ("model_ids", ["kimi-k3"]), ("expires", "2030-01-01")]:
            data = copy.deepcopy(self.data)
            data["sources"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                m.validate(data)
        for field, value in [("model", "kimi-k3"), ("source", "invented"),
                             ("kind", "independent_benchmark"), ("tasks", ["invented"])]:
            data = copy.deepcopy(self.data)
            data["evidence"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                m.validate(data)

    def test_reject_unadmitted_measurement_and_duplicate(self):
        data = copy.deepcopy(self.data)
        data["evaluations"] = [{"model": "kimi-k3", "score": 99}]
        with self.assertRaises(ValueError):
            m.validate(data)
        data = copy.deepcopy(self.data)
        data["evidence"].append({**data["evidence"][0], "id": "MS-999"})
        with self.assertRaises(ValueError):
            m.validate(data)

    def test_closed_input_schema_and_derived_fields(self):
        records = (("registry", None), ("policy", None), ("tasks", 0), ("models", 0),
                   ("sources", 0), ("evidence", 0), ("benchmarks", 0))
        for field, index in records:
            for unknown in ("score", "ranking_extra", "matrix", "selection_sha256", "unknown"):
                data = copy.deepcopy(self.data)
                record = data if field == "registry" else data[field] if index is None else data[field][index]
                record[unknown] = {"unapproved": 99}
                with self.subTest(field=field, unknown=unknown), self.assertRaises(ValueError):
                    m.snapshot(data)
        for field in ("score", "ranking"):
            data = copy.deepcopy(self.data)
            data["evidence"][0][field] = 100
            with self.subTest(field=field), self.assertRaises(ValueError):
                m.validate(data)
        for field, index in records:
            data = copy.deepcopy(self.data)
            record = data if field == "registry" else data[field] if index is None else data[field][index]
            del record[next(iter(record))]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                m.validate(data)
        self.assertEqual(m.validate(self.data), self.data)

    def test_nested_unapproved_fields_are_rejected(self):
        for collection, field in [("policy", "admission"), ("tasks", "ja"), ("models", "name"),
                                  ("sources", "model_ids"), ("evidence", "tasks"),
                                  ("evidence", "effort"), ("benchmarks", "limitations"),
                                  ("benchmarks", "version"), ("benchmarks", "license")]:
            data = copy.deepcopy(self.data)
            row = data[collection] if collection == "policy" else data[collection][0]
            row[field] = {"score": 100}
            with self.subTest(collection=collection, field=field), self.assertRaises(ValueError):
                m.validate(data)

    def test_export_matrix_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            build_site.build(out)
            public = json.loads((out / "api/v1/model-selection.json").read_text())
            self.assertEqual(public, m.snapshot(self.data))
            expected = hashlib.sha256(json.dumps(
                self.data, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            self.assertEqual(public["selection_sha256"], expected)
            self.assertEqual(m.select(self.data, "review", [], today="2026-11-29")["selection_sha256"],
                             expected)
            cli = subprocess.run([sys.executable, str(m.ROOT / "model_selection.py"), "--task", "review"],
                                 cwd=m.ROOT, capture_output=True, text=True, check=True, timeout=15)
            self.assertEqual(json.loads(cli.stdout)["selection_sha256"], expected)
            self.assertEqual(public["matrix"]["review"], [])
            manifest = json.loads((out / "api/v1/manifest.json").read_text())
            raw = (out / "api/v1/model-selection.json").read_bytes()
            self.assertEqual(manifest["files"]["api/v1/model-selection.json"],
                             {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            self.assertIn("skills/agent-compass-model-selection/SKILL.md", manifest["files"])
            self.assertIn("model-selection.json", (out / "llms.ja.txt").read_text())


class ModelSelectionWebTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "existing Node.js runtime unavailable")
    def test_web_selection_and_existing_web_suite(self):
        result = subprocess.run(["node", "--test", "tests/test_web.cjs",
                                 "tests/test_model_selection_web.cjs"],
                                cwd=m.ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # The CI log records the actual Node test count; failure is not hidden.
        print(result.stdout, end="")
