import copy
import unittest

from knowledge_policy import _has_domain_conflict, _verify_evidence, assess
from knowledge_types import canonical, revision_digest
from knowledge_pipeline_fixtures import (
    digest,
    make_candidate,
    make_context,
    make_curator_result,
)


class KnowledgePolicyTests(unittest.TestCase):
    def setUp(self):
        self.candidate = make_candidate()
        self.context = make_context(self.candidate)
        self.receipt = make_curator_result(self.candidate, self.context)

    def test_adopt_high_holds(self):
        receipt = make_curator_result(self.candidate, self.context, risk="HIGH")
        result = assess(self.candidate, receipt, self.context)
        self.assertEqual(result["risk"], "HIGH")
        self.assertEqual(result["disposition"], "OWNER_REQUIRED")

    def test_cross_target_policy_requires_explicit_scope_and_verified_excerpt(self):
        text = "Agents use event-driven scheduling to handle external events."
        candidate = make_candidate(
            target="common", source_text=text, scope="General agent architectures",
            en="Use event-driven scheduling.",
        )
        context = make_context(candidate)
        source = context["sources"][candidate["source_id"]]
        source.update(target="claude", publisher="Anthropic")
        context["source_snapshots"][candidate["source_id"]].update(
            sha256=candidate["source_sha256"], normalized_content=text,
        )
        self.assertIsNone(_verify_evidence(candidate, context))
        candidate["proposed"]["en"] = "Configure Claude Code settings."
        self.assertEqual(_verify_evidence(candidate, context), "source_target_mismatch")

    def test_extractor_from_common_source_cannot_claim_unrelated_specific_target(self):
        candidate = make_candidate(target="codex")
        candidate["provenance"]["origin"] = "gemini-extractor"
        context = make_context(candidate)
        context["sources"][candidate["source_id"]].update(target="common", publisher="Anthropic")
        self.assertEqual(_verify_evidence(candidate, context), "source_target_mismatch")

    def test_extractor_policy_checks_publisher_after_verified_codex_scope(self):
        text = "Codex settings require verified workflow guidance."
        candidate = make_candidate(
            target="codex", source_text=text, scope="Codex workflow settings",
            en="Configure Codex workflow settings.",
        )
        candidate["provenance"]["origin"] = "gemini-extractor"
        context = make_context(candidate)
        context["source_snapshots"][candidate["source_id"]].update(
            sha256=candidate["source_sha256"], normalized_content=text,
        )
        source = context["sources"][candidate["source_id"]]
        source.update(target="common", publisher="OpenAI")
        openai_result = assess(
            candidate, make_curator_result(candidate, context), context,
        )

        source["publisher"] = "Anthropic"
        anthropic_result = assess(
            candidate, make_curator_result(candidate, context), context,
        )

        self.assertEqual(openai_result["disposition"], "READY")
        self.assertEqual(anthropic_result["disposition"], "REJECTED")

    def test_cross_target_retirement_uses_existing_practice_scope(self):
        text = "Claude Code settings enable permission isolation."
        candidate = make_candidate(
            target="claude-code", source_text=text, kind="PRACTICE_RETIRE",
            practice_id="BP-001", proposed_extra={},
        )
        candidate["provenance"]["origin"] = "gemini-extractor"
        candidate["proposed"] = {"practice_id": "BP-001", "status": "deprecated"}
        context = make_context(candidate)
        context["sources"][candidate["source_id"]].update(target="common", publisher="Anthropic")
        context["source_snapshots"][candidate["source_id"]].update(
            sha256=candidate["source_sha256"], normalized_content=text,
        )
        context["practices"]["BP-001"] = {
            "id": "BP-001", "target": "claude-code", "scope": "Claude Code configurations",
            "en": "Configure Claude Code permissions.", "ja": "Claude Codeを設定する。",
        }
        self.assertIsNone(_verify_evidence(candidate, context))

    def test_adopt_invalid_rejects(self):
        receipt = make_curator_result(self.candidate, self.context, risk="INVALID")
        result = assess(self.candidate, receipt, self.context)
        self.assertEqual(result["risk"], "INVALID")
        self.assertEqual(result["disposition"], "REJECTED")

    def test_low_cannot_downgrade_permission_expansion_gate(self):
        candidate = copy.deepcopy(self.candidate)
        candidate["proposed"]["configuration_kind"] = "permissions"
        context = make_context(candidate)
        receipt = make_curator_result(candidate, context, risk="LOW")
        result = assess(candidate, receipt, context)
        self.assertEqual(result["risk"], "HIGH")
        self.assertEqual(result["disposition"], "OWNER_REQUIRED")

    def test_low_cannot_downgrade_admin_access_expansion_in_prose(self):
        candidate = copy.deepcopy(self.candidate)
        candidate["proposed"]["en"] = "Grant admin access to every workflow."
        context = make_context(candidate)
        receipt = make_curator_result(candidate, context, risk="LOW")
        result = assess(candidate, receipt, context)
        self.assertEqual(result["risk"], "HIGH")
        self.assertEqual(result["disposition"], "OWNER_REQUIRED")

    def test_missing_receipt_is_not_ready(self):
        result = assess(self.candidate, None, self.context)
        self.assertNotEqual(result["disposition"], "READY")

    def test_moderate_verified_adopt_is_ready(self):
        receipt = make_curator_result(self.candidate, self.context, risk="MODERATE")
        result = assess(self.candidate, receipt, self.context)
        self.assertEqual(result["risk"], "MODERATE")
        self.assertEqual(result["disposition"], "READY")

    def test_receipt_pointer_and_all_bindings_are_required(self):
        bad = copy.deepcopy(self.receipt)
        bad["pointer"]["receipt_sha256"] = "0" * 64
        self.assertNotEqual(assess(self.candidate, bad, self.context)["disposition"], "READY")
        for field, value in (
            ("revision_digest", "0" * 64),
            ("evidence_digest", "0" * 64),
            ("context_digest", "0" * 64),
            ("policy_identity", "0" * 64),
        ):
            wrong = copy.deepcopy(self.receipt)
            wrong["decision"][field] = value
            wrong["pointer"]["receipt_sha256"] = digest(canonical(wrong["decision"]))
            self.assertNotEqual(assess(self.candidate, wrong, self.context)["disposition"], "READY")

    def test_unhashable_registration_identity_is_fail_closed(self):
        for field, value in (
            ("source_id", ["not", "a", "string"]),
            ("target_id", {"not": "a string"}),
        ):
            candidate = copy.deepcopy(self.candidate)
            candidate["proposed"][field] = value
            with self.subTest(field=field):
                self.assertTrue(_has_domain_conflict(candidate, {}))

    def test_unknown_receipt_risk_is_not_usable(self):
        unknown = copy.deepcopy(self.receipt)
        unknown["decision"]["semantic_risk"] = "UNASSESSED"
        unknown["pointer"]["receipt_sha256"] = digest(canonical(unknown["decision"]))
        self.assertNotEqual(
            assess(self.candidate, unknown, self.context)["disposition"],
            "READY",
        )

    def test_maintenance_allows_only_verified_suppression_or_unchanged_refresh(self):
        candidate = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="SUPPRESS",
        )
        candidate["proposed"] = {"state": "UNAVAILABLE"}
        context = make_context(candidate)
        receipt = _maintenance_result(candidate, context, operation="SUPPRESS")
        self.assertEqual(assess(candidate, receipt, context)["disposition"], "READY")

        refresh = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="REFRESH",
        )
        refresh["proposed"] = {
            "reviewed": "2026-12-04",
            "expires": "2027-03-04",
        }
        refresh_context = make_context(refresh)
        refresh_receipt = _maintenance_result(refresh, refresh_context, operation="REFRESH")
        self.assertEqual(assess(refresh, refresh_receipt, refresh_context)["disposition"], "READY")

    def test_unverified_suppression_may_have_no_prior_hash_or_pointer(self):
        candidate = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="SUPPRESS",
        )
        candidate["source_sha256"] = None
        candidate["evidence"] = []
        candidate["provenance"]["source_snapshot"] = {"sha256": None, "chunk": None}
        candidate["proposed"] = {"state": "UNAVAILABLE"}
        context = make_context(candidate)
        receipt = _maintenance_result(candidate, context, operation="SUPPRESS")
        self.assertEqual(assess(candidate, receipt, context)["disposition"], "READY")

    def test_unavailable_fetch_cannot_claim_verified_withdrawal(self):
        candidate = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="SUPPRESS",
        )
        candidate["proposed"] = {"state": "WITHDRAWN"}
        context = make_context(candidate)
        receipt = _maintenance_result(candidate, context, operation="SUPPRESS")
        self.assertNotEqual(assess(candidate, receipt, context)["disposition"], "READY")

    def test_maintenance_receipt_requires_authenticated_prior_pointer_when_hash_exists(self):
        candidate = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="REFRESH",
        )
        candidate["proposed"] = {"reviewed": "2026-12-04"}
        context = make_context(candidate)
        receipt = _maintenance_result(candidate, context, operation="REFRESH")
        context.pop("verified_prior_decision_pointer")
        self.assertNotEqual(assess(candidate, receipt, context)["disposition"], "READY")

    def test_maintenance_cannot_change_text_model_scope_or_lifecycle(self):
        mutations = (
            {"en": "Changed text."},
            {"model": "other-model"},
            {"scope": "Broader scope."},
            {"lifecycle": "generally-available"},
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                candidate = make_candidate(
                    kind="SELECTION_EVIDENCE_UPDATE",
                    operation_kind="REFRESH",
                )
                candidate["proposed"] = {"reviewed": "2026-12-04", **mutation}
                context = make_context(candidate)
                receipt = _maintenance_result(candidate, context, operation="REFRESH")
                result = assess(candidate, receipt, context)
                self.assertNotEqual(result["disposition"], "READY")

    def test_failed_suppression_cannot_advance_reviewed_date(self):
        candidate = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="SUPPRESS",
        )
        candidate["proposed"] = {
            "state": "UNAVAILABLE",
            "reviewed": "2026-12-04",
        }
        context = make_context(candidate)
        receipt = _maintenance_result(candidate, context, operation="SUPPRESS")

        result = assess(candidate, receipt, context)

        self.assertNotEqual(result["disposition"], "READY")

    def test_no_locator_suppression_preserves_existing_last_good_hash(self):
        candidate = make_candidate(
            kind="SOURCE_UPDATE",
            operation_kind="SUPPRESS",
        )
        candidate["source_sha256"] = None
        candidate["evidence"] = []
        candidate["provenance"]["source_snapshot"] = {"sha256": None, "chunk": None}
        candidate["proposed"] = {
            "verification_state": "UNAVAILABLE",
            "last_attempt_at": "2026-12-04T00:00:00Z",
            "last_error": "network_or_io_error",
        }
        context = make_context(candidate)
        source_record = context["sources"][candidate["source_id"]]
        source_record["content_sha256"] = "b" * 64
        source_record["inspected"] = "2026-11-01"
        source_record["expires"] = "2027-01-30"
        candidate["expected_record_digest"] = digest(canonical(source_record))
        receipt = _maintenance_result(candidate, context, operation="SUPPRESS")

        result = assess(candidate, receipt, context)

        self.assertEqual(result["disposition"], "READY")
        self.assertEqual(source_record["content_sha256"], "b" * 64)
        self.assertEqual(source_record["inspected"], "2026-11-01")
        self.assertEqual(source_record["expires"], "2027-01-30")
        self.assertEqual(candidate["proposed"]["verification_state"], "UNAVAILABLE")
        self.assertEqual(
            candidate["proposed"]["last_attempt_at"], "2026-12-04T00:00:00Z",
        )

    def test_non_string_maintenance_status_is_held_without_type_error(self):
        candidate = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="SUPPRESS",
        )
        candidate["proposed"] = {"state": []}
        context = make_context(candidate)
        receipt = _maintenance_result(candidate, context, operation="SUPPRESS")

        result = assess(candidate, receipt, context)

        self.assertNotEqual(result["disposition"], "READY")

    def test_suppressed_status_returns_a_fixed_policy_reason(self):
        candidate = make_candidate(
            kind="SELECTION_EVIDENCE_UPDATE",
            operation_kind="SUPPRESS",
        )
        candidate["proposed"] = {"state": "SUPPRESSED"}
        context = make_context(candidate)
        receipt = _maintenance_result(candidate, context, operation="SUPPRESS")
        receipt["decision"]["fetch_status"] = "SUPPRESSED"
        receipt["decision"]["reason"] = "untrusted free-form transport detail"
        receipt["pointer"]["receipt_sha256"] = digest(canonical(receipt["decision"]))

        result = assess(candidate, receipt, context)

        self.assertEqual(result["disposition"], "READY")
        self.assertEqual(result["reason"], "verified_suppression")

    def test_non_string_practice_status_is_held_without_type_error(self):
        candidate = copy.deepcopy(self.candidate)
        candidate["proposed"]["status"] = []
        context = make_context(candidate)
        receipt = make_curator_result(candidate, context)

        result = assess(candidate, receipt, context)

        self.assertNotEqual(result["disposition"], "READY")

    def test_non_object_selection_model_record_is_held(self):
        from knowledge_pipeline_fixtures import make_shared_context

        selection = make_shared_context()["selection_registry"]
        model_id = selection["models"][0]["id"]
        candidate = make_candidate(
            candidate_id="a" * 64,
            kind="SELECTION_EVIDENCE_ADD",
            target=model_id,
        )
        candidate["proposed"] = {
            "model_record": [],
            "source_record": {},
            "evidence_record": {},
        }
        context = make_context(candidate)
        context["sources"][candidate["source_id"]]["target"] = model_id
        receipt = make_curator_result(candidate, context)
        context["selection_registry"] = selection

        result = assess(candidate, receipt, context)

        self.assertNotEqual(result["disposition"], "READY")

    def test_missing_selection_model_record_is_rejected_without_exception(self):
        candidate = make_candidate(
            candidate_id="b" * 64,
            kind="SELECTION_EVIDENCE_ADD",
            target="new-model",
        )
        source_record = {
            "id": candidate["source_id"],
            "publisher": "Fixture",
            "url": "https://fixture.example/models",
            "model_ids": ["new-model"],
            "kind": "official_recommendation",
            "inspected": "2026-12-04",
            "expires": "2027-03-04",
            "content_sha256": candidate["source_sha256"],
            "verification_state": "ACTIVE",
            "last_attempt_at": "2026-12-04T00:00:00Z",
            "last_error": None,
            "trust_anchor_id": "fixture-anchor",
            "observed_link": "https://fixture.example/models",
        }
        evidence_record = {
            "id": "new-evidence",
            "source": candidate["source_id"],
            "model": "new-model",
            "tasks": [],
            "kind": "official_recommendation",
            "locator": {},
            "ja": "検証用",
            "en": "Fixture",
            "effort": "low",
            "limitations": [],
            "reviewed": "2026-12-04",
            "state": "ACTIVE",
            "state_reason": "verified",
            "source_sha256": candidate["source_sha256"],
            "evidence_locator": {},
        }
        candidate["proposed"] = {
            "model_record": None,
            "source_record": source_record,
            "evidence_record": evidence_record,
        }
        context = make_context(candidate)
        context["sources"][candidate["source_id"]]["target"] = "new-model"
        context["targets"]["new-model"] = {"kind": "model", "name": "New Model"}
        receipt = make_curator_result(candidate, context)

        result = assess(candidate, receipt, context)

        self.assertEqual(result["reason"], "selection_add_shape")


def _maintenance_result(candidate, context, *, operation):
    prior = None if candidate["source_sha256"] is None else {
        "issue_number": 77,
        "comment_id": 103,
        "receipt_sha256": "3" * 64,
    }
    receipt = {
        "schema_version": 1,
        "kind": "MAINTENANCE",
        "repository": "yohi/agent-compass",
        "candidate_id": candidate["candidate_id"],
        "revision_digest": revision_digest(candidate),
        "evidence_digest": context["evidence_digest"],
        "context_digest": context["context_digest"],
        "policy_identity": context["policy_identity"],
        "master_sha": context["master_sha"],
        "workflow_path": ".github/workflows/knowledge-pipeline.yml",
        "workflow_blob_sha": context["workflow_blob_sha"],
        "run_id": 101,
        "run_attempt": 1,
        "job_id": 102,
        "control_epoch": context["control_epoch"],
        "operation_kind": operation,
        "observation_id": "4" * 64,
        "fetch_status": "UNAVAILABLE" if operation == "SUPPRESS" else "VERIFIED_UNCHANGED",
        "prior_decision_pointer": prior,
        "source_sha256": candidate["source_sha256"],
        "locator_digest": None if candidate["source_sha256"] is None
        else digest(canonical(candidate["evidence"])),
        "reason": "The source snapshot was verified for this maintenance operation.",
    }
    if prior is not None:
        context["verified_prior_decision_pointer"] = copy.deepcopy(prior)
    return {
        "authenticated": True,
        "decision": receipt,
        "pointer": {
            "issue_number": 77,
            "comment_id": 104,
            "receipt_sha256": digest(canonical(receipt)),
        },
    }


if __name__ == "__main__":
    unittest.main()
