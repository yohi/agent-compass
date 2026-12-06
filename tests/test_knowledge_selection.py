import copy
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import knowledge_domains
import knowledge_batch
import model_selection
from knowledge_types import canonical
from knowledge_pipeline_fixtures import make_curator_result, make_shared_context


TODAY = "2026-12-04"
CONTENT = "Synthetic primary-source text for an exact selection locator."
CONTENT_SHA = hashlib.sha256(CONTENT.encode("utf-8")).hexdigest()


def v1_data():
    return json.loads(
        (Path(__file__).parent / "fixtures/model-selection-v1.json")
        .read_text(encoding="utf-8")
    )


def verified_evidence(source, row, *, inspected=TODAY, expires="2027-02-27"):
    source["verification_state"] = "ACTIVE"
    source["last_attempt_at"] = inspected + "T00:00:00Z"
    source["last_error"] = None
    source["content_sha256"] = CONTENT_SHA
    source["inspected"] = inspected
    source["expires"] = expires
    row["reviewed"] = inspected
    row["state"] = "ACTIVE"
    row["state_reason"] = None
    row["source_sha256"] = CONTENT_SHA
    row["evidence_locator"] = {
        "unit": "unicode-codepoint",
        "start": 0,
        "end": len(CONTENT),
        "excerpt_sha256": CONTENT_SHA,
    }


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _maintenance_case(*, status="VERIFIED_UNCHANGED", with_prior=True):
    data = model_selection.migrate_v1(v1_data())
    selection_source = next(
        row for row in data["sources"] if row["id"] == "openai-selection"
    )
    evidence = next(row for row in data["evidence"] if row["id"] == "MS-003")
    verified_evidence(
        selection_source, evidence, inspected="2026-09-05", expires="2026-12-04",
    )
    target = next(row for row in data["models"] if row["id"] == evidence["model"])
    source = {
        **copy.deepcopy(selection_source),
        "target": evidence["model"],
        "checked": selection_source["inspected"],
        "format": "html",
    }
    pointer = {
        "issue_number": 77,
        "comment_id": 103,
        "receipt_sha256": "8" * 64,
    }
    t6_context = {
        "evidence": [copy.deepcopy(evidence)],
        "prior_decision_pointers": {"MS-003": copy.deepcopy(pointer)} if with_prior else {},
        "source_decision_pointers": {
            source["id"]: copy.deepcopy(pointer),
        } if with_prior else {},
        "canonical_admissions": {},
        "registry_sha256": "1" * 64,
        "policy_identity": "d" * 64,
        "context_digest": "c" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
        "quota_available": True,
    }
    fetch_result = {
        "status": status,
        "final_url": source["url"],
        "complete": True,
    }
    if status == "VERIFIED_UNCHANGED":
        fetch_result.update(
            normalized_content=CONTENT,
            sha256=CONTENT_SHA,
        )
    else:
        fetch_result["error"] = "timeout"
    entries = knowledge_domains.observe_source(
        source, fetch_result, t6_context, TODAY,
    )
    authority = {
        "repository": "yohi/agent-compass",
        "issue_number": 77,
        "workflow_id": 501,
        "workflow_path": ".github/workflows/knowledge-pipeline.yml",
        "workflow_blob_sha": "f" * 40,
        "job_name": "maintain",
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
    receipts = {}
    candidate_contexts = {}
    for entry in entries:
        candidate = entry["candidate"]
        if candidate["operation_kind"] == "SEMANTIC":
            continue
        receipt = knowledge_domains.maintenance_receipt(
            candidate, entry["observation"], t6_context, authority,
        )
        receipts[candidate["candidate_id"]] = {
            "authenticated": True,
            "decision": receipt,
            "pointer": {
                "issue_number": 77,
                "comment_id": 104,
                "receipt_sha256": digest(receipt),
            },
        }
        prior = entry["observation"]["prior_decision_pointer"]
        candidate_contexts[candidate["candidate_id"]] = {
            "verified_evidence": copy.deepcopy(candidate["evidence"]),
            "evidence_digest": digest(candidate["evidence"]),
            "context_digest": t6_context["context_digest"],
            "policy_identity": t6_context["policy_identity"],
            "master_sha": t6_context["master_sha"],
            "workflow_blob_sha": t6_context["workflow_blob_sha"],
            "control_epoch": t6_context["control_epoch"],
            "sources": {source["id"]: copy.deepcopy(source)},
            "targets": {target["id"]: copy.deepcopy(target)},
            "source_snapshots": {
                source["id"]: {
                    "final_url": source["url"],
                    "normalized_content": CONTENT,
                    "complete": True,
                    "sha256": CONTENT_SHA,
                },
            },
            "verified_prior_decision_pointer": copy.deepcopy(prior),
        }
    planning_context = make_shared_context(
        selection_registry=data,
        source_snapshots={
            source_id: copy.deepcopy(snapshot)
            for candidate_context in candidate_contexts.values()
            for source_id, snapshot in candidate_context["source_snapshots"].items()
        },
        today_utc=TODAY,
    )
    planning_context.update({
        "receipts": receipts,
        "candidate_contexts": candidate_contexts,
    })
    source_evidence = [
        copy.deepcopy(row) for row in data["evidence"]
        if row["source"] == selection_source["id"]
    ]
    return data, selection_source, source_evidence, entries, planning_context


def _new_model_selection_candidate():
    model_id = "gpt-6-astra"
    source_id = "openai-gpt-6-astra"
    target = next(
        row for row in model_selection._registered_targets()
        if row == model_id
    )
    target_record = model_selection._registered_targets()[target]
    source_url = "https://developers.openai.com/api/docs/models/gpt-6-astra"
    locator = {
        "unit": "unicode-codepoint",
        "start": 0,
        "end": len(CONTENT),
        "excerpt_sha256": CONTENT_SHA,
    }
    model_record = {
        "id": model_id,
        "family": "OpenAI GPT",
        "name": target_record["name"],
    }
    source_record = {
        "id": source_id,
        "publisher": "OpenAI",
        "url": source_url,
        "model_ids": [model_id],
        "kind": "official_recommendation",
        "inspected": TODAY,
        "expires": "2027-03-04",
        "content_sha256": CONTENT_SHA,
        "verification_state": "ACTIVE",
        "last_attempt_at": TODAY + "T00:00:00Z",
        "last_error": None,
        "trust_anchor_id": "openai-models",
        "observed_link": source_url,
    }
    evidence_record = {
        "id": "MS-013",
        "source": source_id,
        "model": model_id,
        "tasks": ["implementation"],
        "kind": "official_recommendation",
        "locator": "synthetic official model guide",
        "ja": "合成された公式モデル根拠。",
        "en": "Synthetic official model guidance.",
        "effort": "medium",
        "limitations": "No independent performance or compatibility claim.",
        "reviewed": TODAY,
        "state": "ACTIVE",
        "state_reason": None,
        "source_sha256": CONTENT_SHA,
        "evidence_locator": locator,
    }
    candidate = {
        "schema_version": 1,
        "candidate_id": "9" * 64,
        "revision": 1,
        "type": "SELECTION_EVIDENCE_ADD",
        "operation_kind": "SEMANTIC",
        "target": model_id,
        "source_id": source_id,
        "source_sha256": CONTENT_SHA,
        "evidence": [{
            "source_id": source_id,
            "source_sha256": CONTENT_SHA,
            "locator": locator,
        }],
        "proposed": {
            "model_record": model_record,
            "source_record": source_record,
            "evidence_record": evidence_record,
        },
        "expected_record_digest": None,
        "dependencies": [],
        "risk": "LOW",
        "state": "CURATED",
        "attempts": {
            "extraction": 1,
            "curation": 1,
            "recovery": 0,
            "revision": 0,
            "evidence": 0,
        },
        "provenance": {
            "origin": "selection-fixture",
            "source_snapshot": {
                "sha256": CONTENT_SHA,
                "chunk": {"start": 0, "end": len(CONTENT)},
            },
            "registry_sha256": "1" * 64,
            "checked_at": TODAY + "T00:00:00Z",
            "model_route": {"provider": "fixture", "model": "offline-test"},
            "parent_revision_digest": None,
        },
    }
    assessment_context = {
        "verified_evidence": copy.deepcopy(candidate["evidence"]),
        "evidence_digest": digest(candidate["evidence"]),
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
        "sources": {
            source_id: {
                "id": source_id,
                "url": source_url,
                "target": model_id,
            },
        },
        "targets": {model_id: copy.deepcopy(target_record)},
        "source_snapshots": {
            source_id: {
                "final_url": source_url,
                "normalized_content": CONTENT,
                "complete": True,
                "sha256": CONTENT_SHA,
            },
        },
        "today_utc": TODAY,
    }
    registry = model_selection.migrate_v1(v1_data())
    receipt = make_curator_result(candidate, assessment_context)
    return candidate, assessment_context, registry, receipt


def _existing_source_selection_candidate():
    registry = model_selection.migrate_v1(v1_data())
    model_id = "gpt-6.2-sol"
    source_id = "openai-selection"
    source = next(row for row in registry["sources"] if row["id"] == source_id)
    old_evidence = next(
        row for row in registry["evidence"] if row["id"] == "MS-003"
    )
    source_record = copy.deepcopy(source)
    source_record.update({
        "verification_state": "ACTIVE",
        "content_sha256": CONTENT_SHA,
        "inspected": TODAY,
        "expires": "2027-03-04",
        "last_attempt_at": TODAY + "T00:00:00Z",
        "last_error": None,
    })
    locator = {
        "unit": "unicode-codepoint",
        "start": 0,
        "end": len(CONTENT),
        "excerpt_sha256": CONTENT_SHA,
    }
    evidence_record = {
        "id": "MS-003",
        "source": source_id,
        "model": model_id,
        "tasks": ["implementation"],
        "kind": "official_recommendation",
        "locator": "synthetic existing official selection guide",
        "ja": "合成された公式の選択根拠。",
        "en": "Synthetic guidance from an existing approved source.",
        "effort": "medium",
        "limitations": "No independent performance or compatibility claim.",
        "reviewed": TODAY,
        "state": "ACTIVE",
        "state_reason": None,
        "source_sha256": CONTENT_SHA,
        "evidence_locator": locator,
    }
    candidate = {
        "schema_version": 1,
        "candidate_id": "7" * 64,
        "revision": 1,
        "type": "SELECTION_EVIDENCE_UPDATE",
        "operation_kind": "SEMANTIC",
        "target": model_id,
        "source_id": source_id,
        "source_sha256": CONTENT_SHA,
        "evidence": [{
            "source_id": source_id,
            "source_sha256": CONTENT_SHA,
            "locator": locator,
        }],
        "proposed": {
            "source_record": source_record,
            "evidence_record": evidence_record,
        },
        "expected_record_digest": digest(old_evidence),
        "dependencies": [],
        "risk": "LOW",
        "state": "CURATED",
        "attempts": {
            "extraction": 1,
            "curation": 1,
            "recovery": 0,
            "revision": 0,
            "evidence": 0,
        },
        "provenance": {
            "origin": "selection-fixture",
            "source_snapshot": {
                "sha256": CONTENT_SHA,
                "chunk": {"start": 0, "end": len(CONTENT)},
            },
            "registry_sha256": "1" * 64,
            "checked_at": TODAY + "T00:00:00Z",
            "model_route": {"provider": "fixture", "model": "offline-test"},
            "parent_revision_digest": None,
        },
    }
    target = model_selection._registered_targets()[model_id]
    assessment_context = {
        "verified_evidence": copy.deepcopy(candidate["evidence"]),
        "evidence_digest": digest(candidate["evidence"]),
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
        "sources": {
            source_id: {
                "id": source_id,
                "url": source["url"],
                "target": model_id,
            },
        },
        "targets": {model_id: copy.deepcopy(target)},
        "source_snapshots": {
            source_id: {
                "final_url": source["url"],
                "normalized_content": CONTENT,
                "complete": True,
                "sha256": CONTENT_SHA,
            },
        },
        "today_utc": TODAY,
    }
    receipt = make_curator_result(candidate, assessment_context)
    return candidate, assessment_context, registry, receipt


class KnowledgeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.legacy = v1_data()

    def test_checked_in_registry_is_only_a_v2_unverified_preview(self):
        current = model_selection.load()

        # Schema/projection properties only: the preview rows carry the v2-only
        # fields, and the public projection still filters by the v2 active
        # cohort regardless of how live statuses change.
        self.assertEqual(current["schema_version"], 2)
        self.assertTrue(all(
            set(source) >= {
                "verification_state", "content_sha256", "trust_anchor_id",
                "observed_link", "last_attempt_at", "last_error",
            }
            for source in current["sources"]
        ))
        self.assertTrue(all(
            set(evidence) >= {
                "state", "state_reason", "source_sha256", "evidence_locator",
            }
            for evidence in current["evidence"]
        ))
        projected = model_selection.project_v1(current, TODAY)
        sources = {row["id"]: row for row in current["sources"]}
        for row in projected["evidence"]:
            source = sources[row["source"]]
            self.assertEqual(source["verification_state"], "ACTIVE")
            self.assertTrue(source["content_sha256"])

    def test_selection_domain_exposes_planning_and_cohort_refresh(self):
        self.assertTrue(callable(getattr(knowledge_domains, "plan_selection", None)))
        self.assertTrue(callable(getattr(knowledge_domains, "refresh_cohort", None)))

    def test_batch_plans_authenticated_model_selection_admission(self):
        candidate, assessment_context, registry, receipt = _new_model_selection_candidate()
        context = make_shared_context(
            master_sha=assessment_context["master_sha"],
            policy_identity=assessment_context["policy_identity"],
            control_epoch=assessment_context["control_epoch"],
            context_digest=assessment_context["context_digest"],
            workflow_blob_sha=assessment_context["workflow_blob_sha"],
            selection_registry=registry,
            source_snapshots=assessment_context["source_snapshots"],
            today_utc=TODAY,
        )
        context.update({
            "receipts": {candidate["candidate_id"]: receipt},
            "candidate_contexts": {
                candidate["candidate_id"]: assessment_context,
            },
        })

        plan = knowledge_batch.plan_batch([candidate], context)

        self.assertIsInstance(plan.get("batch_id"), str)
        self.assertIn("registry/model-selection.json", plan["files"])
        admitted = json.loads(plan["files"]["registry/model-selection.json"])
        self.assertIn("gpt-6-astra", {row["id"] for row in admitted["models"]})

    def test_batch_plans_authenticated_maintenance_cohort(self):
        data, _source, _evidence, entries, context = _maintenance_case(
            status="UNAVAILABLE",
        )
        candidates = [
            entry["candidate"] for entry in entries
            if entry["candidate"]["operation_kind"] != "SEMANTIC"
        ]
        context.update(make_shared_context(
            selection_registry=data,
            master_sha="e" * 40,
            policy_identity="d" * 64,
            control_epoch=7,
            practices={},
            source_snapshots={
                source_id: copy.deepcopy(snapshot)
                for candidate_context in context["candidate_contexts"].values()
                for source_id, snapshot in candidate_context["source_snapshots"].items()
            },
            today_utc=TODAY,
        ))
        context.update({
            "maintenance_observations": {
                entry["candidate"]["candidate_id"]: entry["observation"]
                for entry in entries
                if entry["candidate"]["operation_kind"] != "SEMANTIC"
            },
        })

        plan = knowledge_batch.plan_batch(candidates, context)

        self.assertIsInstance(plan.get("batch_id"), str)
        updated = json.loads(plan["files"]["registry/model-selection.json"])
        self.assertEqual(updated["schema_version"], 2)
        self.assertTrue(any(row["state"] == "UNAVAILABLE" for row in updated["evidence"]))

    def test_verified_same_hash_refresh_updates_source_and_evidence_as_one_cohort(self):
        data, source, evidence, entries, context = _maintenance_case()

        self.assertTrue(callable(getattr(knowledge_domains, "refresh_cohort", None)))
        files = knowledge_domains.refresh_cohort(
            source, evidence, {"entries": entries}, context,
        )

        self.assertEqual(set(files), {"registry/model-selection.json"})
        refreshed = json.loads(files["registry/model-selection.json"])
        model_selection.validate(refreshed)
        updated_source = next(row for row in refreshed["sources"] if row["id"] == source["id"])
        updated_evidence = next(row for row in refreshed["evidence"] if row["id"] == "MS-003")
        self.assertEqual(updated_source["verification_state"], "ACTIVE")
        self.assertEqual(updated_source["content_sha256"], CONTENT_SHA)
        self.assertEqual(updated_source["inspected"], TODAY)
        self.assertEqual(updated_source["expires"], "2027-03-04")
        self.assertEqual(updated_evidence["state"], "ACTIVE")
        self.assertEqual(updated_evidence["reviewed"], TODAY)
        self.assertEqual(updated_evidence["source_sha256"], CONTENT_SHA)

    def test_unavailable_fetch_suppresses_without_advancing_success_dates(self):
        _, source, evidence, entries, context = _maintenance_case(status="UNAVAILABLE")

        self.assertTrue(callable(getattr(knowledge_domains, "refresh_cohort", None)))
        files = knowledge_domains.refresh_cohort(
            source, evidence, {"entries": entries}, context,
        )

        result = json.loads(files["registry/model-selection.json"])
        updated_source = next(row for row in result["sources"] if row["id"] == source["id"])
        updated_evidence = next(row for row in result["evidence"] if row["id"] == "MS-003")
        self.assertEqual(updated_source["verification_state"], "UNAVAILABLE")
        self.assertEqual(updated_source["content_sha256"], CONTENT_SHA)
        self.assertEqual(updated_source["inspected"], "2026-09-05")
        self.assertEqual(updated_source["expires"], "2026-12-04")
        self.assertEqual(updated_evidence["state"], "UNAVAILABLE")
        self.assertEqual(updated_evidence["reviewed"], "2026-09-05")
        self.assertEqual(model_selection.project_v1(result, TODAY)["evidence"], [])

    def test_missing_prior_admission_proof_suppresses_instead_of_refreshing(self):
        _, source, evidence, entries, context = _maintenance_case(with_prior=False)

        self.assertTrue(callable(getattr(knowledge_domains, "refresh_cohort", None)))
        files = knowledge_domains.refresh_cohort(
            source, evidence, {"entries": entries}, context,
        )

        result = json.loads(files["registry/model-selection.json"])
        updated_source = next(row for row in result["sources"] if row["id"] == source["id"])
        updated_evidence = next(row for row in result["evidence"] if row["id"] == "MS-003")
        self.assertEqual(updated_source["inspected"], "2026-09-05")
        self.assertEqual(updated_evidence["reviewed"], "2026-09-05")
        self.assertEqual(updated_evidence["state"], "STALE")
        self.assertEqual(updated_evidence["state_reason"], "prior_decision_missing")
        self.assertEqual(model_selection.project_v1(result, TODAY)["evidence"], [])

    def test_untrusted_or_incomplete_maintenance_component_is_not_partially_written(self):
        _, source, evidence, entries, context = _maintenance_case()
        evidence_entry = next(
            entry for entry in entries
            if entry["candidate"]["type"] == "SELECTION_EVIDENCE_UPDATE"
        )
        context["receipts"].pop(evidence_entry["candidate"]["candidate_id"])

        self.assertTrue(callable(getattr(knowledge_domains, "refresh_cohort", None)))
        with self.assertRaises(ValueError):
            knowledge_domains.refresh_cohort(
                source, evidence, {"entries": entries}, context,
            )
        self.assertEqual(source["inspected"], "2026-09-05")
        suppressed = next(row for row in evidence if row["id"] == "MS-003")
        self.assertEqual(suppressed["reviewed"], "2026-09-05")

    def test_single_selection_maintenance_candidate_is_assessed_before_projection(self):
        _, _, _, entries, context = _maintenance_case(status="UNAVAILABLE")
        entry = next(
            item for item in entries
            if item["candidate"]["type"] == "SELECTION_EVIDENCE_UPDATE"
        )

        self.assertTrue(callable(getattr(knowledge_domains, "plan_selection", None)))
        files = knowledge_domains.plan_selection(entry["candidate"], context)

        self.assertEqual(set(files), {"registry/model-selection.json"})
        result = json.loads(files["registry/model-selection.json"])
        row = next(item for item in result["evidence"] if item["id"] == "MS-003")
        self.assertEqual(row["state"], "UNAVAILABLE")
        self.assertEqual(row["reviewed"], "2026-09-05")
        self.assertEqual(model_selection.project_v1(result, TODAY)["evidence"], [])

    def test_new_model_source_and_selection_evidence_are_admitted_atomically(self):
        candidate, assessment_context, registry, receipt = _new_model_selection_candidate()
        context = {
            "selection_registry": registry,
            "receipts": {candidate["candidate_id"]: receipt},
            "candidate_contexts": {
                candidate["candidate_id"]: assessment_context,
            },
            "today_utc": TODAY,
        }

        try:
            files = knowledge_domains.plan_selection(candidate, context)
        except (ValueError, KeyError, TypeError) as error:
            self.fail(f"authenticated model/source/evidence admission was rejected: {error}")

        self.assertEqual(set(files), {"registry/model-selection.json"})
        admitted = json.loads(files["registry/model-selection.json"])
        model_selection.validate(admitted)
        self.assertIn(
            {"id": "gpt-6-astra", "family": "OpenAI GPT", "name": "GPT-6 Astra"},
            admitted["models"],
        )
        source = next(row for row in admitted["sources"] if row["id"] == "openai-gpt-6-astra")
        evidence = next(row for row in admitted["evidence"] if row["id"] == "MS-013")
        self.assertEqual(source["content_sha256"], CONTENT_SHA)
        self.assertEqual(evidence["source_sha256"], CONTENT_SHA)
        # The admitted discovery-indexed source and its evidence stay in the
        # internal v2 registry only: the legacy public projection is bounded
        # to the v1 contract's source roots.
        self.assertEqual(
            [row["id"] for row in model_selection.project_v1(admitted, TODAY)["evidence"]],
            [],
        )
        self.assertNotIn(
            "openai-gpt-6-astra",
            {row["id"] for row in model_selection.project_v1(admitted, TODAY)["sources"]},
        )

    def test_selection_admission_rejects_target_not_in_trusted_target_registry(self):
        candidate, assessment_context, registry, _ = _new_model_selection_candidate()
        model_id = "gpt-7-nova"
        target = {"id": model_id, "kind": "model", "name": "GPT-7 Nova"}
        source_id = "openai-gpt-7-nova"
        source_url = "https://developers.openai.com/api/docs/models/gpt-7-nova"
        candidate["target"] = model_id
        candidate["source_id"] = source_id
        candidate["candidate_id"] = "6" * 64
        candidate["proposed"]["model_record"].update({
            "id": model_id,
            "name": target["name"],
        })
        candidate["proposed"]["source_record"].update({
            "id": source_id,
            "url": source_url,
            "model_ids": [model_id],
            "observed_link": source_url,
        })
        candidate["proposed"]["evidence_record"].update({
            "source": source_id,
            "model": model_id,
        })
        candidate["evidence"][0]["source_id"] = source_id
        assessment_context["sources"] = {
            source_id: {"id": source_id, "url": source_url, "target": model_id},
        }
        assessment_context["targets"] = {model_id: target}
        assessment_context["source_snapshots"] = {
            source_id: {
                "final_url": source_url,
                "normalized_content": CONTENT,
                "complete": True,
                "sha256": CONTENT_SHA,
            },
        }
        assessment_context["verified_evidence"] = copy.deepcopy(candidate["evidence"])
        assessment_context["evidence_digest"] = digest(candidate["evidence"])
        receipt = make_curator_result(candidate, assessment_context)
        context = {
            "selection_registry": registry,
            "receipts": {candidate["candidate_id"]: receipt},
            "candidate_contexts": {
                candidate["candidate_id"]: assessment_context,
            },
            "today_utc": TODAY,
        }

        original_registry = copy.deepcopy(registry)
        with self.assertRaisesRegex(ValueError, "selection_candidate_not_ready"):
            knowledge_domains.plan_selection(candidate, context)
        self.assertEqual(registry, original_registry)

    def test_legacy_evidence_returns_only_after_independent_authenticated_readmission(self):
        candidate, assessment_context, registry, receipt = (
            _existing_source_selection_candidate()
        )
        context = {
            "selection_registry": registry,
            "receipts": {candidate["candidate_id"]: receipt},
            "candidate_contexts": {
                candidate["candidate_id"]: assessment_context,
            },
            "today_utc": TODAY,
        }

        try:
            files = knowledge_domains.plan_selection(candidate, context)
        except (ValueError, KeyError, TypeError) as error:
            self.fail(f"independent authenticated readmission was rejected: {error}")

        admitted = json.loads(files["registry/model-selection.json"])
        model_selection.validate(admitted)
        source = next(row for row in admitted["sources"] if row["id"] == "openai-selection")
        evidence = next(row for row in admitted["evidence"] if row["id"] == "MS-003")
        self.assertEqual(source["verification_state"], "ACTIVE")
        self.assertEqual(evidence["state"], "ACTIVE")
        self.assertEqual(
            [row["id"] for row in model_selection.project_v1(admitted, TODAY)["evidence"]],
            ["MS-003"],
        )

    def test_v1_migration_preserves_five_sources_and_twelve_evidence_rows(self):
        migrated = model_selection.migrate_v1(self.legacy)

        self.assertEqual(migrated["schema_version"], 2)
        self.assertEqual(len(migrated["sources"]), 5)
        self.assertEqual(len(migrated["evidence"]), 12)
        self.assertEqual(migrated["tasks"], self.legacy["tasks"])
        self.assertEqual(migrated["models"], self.legacy["models"])
        for old, new in zip(self.legacy["sources"], migrated["sources"]):
            self.assertEqual(
                {key: new[key] for key in old},
                {**old, "content_sha256": None},
            )
            self.assertEqual(new["verification_state"], "UNVERIFIED")
            self.assertIsNone(new["last_attempt_at"])
            self.assertIsNone(new["last_error"])
            self.assertEqual(new["trust_anchor_id"], old["id"])
            self.assertIsNone(new["observed_link"])
        for old, new in zip(self.legacy["evidence"], migrated["evidence"]):
            self.assertEqual({key: new[key] for key in old}, old)
            self.assertEqual(new["state"], "UNVERIFIED")
            self.assertEqual(new["state_reason"], "legacy_unverified")
            self.assertIsNone(new["source_sha256"])
            self.assertIsNone(new["evidence_locator"])
        self.assertEqual(model_selection.validate(migrated), migrated)

    def test_v1_compatibility_fixture_is_independent_of_live_registry(self):
        live_registry = copy.deepcopy(model_selection.load())
        added_source = copy.deepcopy(live_registry["sources"][0])
        added_source["id"] = "future-source"
        live_registry["sources"].append(added_source)
        added_evidence = copy.deepcopy(live_registry["evidence"][0])
        added_evidence["id"] = "MS-FUTURE"
        live_registry["evidence"].append(added_evidence)

        with patch.object(model_selection, "load", return_value=live_registry):
            fixture = v1_data()

        self.assertEqual(
            [row["id"] for row in fixture["sources"]],
            ["openai-selection", "anthropic-selection", "kimi-k27-card",
             "kimi-k3-card", "glm5-card"],
        )
        self.assertEqual(len(fixture["evidence"]), 12)

    def test_v2_active_evidence_requires_matching_hash_locator_and_dates(self):
        migrated = model_selection.migrate_v1(self.legacy)
        source = next(row for row in migrated["sources"] if row["id"] == "openai-selection")
        row = next(row for row in migrated["evidence"] if row["id"] == "MS-003")
        verified_evidence(source, row)

        self.assertEqual(model_selection.validate(migrated), migrated)

        for mutate in (
            lambda value: value["sources"][0].update(content_sha256=None),
            lambda value: value["evidence"][2].update(source_sha256="0" * 64),
            lambda value: value["evidence"][2]["evidence_locator"].update(end=True),
            lambda value: value["evidence"][2].update(state="ACTIVE", state_reason="unknown"),
        ):
            invalid = copy.deepcopy(migrated)
            mutate(invalid)
            with self.subTest(invalid=invalid["evidence"][2]), self.assertRaises(ValueError):
                model_selection.validate(invalid)

    def test_v2_validation_rejects_unhashable_state_values_as_schema_errors(self):
        migrated = model_selection.migrate_v1(self.legacy)
        for collection, field in (
            ("sources", "verification_state"),
            ("sources", "last_error"),
            ("evidence", "state"),
        ):
            invalid = copy.deepcopy(migrated)
            invalid[collection][0][field] = {"not": "a scalar"}
            with self.subTest(collection=collection, field=field), self.assertRaises(ValueError):
                model_selection.validate(invalid)

    def test_v2_active_selection_uses_exact_model_and_task_with_confirmation(self):
        migrated = model_selection.migrate_v1(self.legacy)
        source = next(row for row in migrated["sources"] if row["id"] == "openai-selection")
        row = next(row for row in migrated["evidence"] if row["id"] == "MS-003")
        verified_evidence(source, row)

        confirmed = model_selection.select(
            migrated, "implementation", ["gpt-6.2-sol", "unknown-model"], True, TODAY,
        )
        unconfirmed = model_selection.select(
            migrated, "implementation", ["gpt-6.2-sol"], False, TODAY,
        )

        by_id = {item["model_id"]: item for item in confirmed["results"]}
        self.assertEqual(by_id["gpt-6.2-sol"]["status"], "CONDITIONAL")
        self.assertEqual([item["id"] for item in by_id["gpt-6.2-sol"]["evidence"]], ["MS-003"])
        self.assertEqual(by_id["unknown-model"]["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(unconfirmed["results"][0]["status"], "INSUFFICIENT_EVIDENCE")
        self.assertIsNone(confirmed["ranking"])
        self.assertEqual(confirmed["comparison"], "NOT_COMPARABLE")

    def test_changed_source_hash_keeps_old_claim_stale_and_out_of_public_projection(self):
        migrated = model_selection.migrate_v1(self.legacy)
        source = next(row for row in migrated["sources"] if row["id"] == "openai-selection")
        row = next(row for row in migrated["evidence"] if row["id"] == "MS-003")
        verified_evidence(source, row)
        new_hash = hashlib.sha256(b"verified changed source content").hexdigest()
        source["verification_state"] = "STALE"
        source["content_sha256"] = new_hash
        source["last_attempt_at"] = TODAY + "T00:00:00Z"
        source["last_error"] = "verified_changed"
        row["state"] = "STALE"
        row["state_reason"] = "verified_changed"

        try:
            model_selection.validate(migrated)
        except ValueError as error:
            self.fail(f"stale historical evidence was rejected: {error}")
        self.assertEqual(model_selection.project_v1(migrated, TODAY)["evidence"], [])

    def test_withdrawn_evidence_never_enters_public_matrix_or_selection(self):
        migrated = model_selection.migrate_v1(self.legacy)
        source = next(row for row in migrated["sources"] if row["id"] == "openai-selection")
        row = next(row for row in migrated["evidence"] if row["id"] == "MS-003")
        verified_evidence(source, row)
        row["state"] = "WITHDRAWN"
        row["state_reason"] = "withdrawn"

        model_selection.validate(migrated)
        self.assertEqual(model_selection.project_v1(migrated, TODAY)["evidence"], [])
        self.assertEqual(model_selection.snapshot(migrated, TODAY)["matrix"]["implementation"], [])
        result = model_selection.select(
            migrated, "implementation", ["gpt-6.2-sol"], True, TODAY,
        )
        self.assertEqual(result["results"][0]["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(result["results"][0]["evidence"], [])

    def test_public_v1_projection_filters_nonactive_and_expired_rows_everywhere(self):
        migrated = model_selection.migrate_v1(self.legacy)
        openai = next(row for row in migrated["sources"] if row["id"] == "openai-selection")
        active = next(row for row in migrated["evidence"] if row["id"] == "MS-003")
        verified_evidence(openai, active)
        kimi = next(row for row in migrated["sources"] if row["id"] == "kimi-k3-card")
        expired = next(row for row in migrated["evidence"] if row["id"] == "MS-011")
        verified_evidence(kimi, expired, inspected="2026-09-05", expires="2026-12-03")

        public = model_selection.project_v1(migrated, TODAY)
        snapshot = model_selection.snapshot(migrated, TODAY)

        self.assertEqual(set(public), {
            "schema_version", "policy", "tasks", "models", "sources",
            "evidence", "benchmarks", "evaluations",
        })
        self.assertEqual(public["schema_version"], 1)
        self.assertEqual([row["id"] for row in public["evidence"]], ["MS-003"])
        self.assertTrue(all(row["content_sha256"] is None for row in public["sources"]))
        self.assertEqual(set(public["sources"][0]), model_selection.RECORD_FIELDS["sources"])
        self.assertEqual(
            [row["id"] for row in snapshot["matrix"]["implementation"][0]["evidence"]],
            ["MS-003"],
        )
        self.assertEqual(snapshot["matrix"]["long-horizon-coding"], [])
        expected = hashlib.sha256(json.dumps(
            public, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        self.assertEqual(snapshot["selection_sha256"], expected)

    def test_discovery_anchor_requires_scoped_official_link_and_registered_model(self):
        migrated = model_selection.migrate_v1(self.legacy)
        migrated["sources"].append({
            "id": "openai-model-guide",
            "publisher": "OpenAI",
            "url": "https://developers.openai.com/api/docs/models/gpt-6.2-sol",
            "model_ids": ["gpt-6.2-sol"],
            "kind": "official_recommendation",
            "inspected": "2026-12-04",
            "expires": "2027-03-04",
            "content_sha256": None,
            "verification_state": "UNVERIFIED",
            "last_attempt_at": None,
            "last_error": None,
            "trust_anchor_id": "openai-models",
            "observed_link": "https://developers.openai.com/api/docs/models/gpt-6.2-sol",
        })

        self.assertEqual(model_selection.validate(migrated), migrated)
        invalid = copy.deepcopy(migrated)
        invalid["sources"][-1]["url"] = "https://example.net/models/gpt-6.2-sol"
        invalid["sources"][-1]["observed_link"] = invalid["sources"][-1]["url"]
        with self.assertRaises(ValueError):
            model_selection.validate(invalid)
        migrated["sources"][-1]["trust_anchor_id"] = "untrusted-index"
        with self.assertRaises(ValueError):
            model_selection.validate(migrated)

    def test_legacy_v1_input_remains_valid_and_selectable(self):
        self.assertEqual(model_selection.validate(self.legacy), self.legacy)
        result = model_selection.select(
            self.legacy, "implementation", ["gpt-6.2-sol"], True, TODAY,
        )
        self.assertEqual(result["status"], "CONDITIONAL")
        self.assertEqual(result["results"][0]["evidence"][0]["id"], "MS-003")
