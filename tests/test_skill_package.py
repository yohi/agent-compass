from pathlib import Path
import re
import unittest

import agent_exports


class SkillPackageTests(unittest.TestCase):
    def test_manifestless_skill_contract(self):
        root = Path(__file__).resolve().parents[1] / "skills"
        expected = {
            "agent-compass": {"SKILL.md", "references/usage.md",
                              "references/selection-rules.md", "references/evidence-policy.md"},
            "agent-compass-agents-md": {"SKILL.md"},
            "agent-compass-model-selection": {"SKILL.md"},
        }
        self.assertEqual(set(p.name for p in root.iterdir()), set(expected))
        self.assertEqual({k: set(v) for k, v in agent_exports.SKILL_PACKAGES.items()}, expected)
        for name, files in expected.items():
            with self.subTest(skill=name):
                package = root / name
                actual = {p.relative_to(package).as_posix() for p in package.rglob("*") if p.is_file()}
                self.assertEqual(actual, files)
                for path in package.rglob("*"):
                    self.assertFalse(path.is_symlink())
                skill = (package / "SKILL.md").read_text(encoding="utf-8")
                self.assertTrue(skill.startswith(f"---\nname: {name}\ndescription: "))
                self.assertRegex(skill, r"(?m)^description: .{1,1024}$")
                self.assertLess(len(skill.splitlines()), 100)
                links = set(re.findall(r"\]\((references/[^)]+)\)", skill))
                self.assertEqual(links, files - {"SKILL.md"})
                for link in links:
                    self.assertTrue((package / link).is_file())

    def test_distinct_purposes_and_shared_public_references(self):
        root = Path(__file__).resolve().parents[1] / "skills"
        general = (root / "agent-compass/SKILL.md").read_text()
        specialized = (root / "agent-compass-agents-md/SKILL.md").read_text()
        self.assertIn("implementation", general.splitlines()[2])
        self.assertIn("tool calling", general.splitlines()[2])
        self.assertIn("AGENTS.md", specialized.splitlines()[2])
        self.assertIn("not routine implementation", specialized.splitlines()[2])
        self.assertIn("need not be installed", specialized)
        for text in (general, specialized):
            for path in re.findall(re.escape(agent_exports.BASE_URL) + r"(skills/[^)\s]+)\)", text):
                self.assertTrue((root.parent / path).is_file(), path)
            self.assertNotRegex(text, r"\bBP-\d+\b")


if __name__ == "__main__":
    unittest.main()
