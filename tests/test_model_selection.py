import copy
from contextlib import redirect_stdout
import hashlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import build_site
import model_selection as m


def legacy_v1(value):
    result = copy.deepcopy(value)
    result["schema_version"] = 1
    for source in result["sources"]:
        for field in (
            "verification_state", "last_attempt_at", "last_error",
            "trust_anchor_id", "observed_link",
        ):
            source.pop(field, None)
    for evidence in result["evidence"]:
        for field in (
            "state", "state_reason", "source_sha256", "evidence_locator",
        ):
            evidence.pop(field, None)
    return result


AS_OF = "2026-12-04"
FIXTURE_CONTENT = "Synthetic primary-source text for an exact selection locator."


def active_registry_fixture(value):
    data = copy.deepcopy(value)
    source = next(row for row in data["sources"] if row["id"] == "openai-selection")
    evidence = next(row for row in data["evidence"] if row["id"] == "MS-003")
    source_hash = hashlib.sha256(FIXTURE_CONTENT.encode("utf-8")).hexdigest()
    source.update({
        "verification_state": "ACTIVE",
        "content_sha256": source_hash,
        "inspected": AS_OF,
        "expires": "2027-03-04",
        "last_attempt_at": AS_OF + "T12:00:00Z",
        "last_error": None,
    })
    evidence.update({
        "reviewed": AS_OF,
        "state": "ACTIVE",
        "state_reason": None,
        "source_sha256": source_hash,
        "evidence_locator": {
            "unit": "unicode-codepoint",
            "start": 0,
            "end": len(FIXTURE_CONTENT),
            "excerpt_sha256": source_hash,
        },
    })
    return m.validate(data)


class ModelSelectionTests(unittest.TestCase):
    def test_public_build_rejects_stale_date_before_creating_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "site"
            with patch.object(m, "_today_utc", side_effect=lambda day: m.day(day or "2026-12-06")):
                with self.assertRaisesRegex(ValueError, "public build date"):
                    build_site.build(output, today_utc="2026-12-05", public_build=True)
            self.assertFalse(output.exists())

    def setUp(self):
        self.internal = m.load()
        self.data = legacy_v1(self.internal)

    def _discovery_registry(self):
        """A v2 preview plus one fully verified discovery-indexed source."""
        data = copy.deepcopy(self.internal)
        model_id = "gpt-6-astra"
        target = m._registered_targets().get(model_id)
        m.require(target is not None and target.get("kind") == "model"
                  and isinstance(target.get("name"), str), "fixture target")
        source_id = "openai-gpt-6-astra"
        text = "Synthetic model card body for the discovery fixture."
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        data["models"].append({
            "id": model_id,
            "family": "OpenAI GPT",
            "name": target["name"],
        })
        data["sources"].append({
            "id": source_id,
            "publisher": "OpenAI",
            "url": "https://developers.openai.com/api/docs/models/gpt-6-astra",
            "model_ids": [model_id],
            "kind": "official_recommendation",
            "inspected": AS_OF,
            "expires": "2027-03-04",
            "content_sha256": content_hash,
            "verification_state": "ACTIVE",
            "last_attempt_at": AS_OF + "T00:00:00Z",
            "last_error": None,
            "trust_anchor_id": "openai-models",
            "observed_link": "https://developers.openai.com/api/docs/models/gpt-6-astra",
        })
        data["evidence"].append({
            "id": "MS-013",
            "source": source_id,
            "model": model_id,
            "tasks": ["implementation"],
            "kind": "official_recommendation",
            "locator": "synthetic official model guide",
            "ja": "合成された公式のモデル解説。",
            "en": "Synthetic official model guidance.",
            "effort": "medium",
            "limitations": "No independent performance or compatibility claim.",
            "reviewed": AS_OF,
            "state": "ACTIVE",
            "state_reason": None,
            "source_sha256": content_hash,
            "evidence_locator": {
                "unit": "unicode-codepoint",
                "start": 0,
                "end": len(text),
                "excerpt_sha256": content_hash,
            },
        })
        return m.validate(data)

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

    def test_v1_projection_publishes_only_legacy_contract_sources(self):
        # One legacy source re-verified ACTIVE plus one fully verified
        # discovery-indexed source: only the legacy contract participates in
        # the public projection, sources and evidence together.
        data = active_registry_fixture(self._discovery_registry())
        projected = m.project_v1(data, AS_OF)
        source_ids = [row["id"] for row in projected["sources"]]
        self.assertNotIn("openai-gpt-6-astra", source_ids)
        self.assertEqual(
            [(row["id"], row["source"]) for row in projected["evidence"]],
            [("MS-003", "openai-selection")],
        )
        self.assertEqual(sorted(source_ids), sorted(
            {row["id"] for row in self.internal["sources"]}
        ))

    def test_known_model_catalog_identity_survives_expired_evidence(self):
        # Legacy evidence for gpt-6.2-sol expired by 2027-02-28: no
        # recommendation, but the known catalog identity must remain visible.
        result = m.select(self.data, "implementation", ["gpt-6.2-sol"], True, "2027-02-28")
        self.assertEqual(result["results"][0]["model"], next(
            row for row in self.data["models"] if row["id"] == "gpt-6.2-sol"
        ))
        self.assertEqual(result["results"][0]["evidence"], [])

    def test_validation_resolves_target_data_once_per_snapshot(self):
        data = self._discovery_registry()
        calls = []
        real = m._registered_targets
        with patch.object(m, "_registered_targets",
                          side_effect=lambda root=m.ROOT: (
                              calls.append("targets"), real(root),
                          )[1]):
            m.validate(data)
            self.assertEqual(len(calls), 1)
            calls.clear()
            m.project_v1(data, AS_OF)
            self.assertEqual(len(calls), 1)
            calls.clear()
            with patch.object(m, "load", return_value=data):
                result = m.select(data, "implementation", [self.data["models"][1]["id"]],
                                  True, AS_OF)
        # Each API operation has one target snapshot, rather than one read
        # per model row during validation.
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["as_of"], AS_OF)

    def test_v1_compatibility_fixtures_stay_pre_v2_inputs(self):
        fixture = json.loads(
            (m.ROOT / "tests/fixtures/model-selection-v1.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(fixture["schema_version"], 1)
        for source in fixture["sources"]:
            self.assertNotIn("verification_state", source)
            self.assertNotIn("trust_anchor_id", source)
            self.assertIsNone(source["content_sha256"])
        for evidence in fixture["evidence"]:
            self.assertNotIn("state", evidence)
            self.assertNotIn("source_sha256", evidence)
            self.assertNotIn("evidence_locator", evidence)
        m.validate(fixture)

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
            build_site.build(out, strict_history=False)
            public = json.loads((out / "api/v1/model-selection.json").read_text())
            self.assertEqual(public, m.snapshot(self.internal))
            expected = m.snapshot(self.internal)["selection_sha256"]
            self.assertEqual(public["selection_sha256"], expected)
            self.assertEqual(m.select(self.internal, "review", [], today="2026-12-05")["selection_sha256"],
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

    def test_public_export_and_cli_share_injected_utc_projection(self):
        data = active_registry_fixture(self.internal)
        expected = m.snapshot(data, AS_OF)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            with patch.object(m, "load", return_value=data):
                metadata = build_site.build(out, today_utc=AS_OF, strict_history=False)
            api = json.loads((out / "api/v1/model-selection.json").read_text())
            self.assertEqual(api, expected)
            self.assertEqual(metadata["model_selection"], expected)

        cli_output = io.StringIO()
        with patch.object(m, "load", return_value=data), redirect_stdout(cli_output):
            m.main(
                ["--task", "implementation", "--available", "gpt-6.2-sol",
                 "--constraints-confirmed"],
                today_utc=AS_OF,
            )
        cli = json.loads(cli_output.getvalue())
        self.assertEqual(cli["as_of"], AS_OF)
        self.assertEqual(cli["results"][0]["status"], "CONDITIONAL")
        self.assertEqual([row["id"] for row in cli["results"][0]["evidence"]], ["MS-003"])
        self.assertEqual(cli["selection_sha256"], expected["selection_sha256"])

    def test_selection_docs_and_skill_distinguish_internal_v2_from_public_v1(self):
        docs = (m.ROOT / "docs/MODEL_SELECTION.md").read_text(encoding="utf-8")
        skill = (
            m.ROOT / "skills/agent-compass-model-selection/SKILL.md"
        ).read_text(encoding="utf-8")
        docs_contract = " ".join(docs.lower().split())

        self.assertIn("uses strict schema v2", docs_contract)
        self.assertIn("public v1", docs_contract)
        self.assertIn("unverified", docs_contract)
        self.assertIn("does not fabricate verification", docs_contract)
        self.assertIn("today's UTC date", skill)
        self.assertIn("INSUFFICIENT_EVIDENCE", skill)


class ModelSelectionWebTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "existing Node.js runtime unavailable")
    def test_web_selection_and_existing_web_suite(self):
        result = subprocess.run(["node", "--test", "tests/test_web.cjs",
                                 "tests/test_model_selection_web.cjs"],
                                cwd=m.ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # The CI log records the actual Node test count; failure is not hidden.
        print(result.stdout, end="")
