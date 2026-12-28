import copy
import json
import unittest

import knowledge_domains
from knowledge_policy import assess
from knowledge_pipeline_fixtures import (
    SOURCE_TEXT,
    SOURCE_ID,
    TARGET,
    make_candidate,
    make_context,
    make_curator_result,
    record_digest,
)


class KnowledgeDomainTests(unittest.TestCase):
    def test_stale_source_revalidation_is_flexible_and_deterministic(self):
        sources = [
            {
                "id": f"stale-{index:02}",
                "verification_state": "STALE",
                "last_attempt_at": f"2026-12-{index + 1:02}T00:00:00Z",
            }
            for index in range(12)
        ]

        selected = knowledge_domains.select_revalidation(
            sources, [], [], "2026-12-28",
        )
        repeated = knowledge_domains.select_revalidation(
            sources, [], [], "2026-12-28",
        )

        self.assertEqual(len(selected), 10)
        self.assertTrue(all(row["priority"] == "DUE" for row in selected))
        self.assertEqual(selected, repeated)
        self.assertEqual(len({row["source_id"] for row in selected}), 10)

    def test_explicit_conflict_signal_remains_protective(self):
        source = {
            "id": "conflicted",
            "verification_state": "STALE",
            "last_attempt_at": "2026-12-27T00:00:00Z",
        }
        observation = {"source_id": "conflicted", "kind": "conflict"}

        selected = knowledge_domains.select_revalidation(
            [source], [], [observation], "2026-12-28",
        )

        self.assertEqual(selected, [{
            "source_id": "conflicted",
            "priority": "PROTECTIVE",
            "reason": "conflict",
        }])

    def test_stale_source_rotation_gives_every_source_a_bounded_opportunity(self):
        sources = [
            {
                "id": f"stale-{index:02}",
                "verification_state": "STALE",
                "last_attempt_at": "2026-11-01T00:00:00Z",
            }
            for index in range(30)
        ]
        seen = set()
        max_consecutive_misses = 0
        misses = {source["id"]: 0 for source in sources}
        for offset in range(30):
            day = f"2026-12-{offset + 1:02}"
            selected = knowledge_domains.select_revalidation(
                sources, [], [], day,
            )
            self.assertLessEqual(len(selected), 10)
            selected_ids = {row["source_id"] for row in selected}
            seen.update(selected_ids)
            for source_id in misses:
                misses[source_id] = 0 if source_id in selected_ids else misses[source_id] + 1
                max_consecutive_misses = max(max_consecutive_misses, misses[source_id])

        self.assertEqual(seen, {source["id"] for source in sources})
        self.assertLessEqual(max_consecutive_misses, 3)

    def test_legacy_materialization_validator_accepts_scoped_cross_target_add(self):
        text = "Agents use event-driven scheduling to handle external events."
        candidate = make_candidate(
            target="common", source_text=text, scope="General agent architectures",
            en="Use event-driven scheduling.",
        )
        candidate["provenance"]["origin"] = "gemini-extractor"
        context = make_context(candidate)
        context["sources"][candidate["source_id"]].update(target="claude", publisher="Anthropic")
        context["source_snapshots"][candidate["source_id"]].update(
            sha256=candidate["source_sha256"], normalized_content=text,
        )
        knowledge_domains._validate_legacy_proposal(candidate, context, context["practices"])
    def setUp(self):
        self.candidate = make_candidate()
        self.context = make_context(self.candidate)
        self.receipt = make_curator_result(self.candidate, self.context)

    def test_supported_harness_security_guidance_with_complete_excerpt_is_ready(self):
        result = assess(self.candidate, self.receipt, self.context)
        self.assertEqual(result["disposition"], "READY")

    def test_incomplete_fetch_or_invalid_locator_is_not_ready(self):
        incomplete = make_context(self.candidate, complete=False)
        result = assess(
            self.candidate,
            make_curator_result(self.candidate, incomplete),
            incomplete,
        )
        self.assertNotEqual(result["disposition"], "READY")

        invalid = copy.deepcopy(self.candidate)
        invalid["evidence"][0]["locator"]["end"] += 1
        invalid_context = make_context(invalid)
        result = assess(
            invalid,
            make_curator_result(invalid, invalid_context),
            invalid_context,
        )
        self.assertNotEqual(result["disposition"], "READY")

    def test_old_snapshot_or_record_digest_mismatch_holds(self):
        stale = make_context(self.candidate)
        stale["source_snapshots"][SOURCE_ID]["sha256"] = "9" * 64
        stale_result = assess(
            self.candidate,
            make_curator_result(self.candidate, stale),
            stale,
        )
        self.assertNotEqual(stale_result["disposition"], "READY")

        old = self.context["practices"]["BP-003"]
        candidate = make_candidate(
            kind="PRACTICE_UPDATE",
            practice_id="BP-003",
            expected_record_digest="8" * 64,
            en="Updated fixture practice.",
        )
        context = make_context(candidate)
        result = assess(candidate, make_curator_result(candidate, context), context)
        self.assertNotEqual(result["disposition"], "READY")
        self.assertEqual(old["id"], "BP-003")

    def test_untrusted_endpoint_is_invalid(self):
        context = make_context(self.candidate, final_url="https://attacker.example/guide")
        result = assess(
            self.candidate,
            make_curator_result(self.candidate, context),
            context,
        )
        self.assertEqual(result["risk"], "INVALID")
        self.assertEqual(result["disposition"], "REJECTED")

    def test_missing_trusted_target_cannot_become_ready(self):
        context = copy.deepcopy(self.context)
        context["targets"].pop(TARGET)
        result = assess(
            self.candidate,
            make_curator_result(self.candidate, context),
            context,
        )
        self.assertNotEqual(result["disposition"], "READY")

    def test_conflicting_source_context_holds_candidate(self):
        context = copy.deepcopy(self.context)
        context["conflicts"] = [{
            "source_id": SOURCE_ID,
            "reason": "A current official source contradicts this claim.",
        }]
        result = assess(
            self.candidate,
            make_curator_result(self.candidate, context),
            context,
        )
        self.assertEqual(result["risk"], "HIGH")
        self.assertEqual(result["disposition"], "OWNER_REQUIRED")

    def test_unsupported_standing_instruction_placement_is_held(self):
        candidate = make_candidate(
            category="persistent-instructions",
            proposed_extra={"placement": "instruction"},
        )
        context = make_context(candidate)
        result = assess(candidate, make_curator_result(candidate, context), context)
        self.assertNotEqual(result["disposition"], "READY")

    def test_revise_requires_exact_recuration_and_is_not_ready(self):
        candidate = copy.deepcopy(self.candidate)
        revised = copy.deepcopy(candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Revised security guidance."
        from knowledge_types import revision_digest
        revised["provenance"]["parent_revision_digest"] = revision_digest(candidate)
        receipt = make_curator_result(candidate, self.context, verdict="REVISE")
        receipt["decision"]["revision_or_null"] = revised
        from knowledge_types import canonical
        import hashlib
        receipt["pointer"]["receipt_sha256"] = hashlib.sha256(
            canonical(receipt["decision"])
        ).hexdigest()
        result = assess(candidate, receipt, self.context)
        self.assertNotEqual(result["disposition"], "READY")

        new_context = make_context(revised)
        exact_confirmation = make_curator_result(revised, new_context)
        self.assertEqual(
            assess(revised, exact_confirmation, new_context)["disposition"],
            "READY",
        )

    def test_duplicate_practice_is_marked_duplicate(self):
        old = self.context["practices"]["BP-003"]
        candidate = make_candidate(
            target=old["target"],
            category=old["category"],
            en=old["en"],
            ja=old["ja"],
            scope=old["scope"],
        )
        context = make_context(candidate)
        result = assess(candidate, make_curator_result(candidate, context), context)
        self.assertEqual(result["disposition"], "DUPLICATE")

    def test_dependency_groups_isolate_cycles_and_conflicting_updates(self):
        first = make_candidate(en="First independent operation.")
        second = make_candidate(
            candidate_id="a" * 64,
            en="Second cyclic operation.",
            dependencies=[first["candidate_id"]],
        )
        first["dependencies"] = [second["candidate_id"]]
        independent = make_candidate(candidate_id="b" * 64, en="Independent safe operation.")
        groups = knowledge_domains.dependency_groups(
            [first, second, independent], self.context["practices"]
        )
        self.assertEqual(sorted(map(len, groups)), [1, 2])
        cycle = next(group for group in groups if len(group) == 2)
        solo = next(group for group in groups if len(group) == 1)
        for candidate in cycle + solo:
            binding = make_context(candidate)
            self.context.setdefault("candidate_contexts", {})[candidate["candidate_id"]] = binding
            self.context.setdefault("receipts", {})[candidate["candidate_id"]] = (
                make_curator_result(candidate, binding)
            )
        with self.assertRaises(ValueError):
            knowledge_domains.materialize_group(cycle, self.context)
        files = knowledge_domains.materialize_group(solo, self.context)
        self.assertIn("registry/practices.json", files)

        update_a = make_candidate(
            candidate_id="c" * 64,
            kind="PRACTICE_UPDATE",
            practice_id="BP-003",
            expected_record_digest=record_digest(self.context["practices"]["BP-003"]),
        )
        update_b = make_candidate(
            candidate_id="d" * 64,
            kind="PRACTICE_UPDATE",
            practice_id="BP-003",
            expected_record_digest=record_digest(self.context["practices"]["BP-003"]),
            en="Conflicting update.",
        )
        conflict_groups = knowledge_domains.dependency_groups(
            [update_a, update_b], self.context["practices"]
        )
        self.assertEqual(len(conflict_groups), 1)
        self.assertEqual(len(conflict_groups[0]), 2)
        with self.assertRaisesRegex(ValueError, "conflicting_practice_updates"):
            knowledge_domains.materialize_group(conflict_groups[0], self.context)

    def test_duplicate_practice_adds_use_the_updated_component_registry(self):
        first = make_candidate(
            candidate_id="1" * 64,
            en="The same component must not add this practice twice.",
            ja="同じコンポーネントでこの指針を重複登録しない。",
        )
        second = make_candidate(
            candidate_id="2" * 64,
            en=first["proposed"]["en"],
            ja=first["proposed"]["ja"],
            dependencies=[first["candidate_id"]],
        )
        context = make_context(first)
        second_context = make_context(second)
        context["candidate_contexts"] = {
            first["candidate_id"]: make_context(first),
            second["candidate_id"]: second_context,
        }
        context["receipts"] = {
            first["candidate_id"]: make_curator_result(
                first, context["candidate_contexts"][first["candidate_id"]],
            ),
            second["candidate_id"]: make_curator_result(second, second_context),
        }
        group = knowledge_domains.dependency_groups(
            [first, second], context["practices"],
        )[0]

        with self.assertRaisesRegex(
            ValueError, "candidate_not_ready:duplicate_practice",
        ):
            knowledge_domains.materialize_group(group, context)

    def test_add_update_retire_preserve_identity_evidence_and_unverified_eval(self):
        add_context = copy.deepcopy(self.context)
        add_context["receipts"] = {self.candidate["candidate_id"]: self.receipt}
        files = knowledge_domains.materialize_group([self.candidate], add_context)
        practices = {p["id"]: p for p in json.loads(files["registry/practices.json"])}
        added_id = f"BP-{max(int(key[3:]) for key in self.context['practices']) + 1:03d}"
        added = practices[added_id]
        self.assertEqual(added["evidence"], [SOURCE_ID])
        self.assertEqual(added["local_eval"], "not_verified")
        placements = json.loads(files["registry/generation.json"])["placements"]
        self.assertEqual(
            next(row for row in placements if row["id"] == added_id)["placement"],
            "author-guidance",
        )

        original = self.context["practices"]["BP-003"]
        update = make_candidate(
            kind="PRACTICE_UPDATE",
            practice_id="BP-003",
            expected_record_digest=record_digest(original),
            en="Updated scope-specific guidance.",
        )
        update_context = make_context(update)
        update_context["audit"]["rules"][0]["evidence"].append("BP-003")
        update_context["receipts"] = {
            update["candidate_id"]: make_curator_result(update, update_context)
        }
        updated_files = knowledge_domains.materialize_group([update], update_context)
        updated = {
            p["id"]: p
            for p in json.loads(updated_files["registry/practices.json"])
        }["BP-003"]
        self.assertEqual(updated["id"], original["id"])
        self.assertEqual(updated["evidence"], original["evidence"])
        self.assertEqual(updated["local_eval"], "not_verified")
        updated_audit = json.loads(updated_files["registry/audit.json"])
        self.assertTrue(all(
            "BP-003" not in rule["evidence"] for rule in updated_audit["rules"]
        ))

        retire = make_candidate(
            kind="PRACTICE_RETIRE",
            practice_id="BP-003",
            expected_record_digest=record_digest(original),
        )
        retire["proposed"] = {"practice_id": "BP-003", "status": "deprecated"}
        retire_context = make_context(retire)
        retire_context["receipts"] = {
            retire["candidate_id"]: make_curator_result(retire, retire_context)
        }
        retired_files = knowledge_domains.materialize_group([retire], retire_context)
        retired = {
            p["id"]: p
            for p in json.loads(retired_files["registry/practices.json"])
        }["BP-003"]
        self.assertEqual(retired["id"], original["id"])
        self.assertEqual(retired["evidence"], original["evidence"])
        self.assertEqual(retired["en"], original["en"])
        self.assertEqual(retired["local_eval"], "not_verified")


if __name__ == "__main__":
    unittest.main()
