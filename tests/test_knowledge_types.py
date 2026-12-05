import copy
import unittest

from knowledge_types import canonical, revision_digest, validate_candidate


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


class KnowledgeTypesTests(unittest.TestCase):
    def test_canonical_is_compact_sorted_utf8_json(self):
        self.assertEqual(canonical({"z": "雪", "a": 1}), '{"a":1,"z":"雪"}'.encode("utf-8"))

    def test_canonical_rejects_unsupported_or_non_json_values(self):
        for value in ({"a": object()}, {"a": float("nan")}, {1: "not a string key"}):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                canonical(value)
        self.assertEqual(canonical({"a": 1.5}), b'{"a":1.5}')

    def test_revision_digest_is_stable_and_tracks_revision_content(self):
        original = candidate()
        revised = copy.deepcopy(original)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Different fixture guidance."
        self.assertEqual(len(revision_digest(original)), 64)
        self.assertNotEqual(revision_digest(original), revision_digest(revised))

    def test_revision_digest_ignores_mutable_lifecycle_counters(self):
        original = candidate()
        advanced = copy.deepcopy(original)
        advanced["state"] = "CURATED"
        advanced["attempts"]["curation"] = 1
        self.assertEqual(revision_digest(original), revision_digest(advanced))

    def test_validate_candidate_accepts_typed_synthetic_candidate_without_mutation(self):
        value = candidate()
        original = copy.deepcopy(value)
        validated = validate_candidate(value)
        expected = {
            **value,
            "curation_progress": {
                "pending_operation": None,
                "next_purpose": None,
                "receipt_reservation_id": None,
            },
        }
        self.assertEqual(validated, expected)
        self.assertIsNot(validated, value)
        self.assertEqual(value, original)
        self.assertEqual(validated["proposed"]["ja"], "検証用の指針。")

    def test_candidate_rejects_unknown_fields_and_non_ascii_or_unsafe_identifiers(self):
        unknown = candidate()
        unknown["unreviewed_field"] = "not allowed"
        non_ascii = candidate()
        non_ascii["target"] = "共通"
        unsafe = candidate()
        unsafe["target"] = "../registry"
        for value in (unknown, non_ascii, unsafe):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_candidate(value)

    def test_candidate_rejects_unsupported_domain_type_and_path_or_command_payload(self):
        unknown_type = candidate()
        unknown_type["type"] = "RUN_COMMAND"
        list_type = candidate()
        list_type["type"] = ["PRACTICE_ADD"]
        arbitrary_path = candidate()
        arbitrary_path["proposed"]["path"] = "registry/practices.json"
        arbitrary_target_path = candidate()
        arbitrary_target_path["proposed"]["destination_path"] = "registry/practices.json"
        arbitrary_command = candidate()
        arbitrary_command["proposed"]["command"] = "echo unsafe"
        for value in (unknown_type, list_type, arbitrary_path, arbitrary_target_path, arbitrary_command):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_candidate(value)

    def test_candidate_rejects_oversized_text_and_invalid_hashes(self):
        oversized = candidate()
        oversized["proposed"]["en"] = "x" * (70 * 1024)
        bad_source_hash = candidate()
        bad_source_hash["source_sha256"] = "not-a-hash"
        bad_evidence_hash = candidate()
        bad_evidence_hash["evidence"][0]["locator"]["excerpt_sha256"] = "z" * 64
        for value in (oversized, bad_source_hash, bad_evidence_hash):
            with self.subTest(value_keys=value.keys()), self.assertRaises(ValueError):
                validate_candidate(value)

    def test_candidate_rejects_duplicate_dependencies_and_invalid_attempt_counts(self):
        duplicate = candidate()
        duplicate["dependencies"] = ["e" * 64, "e" * 64]
        attempts = candidate()
        attempts["attempts"]["curation"] = True
        for value in (duplicate, attempts):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_candidate(value)

    def test_null_source_hash_is_limited_to_protective_suppression(self):
        semantic = candidate()
        semantic["source_sha256"] = None
        suppression = candidate()
        suppression["operation_kind"] = "SUPPRESS"
        suppression["source_sha256"] = None
        suppression["evidence"] = []
        suppression["provenance"]["source_snapshot"]["sha256"] = None
        suppression["provenance"]["source_snapshot"]["chunk"] = None
        self.assertEqual(validate_candidate(suppression)["source_sha256"], None)
        with self.assertRaises(ValueError):
            validate_candidate(semantic)

    def test_candidate_snapshot_hash_must_match_source_hash(self):
        value = candidate()
        value["provenance"]["source_snapshot"]["sha256"] = "e" * 64
        with self.assertRaises(ValueError):
            validate_candidate(value)

    def test_primary_evidence_hash_must_match_source_hash(self):
        value = candidate()
        value["evidence"][0]["source_sha256"] = "e" * 64
        with self.assertRaises(ValueError):
            validate_candidate(value)


if __name__ == "__main__":
    unittest.main()
