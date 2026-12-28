import copy
import hashlib
import json
import unittest
from datetime import date, timedelta

import compass
import knowledge_domains
import model_selection
from knowledge_policy import assess
from knowledge_state import _expected_attestation, _validate_receipt
from knowledge_types import canonical
from knowledge_pipeline_fixtures import make_curator_result, make_shared_context


TODAY = "2026-12-04"
CONTENT = (
    "Synthetic official source fixture. The exact model and reviewed passage "
    "remain stable for this offline evidence-maintenance test."
)
CONTENT_SHA = hashlib.sha256(CONTENT.encode()).hexdigest()
POINTER = {
    "issue_number": 77,
    "comment_id": 103,
    "receipt_sha256": "8" * 64,
}
AUTHORITY = {
    "repository": "yohi/agent-compass",
    "issue_number": 77,
    "workflow_id": 501,
    "workflow_path": ".github/workflows/knowledge-pipeline.yml",
    "workflow_blob_sha": "f" * 40,
    "job_name": "curate",
    "owner_login": "yohi",
    "bot_login": "github-actions[bot]",
    "bot_id": 41898282,
    "github_app_id": 15368,
    "github_app_slug": "github-actions",
    "control_epoch": 7,
    "master_sha": "e" * 40,
    "run_id": 900,
    "run_attempt": 1,
    "job_id": 901,
}


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def source_row(
    source_id="fixture-source",
    *,
    state="ACTIVE",
    inspected="2026-09-01",
    expires="2026-12-05",
    content_sha=CONTENT_SHA,
    last_attempt_at="2026-11-01T00:00:00Z",
):
    return {
        "id": source_id,
        "publisher": "Fixture Publisher",
        "url": f"https://docs.example.test/{source_id}",
        "target": "codex",
        "kind": "official-docs",
        "checked": inspected,
        "format": "text",
        "verification_state": state,
        "last_attempt_at": last_attempt_at,
        "last_error": None,
        "trust_anchor_id": "fixture-index",
        "observed_link": f"https://docs.example.test/{source_id}",
        "content_sha256": content_sha,
        "inspected": inspected,
        "expires": expires,
    }


def evidence_row(source, evidence_id="MS-001", *, state="ACTIVE", content=CONTENT):
    return {
        "id": evidence_id,
        "source": source["id"],
        "model": "gpt-6-luna",
        "tasks": ["software-engineering"],
        "kind": "official_recommendation",
        "locator": "Synthetic reviewed fixture passage.",
        "ja": "合成の検証根拠。",
        "en": "Synthetic reviewed evidence.",
        "effort": None,
        "limitations": "Not a benchmark.",
        "reviewed": source["inspected"],
        "state": state,
        "state_reason": None,
        "source_sha256": source["content_sha256"],
        "evidence_locator": {
            "unit": "unicode-codepoint",
            "start": 0,
            "end": len(content),
            "excerpt_sha256": hashlib.sha256(content.encode()).hexdigest(),
        },
    }


def context_for(source, evidence):
    return {
        "evidence": copy.deepcopy(evidence),
        "prior_decision_pointers": {
            row["id"]: copy.deepcopy(POINTER) for row in evidence
        },
        "source_decision_pointers": {source["id"]: copy.deepcopy(POINTER)},
        "canonical_admissions": {},
        "registry_sha256": "1" * 64,
        "policy_identity": "d" * 64,
        "context_digest": "c" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
        "quota_available": True,
    }


def fetched(status, source, content=CONTENT, *, error=None):
    result = {
        "status": status,
        "final_url": source["url"],
        "complete": True,
    }
    if content is not None:
        result.update(
            normalized_content=content,
            sha256=hashlib.sha256(content.encode()).hexdigest(),
        )
    if error is not None:
        result["error"] = error
    return result


def candidates(entries):
    return [entry["candidate"] for entry in entries]


def maintenance_assessment_context(source, candidate, context):
    context_payload = semantic_assessment_context(source, candidate, context, CONTENT)
    context_payload["verified_prior_decision_pointer"] = copy.deepcopy(POINTER)
    return context_payload


def authenticated_maintenance_result(receipt):
    return {
        "authenticated": True,
        "decision": receipt,
        "pointer": {
            "issue_number": 77,
            "comment_id": 104,
            "receipt_sha256": digest(receipt),
        },
    }


def expired_cohort_ingredients():
    """ACTIVE source+evidence pair from the selection registry, fresh log context."""
    selection_registry = model_selection.load()
    registry_source = copy.deepcopy(next(
        row for row in selection_registry["sources"]
        if row["id"] == "openai-selection"
    ))
    registry_source.update({
        "verification_state": "ACTIVE",
        "content_sha256": CONTENT_SHA,
        "inspected": "2026-09-05",
        "expires": "2026-12-03",
        "last_attempt_at": "2026-09-05T00:00:00Z",
        "last_error": None,
    })
    registry_evidence = copy.deepcopy(next(
        row for row in selection_registry["evidence"]
        if row["source"] == registry_source["id"]
    ))
    registry_evidence.update({
        "state": "ACTIVE",
        "state_reason": None,
        "reviewed": registry_source["inspected"],
        "source_sha256": CONTENT_SHA,
        "evidence_locator": {
            "unit": "unicode-codepoint",
            "start": 0,
            "end": len(CONTENT),
            "excerpt_sha256": CONTENT_SHA,
        },
    })
    selection_registry["sources"] = [
        registry_source if row["id"] == registry_source["id"] else row
        for row in selection_registry["sources"]
    ]
    selection_registry["evidence"] = [
        registry_evidence if row["id"] == registry_evidence["id"]
        else row
        for row in selection_registry["evidence"]
        if row["source"] != registry_source["id"]
        or row["id"] == registry_evidence["id"]
    ]
    source = {
        **registry_source,
        "target": registry_evidence["model"],
        "checked": registry_source["inspected"],
        "format": "html",
    }
    evidence = [registry_evidence]
    context = context_for(source, evidence)
    return selection_registry, registry_source, registry_evidence, source, context


def expired_cohort_registry_fixture():
    """ACTIVE source+evidence pair from the selection registry, EXPIRED log context."""
    (selection_registry, registry_source, registry_evidence,
     source, context) = expired_cohort_ingredients()
    context["receipt_log_status"] = "EXPIRED"
    context["source_decision_pointers"] = {}
    return {
        "registry": selection_registry,
        "source": registry_source,
        "evidence": registry_evidence,
        "observed_source": source,
        "context": context,
    }


def maintenance_cohort_context(selection_registry, observed_source, context, entries):
    receipts = {}
    candidate_contexts = {}
    for entry in entries:
        candidate = entry["candidate"]
        if candidate["operation_kind"] == "SEMANTIC":
            continue
        receipt = knowledge_domains.maintenance_receipt(
            candidate, entry["observation"], context, AUTHORITY,
        )
        receipts[candidate["candidate_id"]] = authenticated_maintenance_result(receipt)
        candidate_contexts[candidate["candidate_id"]] = (
            maintenance_assessment_context(observed_source, candidate, context)
        )
    return {
        "selection_registry": selection_registry,
        "receipts": receipts,
        "candidate_contexts": candidate_contexts,
    }


def unavailable_suppression_entry(source_update=None):
    """Observe an UNAVAILABLE locator-free selection source and keep the entry."""
    selection_registry = model_selection.load()
    registry_source = next(
        row for row in selection_registry["sources"]
        if row["id"] == "openai-selection"
    )
    if source_update is not None:
        registry_source.update(source_update)
    selection_registry["evidence"] = [
        row for row in selection_registry["evidence"]
        if row["source"] != registry_source["id"]
    ]
    source = {**registry_source, "target": "codex"}
    context = context_for(source, [])
    context["source_decision_pointers"] = {}
    entries = knowledge_domains.observe_source(
        source, fetched("UNAVAILABLE", source, None, error="timeout"),
        context, TODAY,
    )
    entry = next(
        item for item in entries
        if item["candidate"]["type"] == "SOURCE_UPDATE"
    )
    return selection_registry, registry_source, context, entry


def refresh_suppressed_selection_source(
    selection_registry, registry_source, context, entry,
):
    """Authenticate the receipt, refresh the cohort, return the materialized row."""
    candidate = entry["candidate"]
    candidate["expected_record_digest"] = digest(registry_source)
    receipt = knowledge_domains.maintenance_receipt(
        candidate, entry["observation"], context, AUTHORITY,
    )
    cohort_context = {
        "selection_registry": selection_registry,
        "receipts": {
            candidate["candidate_id"]: authenticated_maintenance_result(receipt),
        },
        "candidate_contexts": {
            candidate["candidate_id"]: maintenance_assessment_context(
                registry_source, candidate, context,
            ),
        },
    }
    files = knowledge_domains.refresh_cohort(
        registry_source, [], {"entries": [entry]}, cohort_context,
    )
    materialized = json.loads(files["registry/model-selection.json"])
    return next(
        row for row in materialized["sources"]
        if row["id"] == registry_source["id"]
    )


def semantic_assessment_context(source, candidate, context, content):
    content_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return {
        "verified_evidence": copy.deepcopy(candidate["evidence"]),
        "evidence_digest": digest(candidate["evidence"]),
        "context_digest": context["context_digest"],
        "policy_identity": context["policy_identity"],
        "master_sha": context["master_sha"],
        "workflow_blob_sha": context["workflow_blob_sha"],
        "control_epoch": context["control_epoch"],
        "sources": {source["id"]: copy.deepcopy(source)},
        "targets": {"codex": {"id": "codex", "kind": "harness", "name": "Codex"}},
        "source_snapshots": {
            source["id"]: {
                "final_url": source["url"],
                "normalized_content": content,
                "complete": True,
                "sha256": content_sha,
            },
        },
    }


class KnowledgeMaintenanceTests(unittest.TestCase):
    def test_no_discovery_still_selects_expired_and_seven_day_due_sources(self):
        expired = source_row("expired", expires="2026-12-03")
        due = source_row("due", expires="2026-12-11")
        future = source_row("future", expires="2026-12-12")

        selected = knowledge_domains.select_revalidation(
            [expired, due, future], [], [], TODAY,
        )

        self.assertEqual(
            [item["source_id"] for item in selected],
            ["expired", "due"],
        )

    def test_expired_source_precedes_changed_only_observation(self):
        expired = source_row("expired", expires="2026-12-03")
        due = source_row("due-priority", expires="2026-12-09")
        changed = source_row("changed", expires="2027-03-04")

        selected = knowledge_domains.select_revalidation(
            [changed, due, expired],
            [],
            [{"source_id": "changed", "kind": "changed"}],
            TODAY,
        )

        self.assertEqual(
            [item["source_id"] for item in selected],
            ["expired", "due-priority", "changed"],
        )
        protected = source_row("unavailable", state="UNAVAILABLE")
        constrained = knowledge_domains.select_revalidation(
            [changed, protected],
            [],
            [{"source_id": "changed", "kind": "changed"}],
            TODAY,
            limit=1,
        )
        self.assertEqual(constrained[0]["source_id"], "unavailable")

    def test_protective_sources_precede_routine_without_duplicate_sources(self):
        urgent = [
            source_row(f"urgent-{index:02}", state="UNAVAILABLE",
                       expires="2026-12-01")
            for index in range(10)
        ]
        routine = [
            source_row(f"routine-{index:02}", expires="2026-12-06")
            for index in range(4)
        ]

        selected = knowledge_domains.select_revalidation(
            [*urgent, *routine, copy.deepcopy(urgent[0])],
            [],
            [{"source_id": row["id"], "kind": "conflict"} for row in urgent],
            TODAY,
            limit=10,
        )

        ids = [item["source_id"] for item in selected]
        self.assertEqual(len(ids), 10)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sum(item.startswith("urgent-") for item in ids), 10)
        self.assertFalse(any(item.startswith("routine-") for item in ids))

    def test_full_protective_pool_cannot_be_overtaken_by_nonurgent_reserve(self):
        protective = [
            source_row(f"protective-{index:02}", state="UNAVAILABLE")
            for index in range(10)
        ]
        routine = [
            source_row(f"routine-{index:02}", expires="2026-12-06")
            for index in range(4)
        ]
        observations = [
            {"source_id": row["id"], "kind": "unavailable"}
            for row in protective
        ]

        selected = knowledge_domains.select_revalidation(
            [*protective, *routine], [], observations, TODAY, limit=10,
        )

        self.assertEqual(
            {item["source_id"] for item in selected},
            {row["id"] for row in protective},
        )

    def test_expired_stale_source_remains_protective(self):
        stale_expired = source_row(
            "stale-expired", state="STALE", expires="2026-12-03",
        )

        selected = knowledge_domains.select_revalidation(
            [stale_expired], [], [], TODAY, limit=1,
        )

        self.assertEqual(selected, [{
            "source_id": "stale-expired",
            "priority": "PROTECTIVE",
            "reason": "expired",
        }])

    def test_stale_source_expiring_within_seven_days_uses_expiry_priority(self):
        stale_due = source_row(
            "stale-due", state="STALE", expires="2026-12-06",
        )
        active_due = source_row("active-due", expires="2026-12-09")

        selected = knowledge_domains.select_revalidation(
            [active_due, stale_due], [], [], TODAY, limit=1,
        )

        self.assertEqual(selected[0]["source_id"], "stale-due")
        self.assertEqual(selected[0]["reason"], "expires_within_seven_days")

    def test_full_protective_pool_does_not_reallocate_into_nonurgent_source(self):
        urgent = [
            source_row(f"urgent-{index:02}", state="UNAVAILABLE", expires="2026-12-01")
            for index in range(12)
        ]
        routine = source_row("routine-only", expires="2026-12-06")
        observations = [
            {"source_id": row["id"], "kind": "unavailable"} for row in urgent
        ]

        selected = knowledge_domains.select_revalidation(
            [*urgent, routine], [], observations, TODAY, limit=10,
        )

        self.assertEqual(len(selected), 10)
        self.assertNotIn("routine-only", {item["source_id"] for item in selected})

    def test_unselected_unavailable_source_is_prioritized_on_the_next_day(self):
        urgent = [
            source_row(
                f"urgent-{index:02}",
                state="UNAVAILABLE",
                expires="2026-11-30",
                last_attempt_at="2026-12-02T00:00:00Z",
            )
            for index in range(11)
        ]
        routine = [
            source_row(f"routine-{index:02}", expires="2026-12-06")
            for index in range(2)
        ]

        first = knowledge_domains.select_revalidation(
            [*urgent, *routine], [], [], TODAY, limit=10,
        )
        attempted = {item["source_id"] for item in first}
        omitted = next(row["id"] for row in urgent if row["id"] not in attempted)
        for row in urgent:
            if row["id"] in attempted:
                row["last_attempt_at"] = TODAY + "T00:00:00Z"

        second = knowledge_domains.select_revalidation(
            [*urgent, *routine], [], [], "2026-12-05", limit=10,
        )

        self.assertIn(omitted, {item["source_id"] for item in second})

    def test_stale_pool_rotates_with_one_protective_slot_per_day(self):
        stale = [
            source_row(
                f"stale-{index:02}", state="STALE", expires="2027-12-31",
            )
            for index in range(20)
        ]
        for protective_count in (0, 4, 9):
            protective = [
                source_row(f"protective-{index:02}", state="UNAVAILABLE")
                for index in range(protective_count)
            ]
            observations = [
                {"source_id": row["id"], "kind": "unavailable"}
                for row in protective
            ]
            selected_once = set()

            for offset in range(30):
                today = (date.fromisoformat(TODAY) + timedelta(days=offset)).isoformat()
                selected = knowledge_domains.select_revalidation(
                    [*protective, *stale], [], observations, today, limit=10,
                )
                self.assertLessEqual(len(selected), 10)
                self.assertEqual(
                    len({row["source_id"] for row in selected}), len(selected),
                )
                self.assertEqual(
                    sum(row["priority"] == "PROTECTIVE" for row in selected),
                    protective_count,
                )
                selected_once.update(
                    row["source_id"] for row in selected
                    if row["source_id"].startswith("stale-")
                )

            self.assertEqual(selected_once, {row["id"] for row in stale})

    def test_same_hash_verification_emits_refresh_without_inference(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        context["quota_available"] = False

        entries = knowledge_domains.observe_source(
            source,
            fetched("VERIFIED_UNCHANGED", source),
            context,
            TODAY,
        )

        self.assertEqual(len(entries), 2)
        self.assertEqual(
            {item["candidate"]["operation_kind"] for item in entries},
            {"REFRESH"},
        )
        self.assertTrue(all(
            item["candidate"]["type"] in {
                "SOURCE_UPDATE", "SELECTION_EVIDENCE_UPDATE",
            }
            for item in entries
        ))
        self.assertTrue(all(
            item["observation"]["fetch_status"] == "VERIFIED_UNCHANGED"
            for item in entries
        ))

    def test_expired_source_refreshes_source_and_dependent_evidence_as_one_cohort(self):
        source = source_row(expires="2026-12-03")
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        context["quota_available"] = False

        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        candidates = [item["candidate"] for item in entries]
        groups = knowledge_domains.dependency_groups(candidates, {})

        self.assertEqual(
            [(candidate["type"], candidate["operation_kind"]) for candidate in candidates],
            [
                ("SOURCE_UPDATE", "REFRESH"),
                ("SELECTION_EVIDENCE_UPDATE", "REFRESH"),
            ],
        )
        self.assertEqual(len(groups), 1)
        ordered = knowledge_domains._ordered_group(groups[0])
        self.assertEqual(ordered[0]["type"], "SOURCE_UPDATE")
        self.assertEqual(ordered[1]["type"], "SELECTION_EVIDENCE_UPDATE")
        self.assertEqual(ordered[1]["source_id"], source["id"])

    def test_expired_evidence_refreshes_atomically_or_holds_incomplete_cohort(self):
        (selection_registry, registry_source, registry_evidence,
         source, context) = expired_cohort_ingredients()
        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        candidates = [entry["candidate"] for entry in entries]
        source_candidate = next(
            candidate for candidate in candidates
            if candidate["type"] == "SOURCE_UPDATE"
            and candidate["operation_kind"] == "REFRESH"
        )
        receipts = {}
        candidate_contexts = {}
        for entry in entries:
            candidate = entry["candidate"]
            if candidate["operation_kind"] != "REFRESH":
                continue
            receipt = knowledge_domains.maintenance_receipt(
                candidate, entry["observation"], context, AUTHORITY,
            )
            receipts[candidate["candidate_id"]] = authenticated_maintenance_result(
                receipt,
            )
            candidate_contexts[candidate["candidate_id"]] = (
                maintenance_assessment_context(
                    source, candidate, context,
                )
            )
        cohort_context = {
            "selection_registry": selection_registry,
            "receipts": receipts,
            "candidate_contexts": candidate_contexts,
        }

        files = knowledge_domains.refresh_cohort(
            registry_source, [registry_evidence], {"entries": entries}, cohort_context,
        )
        refreshed = json.loads(files["registry/model-selection.json"])
        refreshed_source = next(
            row for row in refreshed["sources"]
            if row["id"] == registry_source["id"]
        )
        refreshed_evidence = next(
            row for row in refreshed["evidence"]
            if row["id"] == registry_evidence["id"]
        )
        self.assertEqual(refreshed_source["inspected"], TODAY)
        self.assertEqual(refreshed_source["expires"], "2027-03-04")
        self.assertEqual(refreshed_evidence["reviewed"], TODAY)
        self.assertEqual(refreshed_evidence["source_sha256"], CONTENT_SHA)

        incomplete = [
            entry for entry in entries
            if entry["candidate"]["type"] == "SOURCE_UPDATE"
        ]
        with self.assertRaisesRegex(
            ValueError, "selection_cohort_evidence_incomplete",
        ):
            knowledge_domains.refresh_cohort(
                registry_source, [registry_evidence], {"entries": incomplete},
                cohort_context,
            )

    def test_source_and_dependent_evidence_updates_form_one_ordered_component(self):
        source = source_row()
        evidence = [
            evidence_row(source, "MS-001"),
            evidence_row(source, "MS-002"),
        ]
        context = context_for(source, evidence)

        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        candidates = [item["candidate"] for item in entries]
        groups = knowledge_domains.dependency_groups(candidates, {})

        self.assertEqual(len(groups), 1)
        ordered = knowledge_domains._ordered_group(groups[0])
        self.assertEqual(ordered[0]["type"], "SOURCE_UPDATE")
        self.assertEqual(
            [item["type"] for item in ordered[1:]],
            ["SELECTION_EVIDENCE_UPDATE", "SELECTION_EVIDENCE_UPDATE"],
        )

    def test_unproved_evidence_is_suppressed_in_same_refresh_component(self):
        source = source_row()
        evidence = [
            evidence_row(source, "MS-001"),
            evidence_row(source, "MS-002"),
        ]
        context = context_for(source, evidence)
        context["prior_decision_pointers"].pop("MS-002")

        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        maintenance_entries = [
            item for item in entries
            if item["candidate"]["operation_kind"] != "SEMANTIC"
        ]
        candidates = [item["candidate"] for item in maintenance_entries]
        groups = knowledge_domains.dependency_groups(candidates, {})
        evidence_entries = [
            item for item in maintenance_entries
            if item["candidate"]["type"] == "SELECTION_EVIDENCE_UPDATE"
        ]

        self.assertEqual(len(groups), 1)
        refreshed = next(
            item for item in evidence_entries
            if item["candidate"]["operation_kind"] == "REFRESH"
        )
        self.assertEqual(refreshed["candidate"]["proposed"]["reviewed"], TODAY)
        suppressed = next(
            item for item in evidence_entries
            if item["candidate"]["operation_kind"] == "SUPPRESS"
        )
        self.assertEqual(suppressed["candidate"]["operation_kind"], "SUPPRESS")
        self.assertEqual(suppressed["candidate"]["proposed"]["state"], "SUPPRESSED")
        self.assertIsNone(suppressed["observation"]["prior_decision_pointer"])
        receipt = knowledge_domains.maintenance_receipt(
            suppressed["candidate"], suppressed["observation"], context, AUTHORITY,
        )
        self.assertIsNone(receipt["prior_decision_pointer"])
        self.assertEqual(receipt["source_sha256"], CONTENT_SHA)
        policy_context = maintenance_assessment_context(
            source, suppressed["candidate"], context,
        )
        policy_context["verified_prior_decision_pointer"] = None
        result = assess(
            suppressed["candidate"],
            authenticated_maintenance_result(receipt),
            policy_context,
        )
        self.assertEqual(result["disposition"], "READY")

    def test_outage_suppresses_only_active_evidence_and_preserves_last_good_data(self):
        source = source_row(state="STALE", expires="2026-12-11")
        active = evidence_row(source, "MS-ACTIVE", state="ACTIVE")
        stale = evidence_row(source, "MS-STALE", state="STALE")

        entries = knowledge_domains.observe_source(
            source,
            fetched("UNAVAILABLE", source, None, error="timeout"),
            context_for(source, [active, stale]),
            TODAY,
        )

        evidence_entries = [
            item["candidate"] for item in entries
            if item["candidate"]["type"] == "SELECTION_EVIDENCE_UPDATE"
        ]
        self.assertEqual(len(evidence_entries), 1)
        self.assertEqual(
            evidence_entries[0]["expected_record_digest"], digest(active),
        )
        self.assertEqual(evidence_entries[0]["proposed"]["state"], "UNAVAILABLE")
        source_candidate = next(
            item["candidate"] for item in entries
            if item["candidate"]["type"] == "SOURCE_UPDATE"
        )
        self.assertEqual(source_candidate["source_sha256"], CONTENT_SHA)
        for field in ("content_sha256", "checked", "inspected", "expires"):
            self.assertNotIn(field, source_candidate["proposed"])

    def test_protective_source_suppression_does_not_require_prior_receipt(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        context["source_decision_pointers"] = {}
        context["prior_decision_pointers"] = {}

        entry = next(
            item for item in knowledge_domains.observe_source(
                source,
                fetched("UNAVAILABLE", source, None, error="timeout"),
                context,
                TODAY,
            )
            if item["candidate"]["type"] == "SOURCE_UPDATE"
        )
        receipt = knowledge_domains.maintenance_receipt(
            entry["candidate"], entry["observation"], context, AUTHORITY,
        )
        policy_context = maintenance_assessment_context(
            source, entry["candidate"], context,
        )
        policy_context["verified_prior_decision_pointer"] = None

        result = assess(
            entry["candidate"],
            authenticated_maintenance_result(receipt),
            policy_context,
        )

        self.assertIsNone(receipt["prior_decision_pointer"])
        self.assertEqual(result["disposition"], "READY")
        self.assertEqual(entry["candidate"]["proposed"]["verification_state"], "UNAVAILABLE")

    def test_changed_hash_suppresses_old_evidence_and_requests_semantic_review(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        changed_content = CONTENT + " A changed fixture statement."

        entries = knowledge_domains.observe_source(
            source,
            fetched("VERIFIED_CHANGED", source, changed_content),
            context,
            TODAY,
        )

        self.assertIn("SUPPRESS", {item["candidate"]["operation_kind"] for item in entries})
        semantic = [
            item["candidate"] for item in entries
            if item["candidate"]["operation_kind"] == "SEMANTIC"
        ]
        self.assertTrue(semantic)
        self.assertTrue(all(
            item["source_sha256"]
            == hashlib.sha256(changed_content.encode()).hexdigest()
            for item in semantic
        ))

    def test_failed_fetch_preserves_last_good_hash_and_does_not_claim_withdrawal(self):
        source = source_row()
        evidence = [evidence_row(source)]

        entries = knowledge_domains.observe_source(
            source,
            fetched("UNAVAILABLE", source, None, error="timeout"),
            context_for(source, evidence),
            TODAY,
        )

        self.assertTrue(entries)
        for entry in entries:
            candidate = entry["candidate"]
            self.assertNotIn("content_sha256", candidate["proposed"])
            self.assertNotIn("inspected", candidate["proposed"])
            self.assertNotIn("expires", candidate["proposed"])
            self.assertNotEqual(candidate["proposed"].get("state"), "WITHDRAWN")
        self.assertTrue(all(row["source_sha256"] == CONTENT_SHA
                            for row in (item["candidate"] for item in entries)
                            if row["source_sha256"] is not None))

    def test_unavailable_recovery_restores_only_the_same_verified_hash(self):
        source = source_row(state="UNAVAILABLE")
        evidence = [evidence_row(source, state="UNAVAILABLE")]
        context = context_for(source, evidence)

        same = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        changed_content = CONTENT + " A different snapshot."
        changed = knowledge_domains.observe_source(
            source, fetched("VERIFIED_CHANGED", source, changed_content), context, TODAY,
        )

        self.assertIn("RESTORE", {item["candidate"]["operation_kind"] for item in same})
        self.assertNotIn("RESTORE", {item["candidate"]["operation_kind"] for item in changed})
        self.assertIn("SEMANTIC", {item["candidate"]["operation_kind"] for item in changed})

    def test_conflict_suppression_is_not_misreported_as_withdrawal(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        context["conflicts"] = [{"source_id": source["id"], "kind": "conflict"}]

        conflict = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        withdrawal = knowledge_domains.observe_source(
            source, fetched("VERIFIED_WITHDRAWN", source), context_for(source, evidence), TODAY,
        )

        conflict_states = {
            item["candidate"]["proposed"].get("state")
            for item in conflict if "state" in item["candidate"]["proposed"]
        }
        withdrawal_states = {
            item["candidate"]["proposed"].get("state")
            for item in withdrawal if "state" in item["candidate"]["proposed"]
        }
        self.assertNotIn("WITHDRAWN", conflict_states)
        self.assertIn("WITHDRAWN", withdrawal_states)
        source_update = next(
            item["candidate"] for item in withdrawal
            if item["candidate"]["type"] == "SOURCE_UPDATE"
        )
        evidence_update = next(
            item["candidate"] for item in withdrawal
            if item["candidate"]["type"] == "SELECTION_EVIDENCE_UPDATE"
        )
        self.assertEqual(source_update["source_id"], source["id"])
        self.assertEqual(source_update["proposed"]["verification_state"], "WITHDRAWN")
        self.assertEqual(evidence_update["proposed"]["state"], "WITHDRAWN")
        self.assertEqual(source_update["expected_record_digest"], digest(source))

    def test_observation_identity_deduplicates_today_and_changes_next_day(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)

        first = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        repeated = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        next_day = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, "2026-12-05",
        )

        self.assertEqual(
            {item["observation"]["observation_id"] for item in first},
            {item["observation"]["observation_id"] for item in repeated},
        )
        self.assertNotEqual(
            {item["observation"]["observation_id"] for item in first},
            {item["observation"]["observation_id"] for item in next_day},
        )

    def test_quota_exhaustion_does_not_block_protective_suppression(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        context["quota_available"] = False

        entries = knowledge_domains.observe_source(
            source, fetched("UNAVAILABLE", source, None, error="timeout"),
            context, TODAY,
        )

        self.assertTrue(entries)
        self.assertTrue(all(item["candidate"]["operation_kind"] == "SUPPRESS"
                            for item in entries))

    def test_unverified_null_hash_source_requires_semantic_curation_to_activate(self):
        source = source_row(state="UNVERIFIED", content_sha=None)
        context = context_for(source, [])

        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )

        self.assertTrue(entries)
        self.assertIn("SEMANTIC", {
            item["candidate"]["operation_kind"] for item in entries
        })
        self.assertFalse(any(
            item["candidate"]["operation_kind"] in {"REFRESH", "RESTORE"}
            for item in entries
        ))

    def test_expired_receipt_log_is_reusable_only_with_canonical_merge_proof(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        context["receipt_log_status"] = "EXPIRED"
        context["source_decision_pointers"] = {}
        context["canonical_admissions"] = {
            "MS-001": {
                "status": "MERGED",
                "ancestor": True,
                "merge_sha": "a" * 40,
                "source_sha256": CONTENT_SHA,
                "record_sha256": digest(evidence[0]),
                "policy_identity": context["policy_identity"],
                "prior_decision_pointer": copy.deepcopy(POINTER),
            },
            source["id"]: {
                "status": "MERGED",
                "ancestor": True,
                "merge_sha": "b" * 40,
                "source_sha256": CONTENT_SHA,
                "record_sha256": digest(source),
                "policy_identity": context["policy_identity"],
                "prior_decision_pointer": copy.deepcopy(POINTER),
            },
        }

        merged = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )
        context["canonical_admissions"]["MS-001"]["status"] = "PREPARED"
        context["canonical_admissions"].pop(source["id"])
        prepared = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )

        self.assertEqual(
            {
                item["candidate"]["type"]: item["candidate"]["operation_kind"]
                for item in merged
            },
            {
                "SOURCE_UPDATE": "REFRESH",
                "SELECTION_EVIDENCE_UPDATE": "REFRESH",
            },
        )
        refresh_candidates = [item["candidate"] for item in merged]
        refresh_groups = knowledge_domains.dependency_groups(refresh_candidates, {})
        self.assertEqual(len(refresh_groups), 1)
        ordered_refresh = knowledge_domains._ordered_group(refresh_groups[0])
        self.assertEqual(ordered_refresh[0]["type"], "SOURCE_UPDATE")
        self.assertEqual(
            [item["type"] for item in ordered_refresh[1:]],
            ["SELECTION_EVIDENCE_UPDATE"],
        )
        self.assertNotIn(
            "REFRESH", {item["candidate"]["operation_kind"] for item in prepared}
        )
        self.assertIn("SEMANTIC", {item["candidate"]["operation_kind"] for item in prepared})

    def test_expired_log_canonical_merge_proof_applies_cohort_via_refresh_cohort(self):
        fixture = expired_cohort_registry_fixture()
        observed_source = fixture["observed_source"]
        context = fixture["context"]
        context["canonical_admissions"] = {
            fixture["evidence"]["id"]: {
                "status": "MERGED",
                "ancestor": True,
                "merge_sha": "a" * 40,
                "source_sha256": CONTENT_SHA,
                "record_sha256": digest(fixture["evidence"]),
                "policy_identity": context["policy_identity"],
                "prior_decision_pointer": copy.deepcopy(POINTER),
            },
            observed_source["id"]: {
                "status": "MERGED",
                "ancestor": True,
                "merge_sha": "b" * 40,
                "source_sha256": CONTENT_SHA,
                "record_sha256": digest(observed_source),
                "policy_identity": context["policy_identity"],
                "prior_decision_pointer": copy.deepcopy(POINTER),
            },
        }

        entries = knowledge_domains.observe_source(
            observed_source, fetched("VERIFIED_UNCHANGED", observed_source),
            context, TODAY,
        )
        candidates = [item["candidate"] for item in entries]
        groups = knowledge_domains.dependency_groups(candidates, {})
        self.assertEqual(len(groups), 1)
        ordered = knowledge_domains._ordered_group(groups[0])
        self.assertEqual(ordered[0]["type"], "SOURCE_UPDATE")
        self.assertEqual(
            [item["type"] for item in ordered[1:]],
            ["SELECTION_EVIDENCE_UPDATE"],
        )

        cohort_context = maintenance_cohort_context(
            fixture["registry"], observed_source, context, entries,
        )
        files = knowledge_domains.refresh_cohort(
            fixture["source"], [fixture["evidence"]], {"entries": entries},
            cohort_context,
        )
        refreshed = json.loads(files["registry/model-selection.json"])
        refreshed_source = next(
            row for row in refreshed["sources"]
            if row["id"] == fixture["source"]["id"]
        )
        refreshed_evidence = next(
            row for row in refreshed["evidence"]
            if row["id"] == fixture["evidence"]["id"]
        )
        self.assertEqual(refreshed_source["verification_state"], "ACTIVE")
        self.assertEqual(refreshed_source["inspected"], "2026-12-04")
        self.assertEqual(refreshed_source["expires"], "2027-03-04")
        self.assertEqual(refreshed_source["content_sha256"], CONTENT_SHA)
        self.assertEqual(refreshed_evidence["state"], "ACTIVE")
        self.assertEqual(refreshed_evidence["reviewed"], "2026-12-04")
        self.assertEqual(refreshed_evidence["source_sha256"], CONTENT_SHA)

    def test_expired_log_unproved_or_partial_proof_never_materializes_evidence_only_refresh(self):
        fixture = expired_cohort_registry_fixture()
        observed_source = fixture["observed_source"]
        context = fixture["context"]
        prepared_admission = {
            "status": "PREPARED",
            "ancestor": True,
            "merge_sha": "a" * 40,
            "source_sha256": CONTENT_SHA,
            "record_sha256": digest(fixture["evidence"]),
            "policy_identity": context["policy_identity"],
            "prior_decision_pointer": copy.deepcopy(POINTER),
        }
        context["canonical_admissions"] = {
            fixture["evidence"]["id"]: prepared_admission,
        }

        prepared_entries = knowledge_domains.observe_source(
            observed_source, fetched("VERIFIED_UNCHANGED", observed_source),
            context, TODAY,
        )
        self.assertNotIn(
            "REFRESH",
            {item["candidate"]["operation_kind"] for item in prepared_entries},
        )
        suppress_entries = [
            entry for entry in prepared_entries
            if entry["candidate"]["operation_kind"] == "SUPPRESS"
        ]
        self.assertIn(
            "SUPPRESS",
            {item["candidate"]["operation_kind"] for item in prepared_entries},
        )
        files = knowledge_domains.refresh_cohort(
            fixture["source"], [fixture["evidence"]],
            {"entries": suppress_entries},
            maintenance_cohort_context(
                fixture["registry"], observed_source, context, prepared_entries,
            ),
        )
        refreshed = json.loads(files["registry/model-selection.json"])
        refreshed_evidence = next(
            row for row in refreshed["evidence"]
            if row["id"] == fixture["evidence"]["id"]
        )
        refreshed_source = next(
            row for row in refreshed["sources"]
            if row["id"] == fixture["source"]["id"]
        )
        self.assertEqual(refreshed_evidence["state"], "STALE")
        self.assertEqual(
            refreshed_evidence["state_reason"], "prior_decision_missing",
        )
        self.assertEqual(refreshed_evidence["reviewed"], "2026-09-05")
        self.assertEqual(refreshed_source["inspected"], "2026-09-05")
        self.assertEqual(refreshed_source["verification_state"], "ACTIVE")

        merge_context = copy.deepcopy(context)
        merge_context["canonical_admissions"] = {
            fixture["evidence"]["id"]: {
                **prepared_admission,
                "status": "MERGED",
            },
            observed_source["id"]: {
                "status": "MERGED",
                "ancestor": True,
                "merge_sha": "b" * 40,
                "source_sha256": CONTENT_SHA,
                "record_sha256": digest(observed_source),
                "policy_identity": merge_context["policy_identity"],
                "prior_decision_pointer": copy.deepcopy(POINTER),
            },
        }
        merged_entries = knowledge_domains.observe_source(
            observed_source, fetched("VERIFIED_UNCHANGED", observed_source),
            merge_context, TODAY,
        )
        source_only = [
            entry for entry in merged_entries
            if entry["candidate"]["type"] == "SOURCE_UPDATE"
        ]
        with self.assertRaisesRegex(
            ValueError, "selection_cohort_evidence_incomplete",
        ):
            knowledge_domains.refresh_cohort(
                fixture["source"], [fixture["evidence"]],
                {"entries": source_only},
                maintenance_cohort_context(
                    fixture["registry"], observed_source, context, merged_entries,
                ),
            )

    def test_expired_receipt_log_never_emits_evidence_only_refresh(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        context["receipt_log_status"] = "EXPIRED"
        context["source_decision_pointers"] = {}
        context["canonical_admissions"] = {
            "MS-001": {
                "status": "MERGED",
                "ancestor": True,
                "merge_sha": "a" * 40,
                "source_sha256": CONTENT_SHA,
                "record_sha256": digest(evidence[0]),
                "policy_identity": context["policy_identity"],
                "prior_decision_pointer": copy.deepcopy(POINTER),
            },
        }

        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
        )

        evidence_refreshes = [
            item for item in entries
            if item["candidate"]["type"] == "SELECTION_EVIDENCE_UPDATE"
            and item["candidate"]["operation_kind"] == "REFRESH"
        ]
        self.assertEqual(evidence_refreshes, [])

    def test_no_locator_fetch_failure_still_creates_protective_source_suppression(self):
        source = source_row()
        context = context_for(source, [])
        context["source_decision_pointers"] = {}

        entries = knowledge_domains.observe_source(
            source, fetched("UNAVAILABLE", source, None, error="timeout"),
            context, TODAY,
        )

        source_candidate = next(
            item["candidate"] for item in entries
            if item["candidate"]["type"] == "SOURCE_UPDATE"
        )
        self.assertEqual(source_candidate["operation_kind"], "SUPPRESS")
        self.assertIsNone(source_candidate["source_sha256"])
        self.assertEqual(source_candidate["evidence"], [])
        self.assertEqual(source_candidate["proposed"]["verification_state"], "UNAVAILABLE")
        self.assertNotIn("content_sha256", source_candidate["proposed"])
        self.assertNotIn("inspected", source_candidate["proposed"])
        self.assertNotIn("expires", source_candidate["proposed"])
        receipt = knowledge_domains.maintenance_receipt(
            source_candidate, next(
                item["observation"] for item in entries
                if item["candidate"] is source_candidate
            ), context, AUTHORITY,
        )
        policy_context = maintenance_assessment_context(
            source, source_candidate, context,
        )
        unauthenticated = assess(
            source_candidate,
            {**authenticated_maintenance_result(receipt), "authenticated": False},
            policy_context,
        )
        self.assertNotEqual(unauthenticated["disposition"], "READY")

        result = assess(
            source_candidate,
            authenticated_maintenance_result(receipt),
            policy_context,
        )

        self.assertEqual(result["disposition"], "READY")
        assessed_source = policy_context["sources"][source["id"]]
        self.assertEqual(assessed_source["content_sha256"], source["content_sha256"])
        self.assertEqual(assessed_source["checked"], source["checked"])
        self.assertEqual(assessed_source["inspected"], source["inspected"])
        self.assertEqual(assessed_source["expires"], source["expires"])

    def test_locator_free_suppression_materialization_preserves_last_good_source_fields(self):
        (selection_registry, registry_source, context, entry) = (
            unavailable_suppression_entry()
        )
        result_source = refresh_suppressed_selection_source(
            selection_registry, registry_source, context, entry,
        )
        self.assertEqual(result_source["verification_state"], "UNAVAILABLE")
        for field in ("content_sha256", "inspected", "expires"):
            self.assertEqual(result_source[field], registry_source[field], field)

    def test_no_locator_failure_records_attempt_stamp_and_preserves_last_good_fields(self):
        (selection_registry, registry_source, context, entry) = (
            unavailable_suppression_entry({
                "inspected": "2026-11-01",
                "expires": "2027-01-30",
            })
        )
        candidate = entry["candidate"]
        self.assertEqual(candidate["operation_kind"], "SUPPRESS")
        self.assertEqual(candidate["proposed"]["verification_state"], "UNAVAILABLE")
        self.assertEqual(
            candidate["proposed"]["last_attempt_at"], "2026-12-04T00:00:00Z",
        )
        self.assertEqual(candidate["proposed"]["last_error"], "timeout")
        for field in ("content_sha256", "inspected", "expires"):
            self.assertNotIn(field, candidate["proposed"], field)

        result_source = refresh_suppressed_selection_source(
            selection_registry, registry_source, context, entry,
        )
        self.assertEqual(result_source["verification_state"], "UNAVAILABLE")
        self.assertEqual(result_source["last_error"], "timeout")
        self.assertEqual(result_source["last_attempt_at"], "2026-12-04T00:00:00Z")
        for field in ("content_sha256", "inspected", "expires"):
            self.assertEqual(result_source[field], registry_source[field], field)

    def test_maintenance_receipt_is_exact_authenticated_kind_and_attestation(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        entry = next(
            item for item in knowledge_domains.observe_source(
                source, fetched("VERIFIED_UNCHANGED", source), context, TODAY,
            )
            if item["candidate"]["operation_kind"] == "REFRESH"
        )

        receipt = knowledge_domains.maintenance_receipt(
            entry["candidate"], entry["observation"], context, AUTHORITY,
        )

        self.assertEqual(receipt["kind"], "MAINTENANCE")
        self.assertNotIn("verdict", receipt)
        self.assertNotIn("reservation_id", receipt)
        self.assertEqual(receipt["observation_id"], entry["observation"]["observation_id"])
        self.assertEqual(
            receipt["locator_digest"],
            digest(entry["candidate"]["evidence"]),
        )
        self.assertEqual(
            receipt["workflow_blob_sha"], AUTHORITY["workflow_blob_sha"]
        )
        marker = _expected_attestation(receipt, POINTER["comment_id"])
        self.assertTrue(marker.startswith("KNOWLEDGE_MAINTENANCE_ATTESTED "))
        self.assertIn(entry["observation"]["observation_id"], marker)
        _validate_receipt(receipt, AUTHORITY)

    def test_verified_withdrawal_maintenance_receipt_suppresses_without_deleting_source(self):
        source = source_row()
        evidence = [evidence_row(source)]
        context = context_for(source, evidence)
        entry = next(
            item for item in knowledge_domains.observe_source(
                source,
                fetched("VERIFIED_WITHDRAWN", source),
                context,
                TODAY,
            )
            if item["candidate"]["type"] == "SOURCE_UPDATE"
        )
        candidate = entry["candidate"]
        receipt = knowledge_domains.maintenance_receipt(
            candidate, entry["observation"], context, AUTHORITY,
        )
        policy_context = maintenance_assessment_context(source, candidate, context)
        wrapper = authenticated_maintenance_result(receipt)

        result = assess(candidate, wrapper, policy_context)

        self.assertEqual(result["disposition"], "READY")
        self.assertEqual(result["reason"], "verified_suppression")
        self.assertEqual(candidate["proposed"]["verification_state"], "WITHDRAWN")
        self.assertEqual(candidate["source_id"], source["id"])
        self.assertNotIn("delete", candidate["proposed"])

    def test_registration_planner_rejects_partial_source_withdrawal_materialization(self):
        source = source_row()
        evidence = [evidence_row(source)]
        observed_context = context_for(source, evidence)
        entry = next(
            item for item in knowledge_domains.observe_source(
                source,
                fetched("VERIFIED_WITHDRAWN", source),
                observed_context,
                TODAY,
            )
            if item["candidate"]["type"] == "SOURCE_UPDATE"
        )
        candidate = entry["candidate"]
        receipt = knowledge_domains.maintenance_receipt(
            candidate, entry["observation"], observed_context, AUTHORITY,
        )
        policy_context = maintenance_assessment_context(
            source, candidate, observed_context,
        )
        sources, targets, practices = compass.load_registry()
        sources[source["id"]] = copy.deepcopy(source)
        context = {
            "sources": sources,
            "targets": targets,
            "practices": practices,
            "registration_group": [candidate],
            "candidate_contexts": {
                candidate["candidate_id"]: policy_context,
            },
            "receipts": {
                candidate["candidate_id"]: authenticated_maintenance_result(receipt),
            },
            "today_utc": TODAY,
        }

        with self.assertRaisesRegex(ValueError, "registration_candidate_type"):
            knowledge_domains.plan_registration(candidate, context)

    def test_changed_source_update_requires_adopt_and_remains_stale(self):
        source = source_row()
        evidence = [evidence_row(source)]
        observed_context = context_for(source, evidence)
        changed_content = CONTENT + " Updated synthetic source content."
        entries = knowledge_domains.observe_source(
            source,
            fetched("VERIFIED_CHANGED", source, changed_content),
            observed_context,
            TODAY,
        )
        candidate = next(
            item["candidate"] for item in entries
            if item["candidate"]["type"] == "SOURCE_UPDATE"
            and item["candidate"]["operation_kind"] == "SEMANTIC"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        policy_context = semantic_assessment_context(
            source, candidate, observed_context, changed_content,
        )
        receipt = make_curator_result(candidate, policy_context)
        result = assess(candidate, receipt, policy_context)

        self.assertEqual(result["disposition"], "READY")
        self.assertEqual(result["reason"], "authenticated_adopt")

    def test_confirmed_source_update_records_observed_hash_as_stale(self):
        selection_registry = model_selection.load()
        selection_source = next(
            row for row in selection_registry["sources"]
            if row["id"] == "openai-selection"
        )
        selection_evidence = next(
            row for row in selection_registry["evidence"]
            if row["source"] == selection_source["id"]
        )
        old_hash = CONTENT_SHA
        selection_source.update({
            "verification_state": "ACTIVE",
            "content_sha256": old_hash,
            "inspected": "2026-09-05",
            "expires": "2026-12-04",
            "last_attempt_at": "2026-09-05T00:00:00Z",
            "last_error": None,
        })
        selection_evidence.update({
            "state": "ACTIVE",
            "state_reason": None,
            "reviewed": selection_source["inspected"],
            "source_sha256": old_hash,
            "evidence_locator": {
                "unit": "unicode-codepoint",
                "start": 0,
                "end": len(CONTENT),
                "excerpt_sha256": old_hash,
            },
        })
        source = {
            **copy.deepcopy(selection_source),
            "target": "codex",
            "checked": selection_source["inspected"],
            "format": "html",
        }
        changed_content = CONTENT + " Updated official source content."
        observed = context_for(source, [selection_evidence])
        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_CHANGED", source, changed_content),
            observed, TODAY,
        )
        candidate = next(
            item["candidate"] for item in entries
            if item["candidate"]["operation_kind"] == "SEMANTIC"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        content_sha = hashlib.sha256(changed_content.encode()).hexdigest()
        assessment_context = {
            "verified_evidence": copy.deepcopy(candidate["evidence"]),
            "evidence_digest": digest(candidate["evidence"]),
            "context_digest": observed["context_digest"],
            "policy_identity": observed["policy_identity"],
            "master_sha": observed["master_sha"],
            "workflow_blob_sha": observed["workflow_blob_sha"],
            "control_epoch": observed["control_epoch"],
            "sources": {source["id"]: copy.deepcopy(source)},
            "targets": make_shared_context()["targets"],
            "source_snapshots": {
                source["id"]: {
                    "final_url": source["url"],
                    "normalized_content": changed_content,
                    "complete": True,
                    "sha256": content_sha,
                },
            },
        }
        receipt = make_curator_result(candidate, assessment_context)
        assessment = assess(candidate, receipt, assessment_context)
        self.assertEqual(assessment["disposition"], "READY", assessment)
        planning = {
            "selection_registry": selection_registry,
            "receipts": {candidate["candidate_id"]: receipt},
            "candidate_contexts": {
                candidate["candidate_id"]: assessment_context,
            },
            "today_utc": TODAY,
        }

        files = knowledge_domains.plan_selection(candidate, planning)

        updated = json.loads(files["registry/model-selection.json"])
        updated_source = next(
            row for row in updated["sources"] if row["id"] == source["id"]
        )
        self.assertEqual(updated_source["content_sha256"], content_sha)
        self.assertEqual(updated_source["verification_state"], "STALE")
        self.assertEqual(updated_source["inspected"], "2026-09-05")
        self.assertEqual(updated_source["expires"], "2026-12-04")
        updated_evidence = next(
            row for row in updated["evidence"] if row["id"] == selection_evidence["id"]
        )
        self.assertEqual(updated_evidence["state"], "STALE")
        self.assertEqual(updated_evidence["state_reason"], "verified_changed")
        self.assertEqual(updated_evidence["reviewed"], selection_evidence["reviewed"])
        self.assertEqual(updated_evidence["source_sha256"], old_hash)

    def test_related_conflict_holds_semantic_source_update(self):
        source = source_row()
        evidence = [evidence_row(source)]
        observed_context = context_for(source, evidence)
        changed_content = CONTENT + " Conflicting source guidance."
        candidate = next(
            item["candidate"] for item in knowledge_domains.observe_source(
                source,
                fetched("VERIFIED_CHANGED", source, changed_content),
                observed_context,
                TODAY,
            )
            if item["candidate"]["type"] == "SOURCE_UPDATE"
            and item["candidate"]["operation_kind"] == "SEMANTIC"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        policy_context = semantic_assessment_context(
            source, candidate, observed_context, changed_content,
        )
        policy_context["conflicts"] = [{
            "source_id": source["id"],
            "reason": "Contradictory trusted source.",
        }]
        receipt = make_curator_result(candidate, policy_context)

        result = assess(candidate, receipt, policy_context)

        self.assertEqual(result["disposition"], "OWNER_REQUIRED")
        self.assertEqual(result["reason"], "unresolved_conflict")

    def test_same_hash_without_prior_receipt_requires_new_authenticated_adopt(self):
        source = source_row()
        evidence = [evidence_row(source)]
        observed_context = context_for(source, evidence)
        observed_context["source_decision_pointers"] = {}
        observed_context["prior_decision_pointers"] = {}

        entries = knowledge_domains.observe_source(
            source, fetched("VERIFIED_UNCHANGED", source), observed_context, TODAY,
        )
        candidate = next(
            item["candidate"] for item in entries
            if item["candidate"]["type"] == "SOURCE_UPDATE"
            and item["candidate"]["operation_kind"] == "SEMANTIC"
        )
        candidate["state"] = "CURATED"
        candidate["attempts"]["curation"] = 1
        policy_context = {
            "verified_evidence": copy.deepcopy(candidate["evidence"]),
            "evidence_digest": digest(candidate["evidence"]),
            "context_digest": observed_context["context_digest"],
            "policy_identity": observed_context["policy_identity"],
            "master_sha": observed_context["master_sha"],
            "workflow_blob_sha": observed_context["workflow_blob_sha"],
            "control_epoch": observed_context["control_epoch"],
            "sources": {source["id"]: copy.deepcopy(source)},
            "targets": {"codex": {"id": "codex", "kind": "harness", "name": "Codex"}},
            "source_snapshots": {
                source["id"]: {
                    "final_url": source["url"],
                    "normalized_content": CONTENT,
                    "complete": True,
                    "sha256": CONTENT_SHA,
                },
            },
        }
        receipt = make_curator_result(candidate, policy_context)

        result = assess(candidate, receipt, policy_context)

        self.assertEqual(result["disposition"], "READY")
        self.assertEqual(result["reason"], "authenticated_adopt")


if __name__ == "__main__":
    unittest.main()
