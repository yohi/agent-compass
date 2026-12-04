import copy
import json
import unittest

from knowledge_curator import build_curator_prompt, curator_payload_for, parse_decisions
from knowledge_types import revision_digest


def candidate():
    source_hash = "b" * 64
    return {
        "schema_version": 1,
        "candidate_id": "a" * 64,
        "revision": 1,
        "type": "PRACTICE_ADD",
        "operation_kind": "SEMANTIC",
        "target": "common",
        "source_id": "official-docs",
        "source_sha256": source_hash,
        "evidence": [{
            "source_id": "official-docs",
            "source_sha256": source_hash,
            "locator": {
                "unit": "unicode-codepoint",
                "start": 10,
                "end": 34,
                "excerpt_sha256": "c" * 64,
            },
        }],
        "proposed": {
            "en": "Fixture guidance.",
            "ja": "検証用の指針。",
            "scope": "Synthetic fixture only.",
        },
        "expected_record_digest": None,
        "dependencies": [],
        "risk": "LOW",
        "state": "VALIDATED",
        "attempts": {
            "extraction": 1,
            "curation": 0,
            "recovery": 0,
            "revision": 0,
            "evidence": 0,
        },
        "provenance": {
            "origin": "synthetic",
            "source_snapshot": {
                "sha256": source_hash,
                "chunk": {"start": 0, "end": 64},
            },
            "registry_sha256": "d" * 64,
            "checked_at": "2026-12-04T00:00:00Z",
            "model_route": {"provider": "fixture", "model": "fixture-only"},
            "parent_revision_digest": None,
        },
    }


def decision_for(value, verdict="ADOPT", semantic_risk="LOW", risk_reason="根拠は限定され、範囲が明確です。",
                 reason="確認できた範囲内です。", revision_or_null=None, evidence_requests=None):
    return {
        "candidate_id": value["candidate_id"],
        "revision_digest": revision_digest(value),
        "verdict": verdict,
        "semantic_risk": semantic_risk,
        "risk_reason": risk_reason,
        "reason": reason,
        "revision_or_null": revision_or_null,
        "evidence_requests": evidence_requests or [],
    }


def raw_envelope(*decisions):
    return json.dumps({"items": list(decisions)}, ensure_ascii=False, separators=(",", ":"))


class KnowledgeCuratorTests(unittest.TestCase):
    def setUp(self):
        self.candidate = candidate()

    def parse_one(self, decision):
        return parse_decisions(raw_envelope(decision), [self.candidate])[0]

    def test_missing_or_invalid_risk(self):
        valid = decision_for(self.candidate)
        cases = []
        for field in ("semantic_risk", "risk_reason"):
            missing = copy.deepcopy(valid)
            del missing[field]
            cases.append(missing)
        cases.extend((
            {**valid, "semantic_risk": "UNKNOWN"},
            {**valid, "semantic_risk": ["LOW"]},
            {**valid, "risk_reason": ""},
            {**valid, "risk_reason": "x" * 10_000},
            {**valid, "reason": ""},
            {**valid, "reason": "x" * 10_000},
        ))
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parse_one(value)

    def test_adopt_high_preserves_risk(self):
        result = self.parse_one(decision_for(
            self.candidate, semantic_risk="HIGH", risk_reason="権限境界に影響するため慎重な確認が必要です。"))
        self.assertEqual(result["verdict"], "ADOPT")
        self.assertEqual(result["semantic_risk"], "HIGH")
        self.assertEqual(result["risk_reason"], "権限境界に影響するため慎重な確認が必要です。")

    def test_verdict_payload_contract(self):
        adopted_with_revision = decision_for(self.candidate)
        adopted_with_revision["revision_or_null"] = copy.deepcopy(self.candidate)
        adopted_with_request = decision_for(self.candidate, evidence_requests=["もっと確認してください。"])
        revise_without_payload = decision_for(self.candidate, verdict="REVISE")
        revised_candidate = copy.deepcopy(self.candidate)
        revised_candidate["revision"] = 2
        revised_candidate["proposed"]["en"] = "Revised fixture guidance."
        revised_candidate["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        revise_valid = decision_for(self.candidate, verdict="REVISE", revision_or_null=revised_candidate)
        evidence_without_request = decision_for(self.candidate, verdict="NEED_EVIDENCE")
        evidence_valid = decision_for(
            self.candidate, verdict="NEED_EVIDENCE", evidence_requests=["確認済みの同一ソースで前後の条件を取得してください。"])
        invalid_request = decision_for(self.candidate, verdict="NEED_EVIDENCE", evidence_requests=[""])
        invalid_verdict = decision_for(self.candidate)
        invalid_verdict["verdict"] = ["ADOPT"]
        for value in (adopted_with_revision, adopted_with_request, revise_without_payload,
                      evidence_without_request, invalid_request, invalid_verdict):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parse_one(value)
        self.assertEqual(self.parse_one(revise_valid)["revision_or_null"]["revision"], 2)
        self.assertEqual(len(self.parse_one(evidence_valid)["evidence_requests"]), 1)

    def test_rejects_unknown_fields_wrong_identity_and_exact_item_count_mismatch(self):
        valid = decision_for(self.candidate)
        unknown = {**valid, "path": "registry/attacker.json"}
        wrong_id = {**valid, "candidate_id": "f" * 64}
        wrong_digest = {**valid, "revision_digest": "e" * 64}
        for raw in (raw_envelope(unknown), raw_envelope(wrong_id), raw_envelope(wrong_digest),
                    raw_envelope(), raw_envelope(valid, valid)):
            with self.subTest(raw=raw[:80]), self.assertRaises(ValueError):
                parse_decisions(raw, [self.candidate])

    def test_rejects_duplicate_requested_identity_and_duplicate_json_keys(self):
        valid = decision_for(self.candidate)
        with self.assertRaises(ValueError):
            parse_decisions(raw_envelope(valid), [self.candidate, copy.deepcopy(self.candidate)])
        duplicate_key = '{"items":[{"candidate_id":"' + self.candidate["candidate_id"] + \
            '","candidate_id":"' + self.candidate["candidate_id"] + '"}]}'
        with self.assertRaises(ValueError):
            parse_decisions(duplicate_key, [self.candidate])

    def test_revise_payload_must_be_typed_and_cannot_select_path_or_command(self):
        valid = decision_for(self.candidate, verdict="REVISE")
        unsafe_path = copy.deepcopy(self.candidate)
        unsafe_path["revision"] = 2
        unsafe_path["proposed"]["path"] = "../outside"
        unsafe_command = copy.deepcopy(self.candidate)
        unsafe_command["revision"] = 2
        unsafe_command["proposed"]["command"] = "run-me"
        wrong_candidate = copy.deepcopy(self.candidate)
        wrong_candidate["candidate_id"] = "f" * 64
        wrong_candidate["revision"] = 2
        for revised in (unsafe_path, unsafe_command, wrong_candidate):
            invalid = {**valid, "revision_or_null": revised}
            with self.subTest(revised=revised), self.assertRaises(ValueError):
                self.parse_one(invalid)

    def test_single_call_contains_risk(self):
        prompt = build_curator_prompt([self.candidate])
        payload = curator_payload_for(
            {"provider": "groq", "model": "fixture", "max_tokens": 1234}, prompt
        )
        combined_prompt = payload["messages"][0]["content"] + payload["messages"][1]["content"]
        self.assertIn("semantic_risk", combined_prompt)
        self.assertIn("risk_reason", combined_prompt)
        self.assertIn("in the same decision", combined_prompt)
        self.assertIn(self.candidate["candidate_id"], combined_prompt)
        self.assertEqual(len(payload["messages"]), 2)

    def test_prompt_budget_is_separate_from_response_budget(self):
        large = copy.deepcopy(self.candidate)
        large["proposed"]["en"] = "x" * 9_000
        large["proposed"]["ja"] = "y" * 9_000
        large["proposed"]["scope"] = "z" * 9_000
        prompt = build_curator_prompt([large])
        self.assertGreater(len(prompt.encode("utf-8")), 24 * 1024)

    def test_structured_output_is_only_requested_for_supported_provider(self):
        groq = curator_payload_for({"provider": "groq", "model": "fixture", "max_tokens": 1234}, "fixture")
        nvidia = curator_payload_for({"provider": "nvidia", "model": "fixture", "max_tokens": 1234}, "fixture")
        self.assertEqual(groq["response_format"], {"type": "json_object"})
        self.assertNotIn("response_format", nvidia)
        self.assertEqual(groq["messages"][0]["role"], "system")


if __name__ == "__main__":
    unittest.main()
