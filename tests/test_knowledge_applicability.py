import unittest

from knowledge_applicability import permits


class ApplicabilityTests(unittest.TestCase):
    def setUp(self):
        self.targets = {
            "common": {"id": "common", "kind": "common", "name": "Shared conventions"},
            "claude": {"id": "claude", "kind": "family", "name": "Claude"},
            "claude-code": {"id": "claude-code", "kind": "harness", "name": "Claude Code"},
            "codex": {"id": "codex", "kind": "harness", "name": "Codex"},
        }
        self.source = {"id": "fixture", "target": "claude", "publisher": "Anthropic"}

    def test_general_agent_guidance_and_vendor_specific_guidance_are_distinct(self):
        self.assertTrue(permits(
            self.source, "common", self.targets,
            "Agents use event-driven scheduling to handle external events.",
            "General agent architectures", "Use event-driven scheduling.",
        ))
        self.assertTrue(permits(
            self.source, "claude-code", self.targets,
            "Claude Code settings enable permission isolation.",
            "Claude Code configurations", "Configure Claude Code permissions.",
        ))

    def test_unknown_target_unsupported_generalization_and_wrong_vendor_are_rejected(self):
        for target, quote, scope, recommendation in (
            ("unknown", "Agents use scheduling for tasks.", "Agent systems", "Schedule tasks."),
            ("common", "Set Claude Code permissions to isolate tool use.",
             "All agents", "Configure permissions."),
            ("common", "It is useful for applications.", "All agents", "Use this approach."),
            ("common", "Agents use event-driven scheduling for events.", "All agents",
             "Use Claude Code settings."),
            ("codex", "Codex settings control permissions.", "Codex", "Configure Codex."),
        ):
            with self.subTest(target=target, quote=quote):
                self.assertFalse(permits(self.source, target, self.targets, quote, scope, recommendation))

    def test_unhashable_target_is_rejected_without_raising(self):
        self.assertFalse(permits(
            self.source, ["claude"], self.targets,
            "Claude settings configure permissions.", "Claude settings",
            "Configure Claude settings.",
        ))

    def test_vendor_specific_japanese_recommendation_cannot_be_common(self):
        self.assertFalse(permits(
            self.source, "common", self.targets,
            "Agents use event-driven scheduling to handle external events.",
            "General agent architectures", "Use event-driven scheduling.",
            "Claude Codeの設定を変更する。",
        ))
        common_source = {**self.source, "target": "common"}
        self.assertFalse(permits(
            common_source, "common", self.targets, "Configure Claude Code settings for agents.",
            "General agent architectures", "Use agent permissions.",
        ))

    def test_same_publisher_target_still_requires_specific_evidence(self):
        self.assertFalse(permits(
            self.source, "claude", self.targets,
            "Agents use event-driven scheduling for external events.",
            "Claude API usage", "Use scheduling.",
        ))
