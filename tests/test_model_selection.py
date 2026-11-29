import copy
import json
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

    def test_export_matrix_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            build_site.build(out)
            public = json.loads((out / "api/v1/model-selection.json").read_text())
            self.assertEqual(public, m.snapshot(self.data))
            self.assertEqual(public["matrix"]["review"], [])
            manifest = json.loads((out / "api/v1/manifest.json").read_text())
            self.assertIn("api/v1/model-selection.json", manifest["files"])
            self.assertIn("skills/agent-compass-model-selection/SKILL.md", manifest["files"])
            self.assertIn("model-selection.json", (out / "llms.ja.txt").read_text())
