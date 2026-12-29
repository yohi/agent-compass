import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest

import agent_exports
import build_site


class AgentExportsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.site = Path(cls.tmp.name) / "site"
        cls.metadata = build_site.build(cls.site, strict_history=False)
        cls.manifest = cls.read("api/v1/manifest.json")

    @classmethod
    def read(cls, path):
        return json.loads((cls.site / path).read_text(encoding="utf-8"))

    def test_published_model_variable_allowlist_is_explicit(self):
        self.assertEqual(agent_exports.PUBLISHED_MODEL_VARIABLES, frozenset({
            "GEMINI_CLASSIFY_MODEL",
            "GEMINI_ANALYZE_MODEL",
            "GEMINI_COMPLEX_MODEL",
            "GEMINI_ALTERNATE_MODEL",
            "NVIDIA_PRIMARY_MODEL",
            "NVIDIA_FALLBACK_MODEL",
            "OPENROUTER_MODEL",
            "GROQ_MODEL",
        }))

    def test_model_variable_environment_uses_only_explicit_nonempty_names(self):
        variables = build_site.model_variables_from_environment({
            "PAGES_MODEL_GEMINI_CLASSIFY_MODEL": "gemini-classify",
            "PAGES_MODEL_GEMINI_ANALYZE_MODEL": "",
            "PAGES_MODEL_NVIDIA_PRIMARY_MODEL": "moonshotai/kimi",
            "PAGES_MODEL_OPENROUTER_API_KEY": "must-not-be-read",
            "OTHER_SETTING": "must-not-be-read",
        })

        self.assertEqual(variables, {
            "GEMINI_CLASSIFY_MODEL": "gemini-classify",
            "NVIDIA_PRIMARY_MODEL": "moonshotai/kimi",
        })

    def test_model_variable_environment_trims_values_and_omits_whitespace_only(self):
        variables = build_site.model_variables_from_environment({
            "PAGES_MODEL_GEMINI_CLASSIFY_MODEL": "  gemini-classify  ",
            "PAGES_MODEL_GROQ_MODEL": " \t ",
        })

        self.assertEqual(variables, {
            "GEMINI_CLASSIFY_MODEL": "gemini-classify",
        })

    def test_manifest_and_file_identities(self):
        m = self.manifest
        self.assertIn("api/v1/changelog.json", m["files"])
        self.assertIn("changelog.html", m["files"])
        self.assertEqual(m["registry_sha256"], self.metadata["registry_sha256"])
        self.assertEqual(m["counts"]["targets"], len(self.metadata["targets"]))
        for path, record in m["files"].items():
            raw = (self.site / path).read_bytes()
            self.assertEqual(record["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(record["bytes"], len(raw))
        for name in ("llms.txt", "llms.ja.txt"):
            content = (self.site / name).read_text()
            for path in re.findall(re.escape(agent_exports.BASE_URL) + r"([^)\s]*)\)", content):
                self.assertTrue((self.site / path).exists(), path)

    def test_model_variable_endpoint_allowlists_values_and_manifest_identity(self):
        variables = {
            "GEMINI_ANALYZE_MODEL": '  model "alpha"\nnext  ',
            "GROQ_MODEL": "openai/gpt-oss-120b",
            "OPENROUTER_MODEL": " \t ",
            "GEMINI_COMPLEX_MODEL": "",
            "OPENROUTER_API_KEY": "must-not-be-published",
            "UNRELATED_SETTING": "also-hidden",
        }
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "site"
            build_site.build(site, model_variables=variables, strict_history=False)
            endpoint_path = "api/v1/model-variables.json"
            raw = (site / endpoint_path).read_bytes()
            endpoint = json.loads(raw)
            manifest = json.loads(
                (site / "api/v1/manifest.json").read_text(encoding="utf-8"),
            )

        self.assertEqual(endpoint, {
            "schema_version": 1,
            "variables": {
                "GEMINI_ANALYZE_MODEL": 'model "alpha"\nnext',
                "GROQ_MODEL": "openai/gpt-oss-120b",
            },
        })
        self.assertEqual(manifest["files"][endpoint_path]["bytes"], len(raw))
        self.assertEqual(
            manifest["files"][endpoint_path]["sha256"],
            hashlib.sha256(raw).hexdigest(),
        )

    def test_exact_scopes_and_complete_evidence(self):
        m = self.manifest
        expected = {p["id"]: p for p in self.metadata["practices"]}
        all_ids = set()
        for target in m["targets"]:
            scoped = self.read(target["json"])
            key = target["id"]
            ids = {p["id"] for p in scoped["practices"]}
            self.assertEqual(ids, {pid for pid, p in expected.items() if p["target"] == key})
            self.assertEqual(target["practice_count"], len(ids))
            self.assertEqual(scoped["registry_sha256"], m["registry_sha256"])
            sources = {s["id"]: s for s in scoped["sources"]}
            for lang, path in target["markdown"].items():
                md = (self.site / path).read_text()
                self.assertEqual(set(re.findall(r"^## (BP-\d+) —", md, re.M)), ids)
                for p in scoped["practices"]:
                    self.assertIn(p[lang], md)
                    self.assertIn(p["status"], md)
                    self.assertIn(p["local_eval"], md)
                    self.assertIn(p["scope"], md)
                    for sid in p["evidence"]:
                        self.assertIn(sources[sid]["url"], md)
            all_ids.update(ids)
        self.assertEqual(all_ids, set(expected))
        self.assertEqual(self.read("api/v1/targets/kimi-k2.8-preview.json")["practices"], [])

    def test_suspended_source_is_exported_separately_from_historical_practice_evidence(self):
        sources = {row["id"]: row for row in self.read("api/v1/sources.json")["sources"]}
        cursor = sources["cursor-rules"]
        self.assertEqual(cursor["monitoring"]["status"], "suspended")
        self.assertEqual(
            cursor["monitoring"]["reason"],
            "cross-host redirect outside the approved source boundary",
        )
        bp012 = next(row for row in self.metadata["practices"] if row["id"] == "BP-012")
        self.assertIn("cursor-rules", bp012["evidence"])
        cursor_target = next(
            row for row in self.read("api/v1/targets.json")["targets"]
            if row["id"] == "cursor"
        )
        english = (self.site / cursor_target["markdown"]["en"]).read_text(encoding="utf-8")
        japanese = (self.site / cursor_target["markdown"]["ja"]).read_text(encoding="utf-8")
        self.assertIn("monitoring suspended; historical evidence", english)
        self.assertIn("監視停止中・履歴上の根拠", japanese)
        app = (self.site / "app.js").read_text(encoding="utf-8")
        self.assertIn("Monitoring suspended: ", app)
        self.assertIn("suspended; historical evidence", app)

    def test_full_and_generator_index(self):
        ids = {p["id"] for p in self.metadata["practices"]}
        for path in ("llms-full.txt", "llms-full.ja.txt"):
            text = (self.site / path).read_text()
            self.assertEqual(set(re.findall(r"^## (BP-\d+) —", text, re.M)), ids)
        idx = self.read("api/v1/generator.json")
        self.assertEqual(idx["profiles"], self.metadata["profiles"])
        self.assertIn("opencode|kimi-k3|superpowers|ja", idx["profiles"])
        self.assertEqual(self.read("api/v1/practices.json")["practices"], self.metadata["practices"])
        self.assertEqual(self.read("api/v1/sources.json")["sources"], self.metadata["sources"])

    def test_skill_package_and_reproducibility(self):
        skill = self.site / "skills/agent-compass/SKILL.md"
        text = skill.read_text()
        self.assertTrue(text.startswith("---\nname: agent-compass\ndescription: "))
        for path in re.findall(r"\]\((references/[^)]+)\)", text):
            self.assertTrue((skill.parent / path).is_file())
        expected = {
            f"skills/{name}/{path}"
            for name, paths in agent_exports.SKILL_PACKAGES.items() for path in paths
        }
        actual = {p.relative_to(self.site).as_posix() for p in (self.site / "skills").rglob("*")
                  if p.is_file()}
        self.assertEqual(actual, expected)
        self.assertEqual({p for p in self.manifest["files"] if p.startswith("skills/")}, expected)
        for path in expected:
            self.assertEqual((self.site / path).read_bytes(),
                             (agent_exports.ROOT / path).read_bytes())
        for lang in ("llms.txt", "llms.ja.txt"):
            index = (self.site / lang).read_text()
            for name in agent_exports.SKILL_PACKAGES:
                self.assertIn(f"skills/{name}/SKILL.md", index)
        other = Path(self.tmp.name) / "repeat"
        build_site.build(other, strict_history=False)
        self.assertEqual((self.site / "api/v1/manifest.json").read_bytes(),
                         (other / "api/v1/manifest.json").read_bytes())

    def test_no_implicit_family_or_framework(self):
        ids = {r["id"]: r for r in self.manifest["targets"]}
        self.assertEqual(ids["kimi-k3"]["markdown"]["en"], "knowledge/models/kimi-k3.md")
        self.assertEqual(ids["kimi"]["markdown"]["en"], "knowledge/families/kimi.md")
        self.assertEqual(ids["superpowers"]["markdown"]["en"], "knowledge/frameworks/superpowers.md")
        self.assertEqual(ids["common"]["markdown"]["en"], "knowledge/common.md")
        self.assertEqual(ids["opencode"]["markdown"]["en"], "knowledge/harnesses/opencode.md")


if __name__ == "__main__":
    unittest.main()
