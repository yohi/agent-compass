import copy
import hashlib
import json
import unittest
from unittest.mock import patch

import auto_adoption
import discovery
import knowledge_batch
import knowledge_domains
from knowledge_state import InMemoryStore, empty_state
from knowledge_types import canonical, revision_digest
from knowledge_pipeline_fixtures import (
    make_candidate, make_context, make_curator_result, make_shared_context,
)
from test_knowledge_registration import (
    INDEX_ID, LINK, index_observation, registration_context, registry_context,
)


class BatchEndpoint:
    def __init__(self):
        self.created = {}
        self.create_count = 0
        self.readback_failures = 0
        self.advance_master_on_readback = False
        self.store = None
        self.current_master = "e" * 40
        self.current_batch_head = None
        self.snapshot = None
        self.canonical_merge_calls = 0
        self.replan_snapshot_calls = 0

    def current_ref(self, ref):
        if ref == "master":
            return self.current_master
        if ref.startswith("knowledge-batches/"):
            return self.current_batch_head
        raise ValueError("unknown_ref")

    def find_batch(self, batch_id):
        return copy.deepcopy(self.created.get(batch_id))

    def create_batch(self, batch_id, base, branch, files, expected_tree):
        self.create_count += 1
        state = self.store.load()[1]
        self.assert_batched_before_write = state["batches"][batch_id]["status"] == "BATCHED"
        self.assert_candidates_batched_before_write = all(
            state["candidates"][item["candidate_id"]]["state"] == "BATCHED"
            for item in state["batches"][batch_id]["items"]
        )
        result = {
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": "b" * 40,
            "pr_number": 71,
            "expected_tree": expected_tree,
            "files": copy.deepcopy(files),
        }
        self.created[batch_id] = copy.deepcopy(result)
        self.current_batch_head = result["head"]
        return result

    def read_batch(self, batch_id):
        if self.readback_failures:
            self.readback_failures -= 1
            raise OSError("simulated visibility delay")
        result = copy.deepcopy(self.created.get(batch_id))
        if self.advance_master_on_readback:
            self.current_master = "d" * 40
        return result

    def validation_snapshot(self, batch_id, base, head, authority):
        return copy.deepcopy(self.snapshot)

    def current_control_epoch(self):
        if hasattr(self, "current_epoch"):
            return self.current_epoch
        return self.snapshot["run"]["control_epoch"]

    def canonical_merge(self, batch_id):
        self.canonical_merge_calls += 1
        return copy.deepcopy(self.canonical_merge_result)

    def replan_snapshot(self, batch_id, base):
        self.replan_snapshot_calls += 1
        return copy.deepcopy(self.replan_snapshot_result)


def batch_fixture(count=3, *, blocked=(), dependencies=None):
    dependencies = dependencies or {}
    candidates = []
    contexts = {}
    for index in range(count):
        candidate_id = hashlib.sha256(f"candidate-{index}".encode()).hexdigest()
        candidate = make_candidate(
            candidate_id=candidate_id,
            en=f"Require authenticated requests for workflow {index}.",
            ja=f"workflow {index} では認証済みリクエストを要求する。",
            dependencies=dependencies.get(index, []),
        )
        candidates.append(candidate)
        contexts[candidate_id] = make_context(candidate)

    context = copy.deepcopy(contexts[candidates[0]["candidate_id"]])
    context["receipts"] = {}
    context["candidate_contexts"] = contexts
    for index, candidate in enumerate(candidates):
        candidate_context = contexts[candidate["candidate_id"]]
        context["receipts"][candidate["candidate_id"]] = make_curator_result(
            candidate,
            candidate_context,
            risk="HIGH" if index in blocked else "LOW",
        )
    return candidates, context


def shared_batch_context(context):
    fields = (
        "registry_sha256", "sources", "targets", "practices", "generation",
        "audit", "selection_registry", "source_snapshots", "conflicts",
        "today_utc", "context_digest", "policy_identity", "master_sha",
        "workflow_blob_sha", "control_epoch",
    )
    return {field: copy.deepcopy(context[field]) for field in fields}


def persisted_batch(plan, **fields):
    record = {"schema_version": 1}
    for key in (
        "batch_id", "base", "record_digests", "file_digests",
        "expected_tree", "policy_identity", "control_epoch",
    ):
        record[key] = copy.deepcopy(plan[key])
    record["items"] = [
        {
            key: copy.deepcopy(item[key])
            for key in (
                "candidate_id", "receipt_pointer", "receipt_sha256",
                "revision_digest", "evidence_digest", "context_digest",
                "policy_identity", "decision_kind", "receipt_master_sha",
                "receipt_workflow_blob_sha",
            )
        }
        for item in plan["items"]
    ]
    record["receipt_path"] = f"adoptions/{plan['batch_id']}.json"
    record.update(fields)
    return record


def candidate_store(candidates, batch=None):
    state = empty_state()
    state["candidates"] = {
        candidate["candidate_id"]: copy.deepcopy(candidate)
        for candidate in candidates
    }
    if batch is not None:
        state["batches"][batch["batch_id"]] = copy.deepcopy(batch)
    return InMemoryStore(state)


def batch_authority(plan, *, validation_epoch=None, receipt_master_sha=None):
    epoch = plan["control_epoch"]
    receipt_master = plan["base"] if receipt_master_sha is None else receipt_master_sha
    return {
        "receipt": {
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
            "control_epoch": epoch,
            "master_sha": receipt_master,
        },
        "validation": {
            "repository": "yohi/agent-compass",
            "workflow_path": ".github/workflows/validate.yml",
            "workflow_blob_sha": "a" * 40,
            "run_id": 42,
            "run_attempt": 1,
            "job_id": 43,
            "control_epoch": epoch if validation_epoch is None else validation_epoch,
            "master_sha": plan["base"],
        },
    }


def valid_validation_snapshot(plan, context, *, head="b" * 40):
    base_tree = {"README.md": ("100644", "blob", "1" * 40)}
    head_tree = copy.deepcopy(base_tree)
    for path, content in plan["files"].items():
        head_tree[path] = ("100644", "blob", auto_adoption.blob_id(content))
    return {
        "master_sha": plan["base"],
        "base": plan["base"],
        "head": head,
        "branch": f"knowledge-batches/{plan['batch_id']}",
        "protected": True,
        "checks": {
            "head_sha": head,
            "required": ["validate"],
            "runs": {"validate": {"head_sha": head, "conclusion": "success"}},
        },
        "run": {
            "repository": "yohi/agent-compass",
            "workflow_path": ".github/workflows/validate.yml",
            "workflow_blob_sha": "a" * 40,
            "run_id": 42,
            "run_attempt": 1,
            "job_id": 43,
            "control_epoch": plan["control_epoch"],
            "master_sha": plan["base"],
            "event": "pull_request",
            "branch": f"knowledge-batches/{plan['batch_id']}",
            "status": "completed",
            "conclusion": "success",
        },
        "tree": plan["files"],
        "base_tree": base_tree,
        "head_tree": head_tree,
        "shared_context": shared_batch_context(context),
        "contexts": validation_contexts(context),
    }


def validation_contexts(context):
    result = copy.deepcopy(context["candidate_contexts"])
    for candidate_context in result.values():
        candidate_context["candidate_state"] = "BATCHED"
    return result


def batch_endpoint_snapshot(plan, context, base_tree, head_tree):
    """Snapshot payload for a prepared batch branch served by the git endpoint."""
    filled_head_tree = copy.deepcopy(head_tree)
    for path, content in plan["files"].items():
        filled_head_tree[path] = ("100644", "blob", auto_adoption.blob_id(content))
    return {
        "master_sha": plan["base"],
        "base": plan["base"],
        "head": "b" * 40,
        "branch": f"knowledge-batches/{plan['batch_id']}",
        "protected": True,
        "checks": {
            "head_sha": "b" * 40,
            "required": ["validate"],
            "runs": {
                "validate": {"head_sha": "b" * 40, "conclusion": "success"}
            },
        },
        "run": {
            "repository": "yohi/agent-compass",
            "workflow_path": ".github/workflows/validate.yml",
            "workflow_blob_sha": "a" * 40,
            "run_id": 42,
            "run_attempt": 1,
            "job_id": 43,
            "control_epoch": plan["control_epoch"],
            "master_sha": plan["base"],
            "event": "pull_request",
            "branch": f"knowledge-batches/{plan['batch_id']}",
            "status": "completed",
            "conclusion": "success",
        },
        "tree": plan["files"],
        "base_tree": base_tree,
        "head_tree": filled_head_tree,
        "shared_context": shared_batch_context(context),
        "contexts": validation_contexts(context),
    }


def registration_component():
    """Return one curated SOURCE_REGISTER candidate with its binding context."""
    canonical_registry = registry_context()
    indexes = discovery.load_indexes(canonical_registry["targets"])
    index = indexes[INDEX_ID]
    observed = index_observation(index)
    source = next(
        item for item in knowledge_domains.discover_candidates(
            {INDEX_ID: index}, [observed], canonical_registry,
        )
        if item["type"] == "SOURCE_REGISTER"
        and item["proposed"]["candidate_value"] == LINK
    )
    source["state"] = "CURATED"
    source["attempts"]["curation"] = 1
    binding = registration_context(source, index, observed)
    target_source_id = source["proposed"]["source_id"]
    target_url = source["proposed"]["source_url"]
    target_text = observed["normalized_content"]
    target_digest = hashlib.sha256(target_text.encode("utf-8")).hexdigest()
    source["evidence"].append({
        "source_id": target_source_id,
        "source_sha256": target_digest,
        "locator": {
            "unit": "unicode-codepoint",
            "start": 0,
            "end": len(target_text),
            "excerpt_sha256": target_digest,
        },
    })
    binding["verified_evidence"] = copy.deepcopy(source["evidence"])
    binding["evidence_digest"] = hashlib.sha256(canonical(source["evidence"])).hexdigest()
    binding["source_snapshots"][target_source_id] = {
        "final_url": target_url,
        "normalized_content": target_text,
        "complete": True,
        "sha256": target_digest,
    }
    binding["registration_snapshots"][target_url] = {
        "final_url": target_url,
        "normalized_content": target_text,
        "complete": True,
        "sha256": target_digest,
        "format": index["format"],
    }
    binding["sources"][target_source_id] = {
        "id": target_source_id,
        "publisher": index["publisher"],
        "url": target_url,
        "target": source["target"],
        "kind": "official-docs",
        "format": index["format"],
    }
    return source, binding


def resign_plan(plan):
    """Make a self-consistent untrusted envelope after changing one claim."""
    files = copy.deepcopy(plan["files"])
    old_receipt_path = f"adoptions/{plan['batch_id']}.json"
    files.pop(old_receipt_path)
    data_digests = {
        path: hashlib.sha256(content.encode()).hexdigest()
        for path, content in files.items()
    }
    identity = {
        "base": plan["base"],
        "policy_identity": plan["policy_identity"],
        "control_epoch": plan["control_epoch"],
        "items": plan["items"],
        "file_digests": data_digests,
        "record_digests": plan["record_digests"],
    }
    batch_id = hashlib.sha256(canonical(identity)).hexdigest()
    receipt = {
        "schema_version": 1,
        "kind": "KNOWLEDGE_BATCH",
        "batch_id": batch_id,
        **identity,
    }
    receipt_path = f"adoptions/{batch_id}.json"
    files[receipt_path] = json.dumps(
        receipt,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ) + "\n"
    all_digests = {
        path: hashlib.sha256(content.encode()).hexdigest()
        for path, content in files.items()
    }
    plan["batch_id"] = batch_id
    plan["files"] = dict(sorted(files.items()))
    plan["file_digests"] = dict(sorted(all_digests.items()))
    plan["expected_tree"] = hashlib.sha256(canonical({
        "base": plan["base"],
        "files": all_digests,
    })).hexdigest()


def ordinary_source_fixture(source_ids, *, semantic=False, prior_hash=False):
    """Use real canonical source rows and synthetic observations/receipts."""
    context = make_shared_context(today_utc="2026-12-09")
    context.update(receipts={}, candidate_contexts={})
    candidates = []
    authority = {
        **batch_authority({"base": context["master_sha"],
                           "control_epoch": context["control_epoch"]})["receipt"],
        "run_id": 101, "run_attempt": 1, "job_id": 102,
    }
    for index, source_id in enumerate(source_ids):
        # Keep real source identities/schema, independent of live maintenance.
        source = context["sources"][source_id]
        for field in ("content_sha256", "verification_state", "inspected",
                      "expires", "last_attempt_at", "last_error"):
            source.pop(field, None)
        if prior_hash:
            source.update(content_sha256="a" * 64, verification_state="ACTIVE",
                          inspected="2026-11-27", expires="2027-02-25")
        content = "Synthetic verified source content for " + source_id
        observed_hash = hashlib.sha256(content.encode()).hexdigest()
        fetch = {
            "status": "VERIFIED_CHANGED", "normalized_content": content,
            "sha256": observed_hash, "complete": True, "final_url": source["url"],
        }
        entries = knowledge_domains.observe_source(
            source, fetch, {**context, "evidence": []}, context["today_utc"],
        )
        entry = next(row for row in entries if row["candidate"]["type"] == "SOURCE_UPDATE"
                     and row["candidate"]["operation_kind"] == (
                         "SEMANTIC" if semantic else "SUPPRESS"
                     ))
        candidate = entry["candidate"]
        candidate["state"] = "CURATED" if semantic else "READY"
        ident = candidate["candidate_id"]
        scoped = {
            **copy.deepcopy(shared_batch_context(context)),
            "verified_evidence": copy.deepcopy(candidate["evidence"]),
            "evidence_digest": hashlib.sha256(canonical(candidate["evidence"])).hexdigest(),
            "verified_prior_decision_pointer": entry["observation"].get("prior_decision_pointer"),
        }
        if semantic:
            scoped["source_snapshots"][source_id] = {
                "sha256": observed_hash, "normalized_content": content,
                "complete": True, "final_url": source["url"],
            }
            wrapper = make_curator_result(candidate, scoped, risk="MODERATE")
        else:
            receipt = knowledge_domains.maintenance_receipt(
                candidate, entry["observation"], scoped, authority,
            )
            wrapper = {"authenticated": True, "decision": receipt, "pointer": {
                "issue_number": authority["issue_number"], "comment_id": 1000 + index,
                "receipt_sha256": hashlib.sha256(canonical(receipt)).hexdigest(),
            }}
        context["receipts"][ident] = wrapper
        context["candidate_contexts"][ident] = scoped
        candidates.append(candidate)
    return candidates, context


class KnowledgeBatchPlanningTests(unittest.TestCase):
    def test_ordinary_source_suppression_materializes_real_registry_and_revalidates(self):
        # These are the twelve ordinary sources that were READY in the live run.
        source_ids = (
            "agent-skills", "agents-md", "anthropic-context-engineering",
            "astra-prompting", "claude-always-on-agents", "claude-code-memory",
            "claude-code-practices", "claude-prompting", "codex-harness",
            "codex-instructions", "copilot-instructions", "codex-prompting",
        )
        candidates, context = ordinary_source_fixture(source_ids)
        before = copy.deepcopy(context)
        plan = knowledge_batch.plan_batch(candidates, context)
        self.assertEqual(len(plan["items"]), 12, plan.get("omission_reasons"))
        self.assertEqual(set(plan["files"]), {
            "registry/sources.json", f"adoptions/{plan['batch_id']}.json",
        })
        updated = {row["id"]: row for row in json.loads(plan["files"]["registry/sources.json"])}
        for ident, original in before["sources"].items():
            expected = copy.deepcopy(original)
            if ident in source_ids:
                expected.update(verification_state="STALE", last_error="verified_changed",
                                last_attempt_at="2026-12-09T00:00:00Z")
            self.assertEqual(updated[ident], expected)
        self.assertEqual(set(plan["record_digests"]), {
            "registry/sources.json#" + ident for ident in source_ids
        })
        self.assertEqual(context, before)
        self.assertEqual(knowledge_batch.plan_batch(list(reversed(candidates)), context), plan)

        endpoint = BatchEndpoint()
        endpoint.current_batch_head = "b" * 40
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        with patch("knowledge_batch.authenticate_receipt", side_effect=lambda _p, c, *_:
                   context["receipts"][c["candidate_id"]]["decision"]) as authenticate:
            validated = knowledge_batch.validate_batch(
                plan, plan["base"], "b" * 40, endpoint, batch_authority(plan),
            )
        self.assertTrue(validated["valid"])
        self.assertEqual(authenticate.call_count, 12)

    def test_ordinary_fixture_is_independent_of_already_suppressed_registry(self):
        source_ids = ("copilot-instructions", "codex-prompting")
        candidates, context = ordinary_source_fixture(source_ids)
        before = knowledge_batch.plan_batch(candidates, context)
        committed = make_shared_context(today_utc="2026-12-09")
        for ident in source_ids:
            committed["sources"][ident].update(
                verification_state="STALE", last_error="verified_changed",
                last_attempt_at="2026-12-09T00:00:00Z",
            )
        with patch(__name__ + ".make_shared_context", return_value=committed):
            candidates, context = ordinary_source_fixture(source_ids)
        after = knowledge_batch.plan_batch(candidates, context)
        self.assertEqual(before, after)
        self.assertEqual(len(after["record_digests"]), 2)

    def test_ordinary_source_suppression_preserves_last_good_metadata(self):
        candidates, context = ordinary_source_fixture(("agent-skills",), prior_hash=True)
        plan = knowledge_batch.plan_batch(candidates, context)
        source = next(row for row in json.loads(plan["files"]["registry/sources.json"])
                      if row["id"] == "agent-skills")
        old = context["sources"]["agent-skills"]
        for field in ("content_sha256", "checked", "inspected", "expires", "url", "target"):
            self.assertEqual(source[field], old[field])
        self.assertEqual(source["verification_state"], "STALE")

    def test_ordinary_semantic_source_update_requires_adopt_and_stays_stale(self):
        candidates, context = ordinary_source_fixture(("agent-skills",), semantic=True)
        candidate = candidates[0]
        ident = candidate["candidate_id"]
        plan = knowledge_batch.plan_batch(candidates, context)
        updated = next(row for row in json.loads(plan["files"]["registry/sources.json"])
                       if row["id"] == candidate["source_id"])
        self.assertEqual(updated["content_sha256"], candidate["source_sha256"])
        self.assertEqual(updated["verification_state"], "STALE")
        self.assertEqual(updated["checked"], context["sources"][candidate["source_id"]]["checked"])
        self.assertNotIn("registry/model-selection.json", plan["files"])
        self.assertNotIn("registry/practices.json", plan["files"])
        context["receipts"][ident] = make_curator_result(
            candidate, context["candidate_contexts"][ident], verdict="REJECT",
        )
        denied = knowledge_batch.plan_batch(candidates, context)
        self.assertEqual(denied["status"], "NO_ELIGIBLE_COMPONENTS")
        self.assertEqual(denied["omission_reasons"][0]["reason"], "source_update_not_ready")

    def test_ordinary_source_update_conflict_or_stale_record_is_not_materialized(self):
        candidates, context = ordinary_source_fixture(("agent-skills",))
        context["sources"]["agent-skills"]["checked"] = "2026-12-08"
        denied = knowledge_batch.plan_batch(candidates, context)
        self.assertEqual(denied["status"], "NO_ELIGIBLE_COMPONENTS")
        self.assertEqual(denied["omission_reasons"][0]["reason"], "source_update_record_changed")
        candidates, context = ordinary_source_fixture(("kimi-k27-card",))
        denied = knowledge_batch.plan_batch(candidates, context)
        self.assertEqual(denied["status"], "NO_ELIGIBLE_COMPONENTS")
        self.assertEqual(denied["omission_reasons"][0]["reason"], "source_update_domain_conflict")

    def test_validation_authority_accepts_exact_pull_request_ci_workflow(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        authority = batch_authority(plan)
        authority["validation"]["workflow_path"] = (
            ".github/workflows/validate.yml"
        )

        receipt, validation = knowledge_batch._validation_authority(
            plan, plan["base"], authority,
        )

        self.assertEqual(receipt["repository"], "yohi/agent-compass")
        self.assertEqual(
            validation["workflow_path"], ".github/workflows/validate.yml",
        )

    def test_validation_snapshot_requires_exact_pull_request_run_identity(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        head = "b" * 40
        endpoint = BatchEndpoint()
        endpoint.current_master = plan["base"]
        endpoint.current_batch_head = head
        endpoint.snapshot = valid_validation_snapshot(plan, context, head=head)
        endpoint.snapshot["run"].update({
            "workflow_path": ".github/workflows/validate.yml",
            "event": "pull_request",
            "branch": f"knowledge-batches/{plan['batch_id']}",
            "status": "completed",
            "conclusion": "success",
        })
        authority = batch_authority(plan)
        authority["validation"]["workflow_path"] = (
            ".github/workflows/validate.yml"
        )
        pair = knowledge_batch._validation_authority(
            plan, plan["base"], authority,
        )

        snapshot, _contexts, _shared = (
            knowledge_batch._validate_validation_snapshot(
                plan, plan["base"], head, endpoint, pair,
            )
        )

        self.assertEqual(snapshot["run"]["event"], "pull_request")
        self.assertEqual(
            snapshot["run"]["branch"],
            f"knowledge-batches/{plan['batch_id']}",
        )

    def test_26_independent_candidates_select_first_25_deterministically(self):
        candidates, context = batch_fixture(26)
        expected = sorted(item["candidate_id"] for item in candidates)[:25]

        first = knowledge_batch.plan_batch(candidates, context)
        second = knowledge_batch.plan_batch(list(reversed(candidates)), context)

        self.assertEqual(
            [item["candidate_id"] for item in first["items"]],
            expected,
        )
        self.assertEqual(
            first["items"][0]["revision_digest"],
            revision_digest(next(c for c in candidates
                                 if c["candidate_id"] == first["items"][0]["candidate_id"])),
        )
        self.assertEqual(first["batch_id"], second["batch_id"])
        self.assertEqual(first["items"], second["items"])

    def test_dependency_component_over_limit_is_never_split(self):
        dependencies = {
            index: [
                hashlib.sha256(f"candidate-{index - 1}".encode()).hexdigest()
            ]
            for index in range(1, 26)
        }
        candidates, context = batch_fixture(26, dependencies=dependencies)

        plan = knowledge_batch.plan_batch(candidates, context, limit=25)

        self.assertEqual(plan["items"], [])
        self.assertTrue(any(len(group) == 26 for group in plan["omitted_components"]))

    def test_blocked_component_does_not_block_independent_ready_candidate(self):
        second_id = hashlib.sha256(b"candidate-1").hexdigest()
        candidates, context = batch_fixture(
            3,
            blocked={1},
            dependencies={0: [second_id]},
        )

        plan = knowledge_batch.plan_batch(candidates, context)

        self.assertEqual(
            [item["candidate_id"] for item in plan["items"]],
            [candidates[2]["candidate_id"]],
        )
        self.assertEqual(len(plan["omitted_components"]), 1)

    def test_materialization_reason_allowlist_never_leaks_exception_text(self):
        candidate, context = batch_fixture(1)
        marker = "untrusted-url-and-secret-marker"

        for error in (
            ValueError(marker), TypeError(marker), KeyError(marker),
        ):
            with self.subTest(error=type(error).__name__), patch.object(
                knowledge_batch, "_materialize_component", side_effect=error,
            ):
                plan = knowledge_batch.plan_batch(candidate, context)

            self.assertEqual(plan["status"], "NO_ELIGIBLE_COMPONENTS")
            self.assertEqual(
                plan["omission_reasons"][0]["reason"],
                "component_materialization_rejected",
            )
            self.assertNotIn(marker, json.dumps(plan))

    def test_mixed_independent_components_validate_component_wise(self):
        practice_candidates, practice_context = batch_fixture(1)
        practice = practice_candidates[0]
        registration_candidate, registration_binding = registration_component()
        binding = copy.deepcopy(practice_context)
        binding["sources"] = copy.deepcopy(registration_binding["sources"])
        binding["candidate_contexts"][registration_candidate["candidate_id"]] = \
            copy.deepcopy(registration_binding)
        binding["receipts"][registration_candidate["candidate_id"]] = make_curator_result(
            registration_candidate, registration_binding,
        )
        binding["source_snapshots"] = {
            **copy.deepcopy(practice_context["source_snapshots"]),
            **copy.deepcopy(registration_binding["source_snapshots"]),
        }
        expected_ids = sorted(
            [practice["candidate_id"], registration_candidate["candidate_id"]],
        )

        planned = knowledge_batch.plan_batch([practice, registration_candidate], binding)

        self.assertEqual(
            [item["candidate_id"] for item in planned["items"]],
            expected_ids,
        )
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(planned, binding)
        endpoint.current_batch_head = "b" * 40
        decisions = {
            ident: copy.deepcopy(row["decision"])
            for ident, row in binding["receipts"].items()
        }

        with patch(
            "knowledge_batch.authenticate_receipt",
            side_effect=lambda _pointer, candidate, *_args: decisions[
                candidate["candidate_id"]
            ],
        ):
            result = knowledge_batch.validate_batch(
                planned, planned["base"], "b" * 40, endpoint, batch_authority(planned),
            )

        self.assertTrue(result["valid"])
        self.assertEqual(result["batch_id"], planned["batch_id"])
        self.assertEqual(result["status"], "VALIDATED")

    def test_prepare_records_batched_before_side_effect_and_is_idempotent_after_crash(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        store = candidate_store(candidates)
        endpoint = BatchEndpoint()
        endpoint.store = store
        endpoint.readback_failures = 1

        with self.assertRaisesRegex(ValueError, "batch_prepare_unavailable"):
            knowledge_batch.prepare_batch(plan, endpoint, store)

        state = store.load()[1]
        self.assertEqual(state["batches"][plan["batch_id"]]["status"], "BATCHED")
        self.assertEqual(
            set(state["batches"][plan["batch_id"]]["items"][0]),
            {
                "candidate_id", "receipt_pointer", "receipt_sha256",
                "revision_digest", "evidence_digest", "context_digest",
                "policy_identity", "decision_kind", "receipt_master_sha",
                "receipt_workflow_blob_sha",
            },
        )
        self.assertTrue(endpoint.assert_batched_before_write)
        prepared = knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(prepared["status"], "PREPARED")
        self.assertEqual(endpoint.create_count, 1)
        self.assertTrue(endpoint.assert_candidates_batched_before_write)

    def test_untrusted_prepared_state_is_reconciled_against_endpoint(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        store = candidate_store(candidates)
        state_head, state = store.load()
        state["batches"][plan["batch_id"]] = persisted_batch(
            plan,
            status="PREPARED",
            branch=f"knowledge-batches/{plan['batch_id']}",
            head="9" * 40,
            pr_number=99,
        )
        store.commit(state_head, state)
        endpoint = BatchEndpoint()
        endpoint.store = store

        prepared = knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(prepared["head"], "b" * 40)
        self.assertEqual(prepared["pr_number"], 71)
        self.assertEqual(endpoint.create_count, 1)

    def test_prepared_batch_reuses_its_live_branch_and_pr_without_recreating(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        prepared_row = {
            **persisted_batch(plan),
            "status": "PREPARED",
            "branch": f"knowledge-batches/{plan['batch_id']}",
            "head": "b" * 40,
            "pr_number": 71,
        }
        for candidate in candidates:
            candidate["state"] = "BATCHED"
        store = candidate_store(candidates, prepared_row)
        endpoint = BatchEndpoint()
        endpoint.store = store
        endpoint.created = {
            plan["batch_id"]: {
                "batch_id": plan["batch_id"],
                "base": plan["base"],
                "branch": f"knowledge-batches/{plan['batch_id']}",
                "head": "b" * 40,
                "pr_number": 71,
                "expected_tree": plan["expected_tree"],
                "files": copy.deepcopy(plan["files"]),
            }
        }
        endpoint.current_batch_head = "b" * 40
        endpoint.find_batch = lambda batch_id: None

        prepared = knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(prepared["status"], "PREPARED")
        self.assertEqual(prepared["head"], "b" * 40)
        self.assertEqual(prepared["pr_number"], 71)
        self.assertEqual(endpoint.create_count, 0)
        row = store.load()[1]["batches"][plan["batch_id"]]
        self.assertEqual(row["status"], "PREPARED")
        self.assertEqual(row["head"], "b" * 40)
        self.assertEqual(row["pr_number"], 71)

    def test_unknown_persisted_batch_status_blocks_prepare(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        store = candidate_store(
            candidates,
            persisted_batch(plan, status="UNTRUSTED"),
        )
        endpoint = BatchEndpoint()
        endpoint.store = store

        with self.assertRaisesRegex(ValueError, "batch_state_conflict"):
            knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(endpoint.create_count, 0)

    def test_master_advance_during_prepare_never_records_prepared(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        store = candidate_store(candidates)
        endpoint = BatchEndpoint()
        endpoint.store = store
        endpoint.advance_master_on_readback = True

        with self.assertRaisesRegex(ValueError, "batch_base_changed"):
            knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(
            store.load()[1]["batches"][plan["batch_id"]]["status"],
            "BATCHED",
        )

    def test_forged_write_path_is_rejected_before_endpoint_or_store_effect(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        plan["files"]["evil.py"] = "print('not allowed')\n"
        store = InMemoryStore(empty_state())
        endpoint = BatchEndpoint()
        endpoint.store = store

        with self.assertRaisesRegex(ValueError, "batch_write_scope"):
            knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(endpoint.create_count, 0)
        self.assertEqual(store.load()[1]["batches"], {})

    def test_control_epoch_is_bound_into_batch_identity_before_prepare(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        plan["control_epoch"] += 1
        store = candidate_store(candidates)
        endpoint = BatchEndpoint()
        endpoint.store = store

        with self.assertRaisesRegex(ValueError, "batch_identity_mismatch"):
            knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(endpoint.create_count, 0)
        self.assertEqual(store.load()[1]["batches"], {})

    def test_noncanonical_batch_receipt_is_rejected_before_prepare(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        receipt_path = f"adoptions/{plan['batch_id']}.json"
        plan["files"][receipt_path] = " " + plan["files"][receipt_path]
        plan["file_digests"] = {
            path: hashlib.sha256(content.encode()).hexdigest()
            for path, content in plan["files"].items()
        }
        plan["expected_tree"] = hashlib.sha256(canonical({
            "base": plan["base"],
            "files": plan["file_digests"],
        })).hexdigest()
        store = candidate_store(candidates)
        endpoint = BatchEndpoint()
        endpoint.store = store

        with self.assertRaisesRegex(ValueError, "batch_receipt_canonical"):
            knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(endpoint.create_count, 0)
        self.assertEqual(store.load()[1]["batches"], {})

    def test_malformed_decision_kind_fails_closed_before_prepare(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        plan["items"][0]["decision_kind"] = []
        resign_plan(plan)
        store = candidate_store(candidates)
        endpoint = BatchEndpoint()
        endpoint.store = store

        with self.assertRaisesRegex(ValueError, "batch_item_policy"):
            knowledge_batch.prepare_batch(plan, endpoint, store)

        self.assertEqual(endpoint.create_count, 0)
        self.assertEqual(store.load()[1]["batches"], {})

    def test_validation_reauthenticates_each_receipt_and_never_calls_writer(self):
        candidates, context = batch_fixture(2)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        base_tree = {"README.md": ("100644", "blob", "1" * 40)}
        head_tree = copy.deepcopy(base_tree)
        endpoint.snapshot = batch_endpoint_snapshot(plan, context, base_tree, head_tree)
        endpoint.current_batch_head = "b" * 40
        endpoint.merge = lambda *_args, **_kwargs: self.fail("validator must not merge")
        authority = batch_authority(plan)
        authenticated = []

        def authenticate(pointer, candidate, candidate_context, _endpoint, _authority):
            authenticated.append(candidate["candidate_id"])
            row = context["receipts"][candidate["candidate_id"]]
            return copy.deepcopy(row["decision"])

        with patch("knowledge_batch.authenticate_receipt", side_effect=authenticate):
            result = knowledge_batch.validate_batch(
                plan, plan["base"], "b" * 40, endpoint, authority
            )

        self.assertEqual(set(authenticated), {c["candidate_id"] for c in candidates})
        self.assertTrue(result["valid"])
        self.assertEqual(result["head"], "b" * 40)

    def test_validation_rejects_candidate_not_in_trusted_batched_state(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.snapshot["contexts"][candidates[0]["candidate_id"]][
            "candidate_state"
        ] = "REJECTED"
        endpoint.current_batch_head = "b" * 40

        with patch(
            "knowledge_batch.authenticate_receipt",
            return_value=context["receipts"][candidates[0]["candidate_id"]]["decision"],
        ):
            with self.assertRaisesRegex(ValueError, "batch_candidate_state_conflict"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, batch_authority(plan)
                )

    def test_validation_requires_complete_shared_context_separate_from_candidates(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.snapshot.pop("shared_context")
        endpoint.current_batch_head = "b" * 40

        with patch(
            "knowledge_batch.authenticate_receipt",
            return_value=context["receipts"][candidates[0]["candidate_id"]]["decision"],
        ):
            with self.assertRaisesRegex(
                ValueError, "batch_validation_shared_context",
            ):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, batch_authority(plan),
                )

    def test_validation_materializes_against_shared_context_not_candidate_binding(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        candidate_id = candidates[0]["candidate_id"]
        binding_fields = {
            "verified_evidence", "evidence_digest", "context_digest",
            "policy_identity", "master_sha", "workflow_blob_sha",
            "control_epoch",
        }
        endpoint.snapshot["contexts"][candidate_id] = {
            key: copy.deepcopy(value)
            for key, value in context["candidate_contexts"][candidate_id].items()
            if key in binding_fields
        }
        endpoint.snapshot["contexts"][candidate_id]["candidate_state"] = "BATCHED"
        endpoint.current_batch_head = "b" * 40

        with patch(
            "knowledge_batch.authenticate_receipt",
            return_value=context["receipts"][candidate_id]["decision"],
        ):
            result = knowledge_batch.validate_batch(
                plan, plan["base"], "b" * 40, endpoint, batch_authority(plan),
            )

        self.assertTrue(result["valid"])

    def test_replan_reauthenticates_receipt_at_its_original_base(self):
        candidates, context = batch_fixture(1)
        original_base = context["master_sha"]
        context["master_sha"] = "d" * 40
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.current_master = plan["base"]
        endpoint.current_batch_head = "b" * 40
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.committed_receipt_policy_binding = lambda master: {
            "workflow_blob_sha": context["workflow_blob_sha"],
            "policy_identity": context["policy_identity"],
        } if master == original_base else self.fail("unexpected historical commit")
        seen_authorities = []

        def authenticate(pointer, candidate, candidate_context, _endpoint, authority):
            seen_authorities.append(copy.deepcopy(authority))
            return copy.deepcopy(
                context["receipts"][candidate["candidate_id"]]["decision"]
            )

        with patch("knowledge_batch.authenticate_receipt", side_effect=authenticate):
            result = knowledge_batch.validate_batch(
                plan,
                plan["base"],
                "b" * 40,
                endpoint,
                batch_authority(plan, receipt_master_sha=original_base),
            )

        self.assertTrue(result["valid"])
        self.assertEqual(len(seen_authorities), 1)
        self.assertEqual(seen_authorities[0]["master_sha"], original_base)
        # A plan or scoped binding cannot authorize reuse if the independent
        # committed policy no longer matches the current shared context.
        endpoint.committed_receipt_policy_binding = lambda master: {
            "workflow_blob_sha": context["workflow_blob_sha"],
            "policy_identity": "0" * 64,
        }
        with patch("knowledge_batch.authenticate_receipt") as authenticate:
            with self.assertRaisesRegex(ValueError, "batch_receipt_authority"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, batch_authority(plan),
                )
            authenticate.assert_not_called()

    def test_validation_rechecks_live_refs_after_receipt_authentication(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.current_batch_head = "b" * 40

        def authenticate_and_advance_master(*_args):
            endpoint.current_master = "d" * 40
            return copy.deepcopy(
                context["receipts"][candidates[0]["candidate_id"]]["decision"]
            )

        with patch(
            "knowledge_batch.authenticate_receipt",
            side_effect=authenticate_and_advance_master,
        ):
            with self.assertRaisesRegex(ValueError, "batch_master_changed"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, batch_authority(plan)
                )

    def test_validation_rechecks_required_checks_after_receipt_authentication(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.current_batch_head = "b" * 40

        def authenticate_after_check_change(*_args):
            endpoint.snapshot["checks"]["runs"]["validate"]["conclusion"] = "failure"
            return copy.deepcopy(
                context["receipts"][candidates[0]["candidate_id"]]["decision"]
            )

        with patch(
            "knowledge_batch.authenticate_receipt",
            side_effect=authenticate_after_check_change,
        ):
            with self.assertRaisesRegex(ValueError, "batch_required_checks_pending"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, batch_authority(plan)
                )

    def test_missing_or_mismatched_authenticated_receipt_blocks_validation(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.current_batch_head = "b" * 40
        valid_receipt = context["receipts"][candidates[0]["candidate_id"]]["decision"]
        cases = (
            ("missing API proof", OSError("receipt log unavailable"),
             "batch_receipt_authentication_failed"),
            ("revision mismatch", {**valid_receipt, "revision_digest": "0" * 64},
             "batch_receipt_binding_mismatch"),
            ("policy mismatch", {**valid_receipt, "policy_identity": "0" * 64},
             "batch_receipt_binding_mismatch"),
        )
        for name, proof, error in cases:
            with self.subTest(name=name):
                result = proof if isinstance(proof, Exception) else copy.deepcopy(proof)
                with patch("knowledge_batch.authenticate_receipt", side_effect=(
                    result if isinstance(result, Exception) else None
                )) as authenticate:
                    if not isinstance(result, Exception):
                        authenticate.return_value = result
                    with self.assertRaisesRegex(ValueError, error):
                        knowledge_batch.validate_batch(
                            plan, plan["base"], "b" * 40, endpoint,
                            batch_authority(plan),
                        )

    def test_validation_rechecks_live_control_epoch_after_receipt_authentication(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.current_batch_head = "b" * 40
        endpoint.current_epoch = plan["control_epoch"]

        def authenticate_after_epoch_change(*_args):
            endpoint.current_epoch += 1
            return copy.deepcopy(
                context["receipts"][candidates[0]["candidate_id"]]["decision"]
            )

        with patch(
            "knowledge_batch.authenticate_receipt",
            side_effect=authenticate_after_epoch_change,
        ):
            with self.assertRaisesRegex(ValueError, "batch_epoch_changed"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, batch_authority(plan)
                )

    def test_validation_rejects_boolean_live_control_epoch(self):
        candidates, context = batch_fixture(1)
        candidate = candidates[0]
        candidate_context = context["candidate_contexts"][candidate["candidate_id"]]
        context["control_epoch"] = 1
        candidate_context["control_epoch"] = 1
        context["receipts"][candidate["candidate_id"]] = make_curator_result(
            candidate, candidate_context
        )
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.current_batch_head = "b" * 40
        endpoint.current_epoch = True

        with self.assertRaisesRegex(ValueError, "batch_epoch_changed"):
            knowledge_batch.validate_batch(
                plan, plan["base"], "b" * 40, endpoint, batch_authority(plan)
            )

    def test_validation_rejects_boolean_run_attempt(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.snapshot["run"]["run_attempt"] = True
        endpoint.current_batch_head = "b" * 40

        with patch(
            "knowledge_batch.authenticate_receipt",
            return_value=context["receipts"][candidates[0]["candidate_id"]]["decision"],
        ):
            with self.assertRaisesRegex(ValueError, "batch_validation_run_identity"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, batch_authority(plan)
                )

    def test_validation_rejects_pending_checks_unprotected_branch_and_wrong_run_attempt(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        authority = batch_authority(plan)
        cases = (
            (
                "pending check",
                lambda snapshot, endpoint: snapshot["checks"]["runs"]["validate"].update(
                    {"conclusion": "failure"}
                ),
                "batch_required_checks_pending",
            ),
            (
                "check statuses for another head",
                lambda snapshot, endpoint: snapshot["checks"].update(
                    {"head_sha": "c" * 40}
                ),
                "batch_required_checks_head",
            ),
            (
                "individual check from another head",
                lambda snapshot, endpoint: snapshot["checks"]["runs"]["validate"].update(
                    {"head_sha": "c" * 40}
                ),
                "batch_required_check_head",
            ),
            (
                "branch protection",
                lambda snapshot, endpoint: snapshot.update({"protected": False}),
                "batch_branch_protection_denied",
            ),
            (
                "wrong run attempt",
                lambda snapshot, endpoint: snapshot["run"].update({"run_attempt": 2}),
                "batch_validation_run_identity",
            ),
            (
                "changed master",
                lambda snapshot, endpoint: setattr(endpoint, "current_master", "d" * 40),
                "batch_master_changed",
            ),
            (
                "changed batch head",
                lambda snapshot, endpoint: setattr(endpoint, "current_batch_head", "c" * 40),
                "batch_head_changed",
            ),
        )
        for name, mutate, error in cases:
            with self.subTest(name=name):
                endpoint = BatchEndpoint()
                endpoint.snapshot = valid_validation_snapshot(plan, context)
                endpoint.current_batch_head = "b" * 40
                mutate(endpoint.snapshot, endpoint)
                with self.assertRaisesRegex(ValueError, error):
                    knowledge_batch.validate_batch(
                        plan, plan["base"], "b" * 40, endpoint, authority
                    )

    def test_validation_reconstructs_the_complete_git_tree_and_rejects_extra_code(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        base_tree = {"README.md": ("100644", "blob", "1" * 40)}
        head_tree = copy.deepcopy(base_tree)
        endpoint.snapshot = batch_endpoint_snapshot(plan, context, base_tree, head_tree)
        endpoint.snapshot["head_tree"]["evil.py"] = (
            "100644", "blob", auto_adoption.blob_id("print('evil')\n"),
        )
        endpoint.current_batch_head = "b" * 40
        authority = batch_authority(plan)
        with patch("knowledge_batch.authenticate_receipt",
                   return_value=context["receipts"][candidates[0]["candidate_id"]]["decision"]):
            with self.assertRaisesRegex(ValueError, "batch_prepared_tree_mismatch"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, authority
                )

    def test_validation_rejects_git_tree_mode_and_object_type_mismatch(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = valid_validation_snapshot(plan, context)
        endpoint.snapshot["base_tree"]["README.md"] = (
            "100644", "commit", "1" * 40
        )
        endpoint.snapshot["head_tree"]["README.md"] = (
            "100644", "commit", "1" * 40
        )
        endpoint.current_batch_head = "b" * 40

        with self.assertRaisesRegex(ValueError, "batch_base_tree_invalid"):
            knowledge_batch.validate_batch(
                plan, plan["base"], "b" * 40, endpoint, batch_authority(plan)
            )

    def test_validation_recomputes_record_digests_from_trusted_materialization(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        plan["record_digests"] = {
            "BP-999": {"before": None, "after": "0" * 64},
        }
        resign_plan(plan)
        endpoint = BatchEndpoint()
        base_tree = {"README.md": ("100644", "blob", "1" * 40)}
        head_tree = copy.deepcopy(base_tree)
        endpoint.current_batch_head = "b" * 40
        endpoint.snapshot = batch_endpoint_snapshot(plan, context, base_tree, head_tree)
        authority = batch_authority(plan)
        with patch(
            "knowledge_batch.authenticate_receipt",
            return_value=context["receipts"][candidates[0]["candidate_id"]]["decision"],
        ):
            with self.assertRaisesRegex(ValueError, "batch_record_digest_mismatch"):
                knowledge_batch.validate_batch(
                    plan, plan["base"], "b" * 40, endpoint, authority
                )


class KnowledgeBatchLifecycleTests(unittest.TestCase):
    def test_terminal_batch_rows_cannot_return_to_prepared(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        for status in ("MERGED", "PUBLISHED"):
            with self.subTest(status=status):
                row = persisted_batch(plan, status=status)
                store = candidate_store(candidates, row)
                endpoint = BatchEndpoint()
                endpoint.store = store

                with self.assertRaisesRegex(ValueError, "batch_terminal"):
                    knowledge_batch.prepare_batch(plan, endpoint, store)

                self.assertEqual(endpoint.create_count, 0)
                self.assertEqual(
                    store.load()[1]["batches"][plan["batch_id"]]["status"],
                    status,
                )

    def test_published_batch_still_rechecks_canonical_merge_before_resume(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        batch = {
            **persisted_batch(plan),
            "status": "PUBLISHED",
            "head": "b" * 40,
            "branch": f"knowledge-batches/{plan['batch_id']}",
            "merge_sha": "c" * 40,
            "publication_manifest_sha256": "9" * 64,
        }
        for candidate in candidates:
            candidate["state"] = "MERGED"
        store = candidate_store(candidates, batch)
        endpoint = BatchEndpoint()
        endpoint.canonical_merge_result = {
            "status": "MERGED",
            "ancestor": True,
            "base": plan["base"],
            "batch_id": plan["batch_id"],
            "tree_digest": plan["expected_tree"],
            "receipt_digest": plan["file_digests"][
                f"adoptions/{plan['batch_id']}.json"
            ],
            "record_digests": plan["record_digests"],
            "merge_sha": "c" * 40,
        }

        reconciled = knowledge_batch.reconcile_merge(batch, endpoint, store)

        self.assertEqual(reconciled["status"], "PUBLISHED")
        self.assertEqual(
            store.load()[1]["batches"][plan["batch_id"]]["status"],
            "PUBLISHED",
        )

    def test_merge_reconciliation_uses_canonical_ancestry_and_exact_records(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        batch = {
            **persisted_batch(plan),
            "status": "PREPARED",
            "head": "b" * 40,
            "branch": f"knowledge-batches/{plan['batch_id']}",
        }
        endpoint = BatchEndpoint()
        endpoint.canonical_merge_result = {
            "status": "MERGED",
            "ancestor": True,
            "base": plan["base"],
            "batch_id": plan["batch_id"],
            "tree_digest": plan["expected_tree"],
            "receipt_digest": plan["file_digests"][
                f"adoptions/{plan['batch_id']}.json"
            ],
            "record_digests": plan["record_digests"],
            "merge_sha": "c" * 40,
        }
        endpoint.merge = lambda *_args, **_kwargs: self.fail("reconciliation must not merge")
        for candidate in candidates:
            candidate["state"] = "BATCHED"
        store = candidate_store(candidates, batch)

        result = knowledge_batch.reconcile_merge(batch, endpoint, store)

        self.assertEqual(result["status"], "MERGED")
        self.assertEqual(
            store.load()[1]["batches"][plan["batch_id"]]["merge_sha"],
            "c" * 40,
        )
        self.assertTrue(all(
            candidate["state"] == "MERGED"
            for candidate in store.load()[1]["candidates"].values()
        ))

    def test_prepared_cache_is_not_canonical_merge_proof(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        batch = persisted_batch(plan, status="PREPARED")
        for candidate in candidates:
            candidate["state"] = "BATCHED"
        store = candidate_store(candidates, batch)
        endpoint = BatchEndpoint()
        endpoint.canonical_merge_result = {"status": "NOT_MERGED"}

        pending = knowledge_batch.reconcile_merge(batch, endpoint, store)

        self.assertEqual(pending["status"], "PENDING")
        self.assertEqual(
            store.load()[1]["batches"][plan["batch_id"]]["status"],
            "PREPARED",
        )
        endpoint.canonical_merge_result = {
            "status": "MERGED",
            "ancestor": False,
            "base": plan["base"],
            "batch_id": plan["batch_id"],
            "tree_digest": plan["expected_tree"],
            "receipt_digest": plan["file_digests"][
                f"adoptions/{plan['batch_id']}.json"
            ],
            "record_digests": plan["record_digests"],
            "merge_sha": "c" * 40,
        }
        with self.assertRaisesRegex(ValueError, "batch_canonical_chain_mismatch"):
            knowledge_batch.reconcile_merge(batch, endpoint, store)
        self.assertEqual(
            store.load()[1]["batches"][plan["batch_id"]]["status"],
            "PREPARED",
        )

    def test_epoch_change_before_validation_denies_effect(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        endpoint = BatchEndpoint()
        endpoint.snapshot = {"master_sha": plan["base"], "head": "b" * 40}
        authority = batch_authority(
            plan,
            validation_epoch=plan["control_epoch"] + 1,
        )

        with self.assertRaisesRegex(ValueError, "batch_epoch_changed"):
            knowledge_batch.validate_batch(
                plan, plan["base"], "b" * 40, endpoint, authority
            )

    def test_crash_after_canonical_merge_readback_resumes_without_merging_again(self):
        class FailOnceStore(InMemoryStore):
            fail_next_commit = True

            def commit(self, expected_head, state):
                if self.fail_next_commit:
                    self.fail_next_commit = False
                    raise OSError("simulated crash before merge-state persistence")
                return super().commit(expected_head, state)

        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        batch = {
            **persisted_batch(plan),
            "status": "PREPARED",
            "head": "b" * 40,
            "branch": f"knowledge-batches/{plan['batch_id']}",
        }
        for candidate in candidates:
            candidate["state"] = "BATCHED"
        state = candidate_store(candidates, batch).load()[1]
        store = FailOnceStore(state)
        endpoint = BatchEndpoint()
        endpoint.canonical_merge_result = {
            "status": "MERGED",
            "ancestor": True,
            "base": plan["base"],
            "batch_id": plan["batch_id"],
            "tree_digest": plan["expected_tree"],
            "receipt_digest": plan["file_digests"][
                f"adoptions/{plan['batch_id']}.json"
            ],
            "record_digests": plan["record_digests"],
            "merge_sha": "c" * 40,
        }
        endpoint.merge = lambda *_args, **_kwargs: self.fail("recovery must not merge")

        with self.assertRaisesRegex(ValueError, "batch_store_unavailable"):
            knowledge_batch.reconcile_merge(batch, endpoint, store)
        resumed = knowledge_batch.reconcile_merge(batch, endpoint, store)

        self.assertEqual(resumed["status"], "MERGED")
        self.assertEqual(endpoint.canonical_merge_calls, 2)
        self.assertTrue(all(
            candidate["state"] == "MERGED"
            for candidate in store.load()[1]["candidates"].values()
        ))

    def test_changed_master_replans_without_inference_and_merge_race_only_alerts(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        batch = persisted_batch(plan, status="PREPARED")
        endpoint = BatchEndpoint()
        endpoint.current_master = "d" * 40
        endpoint.canonical_merge_result = {"status": "NOT_MERGED"}
        item = plan["items"][0]
        endpoint.replan_snapshot_result = {
            "base": endpoint.current_master,
            "control_epoch": batch["control_epoch"],
            "policy_identity": batch["policy_identity"],
            "items": {
                item["candidate_id"]: {
                    "revision_digest": item["revision_digest"],
                    "receipt_sha256": item["receipt_sha256"],
                    "evidence_digest": item["evidence_digest"],
                    "context_digest": "0" * 64,
                    "policy_identity": item["policy_identity"],
                    "receipt_master_sha": item["receipt_master_sha"],
                    "receipt_workflow_blob_sha": item["receipt_workflow_blob_sha"],
                }
            },
        }

        replanned = knowledge_batch.reconcile_merge(
            batch, endpoint, candidate_store(candidates)
        )

        self.assertEqual(replanned["status"], "REASSESS_REQUIRED")
        self.assertEqual(replanned["inference"], "REASSESS_REQUIRED")
        self.assertFalse(replanned["fresh_validation_required"])
        self.assertEqual(endpoint.replan_snapshot_calls, 1)
        endpoint.replan_snapshot_result["items"][item["candidate_id"]][
            "context_digest"
        ] = item["context_digest"]
        unrelated_change = knowledge_batch.reconcile_merge(
            batch, endpoint, candidate_store(candidates)
        )
        self.assertEqual(unrelated_change["status"], "REPLAN")
        self.assertEqual(unrelated_change["inference"], "NOT_REQUIRED")
        self.assertTrue(unrelated_change["fresh_validation_required"])
        endpoint.canonical_merge_result = {"status": "RACE"}
        alert = knowledge_batch.reconcile_merge(batch, endpoint, candidate_store(candidates))
        self.assertEqual(alert["status"], "ALERT")
        self.assertEqual(alert["reason"], "master_advanced_race")

    def test_duplicate_state_items_cannot_claim_unrelated_base_replan(self):
        candidates, context = batch_fixture(1)
        plan = knowledge_batch.plan_batch(candidates, context)
        batch = persisted_batch(plan, status="PREPARED")
        batch["items"].append(copy.deepcopy(batch["items"][0]))
        endpoint = BatchEndpoint()
        endpoint.current_master = "d" * 40
        endpoint.canonical_merge_result = {"status": "NOT_MERGED"}
        item = plan["items"][0]
        endpoint.replan_snapshot_result = {
            "base": endpoint.current_master,
            "control_epoch": plan["control_epoch"],
            "policy_identity": plan["policy_identity"],
            "items": {
                item["candidate_id"]: {
                    field: item[field]
                    for field in (
                        "revision_digest", "receipt_sha256", "evidence_digest",
                        "context_digest", "policy_identity", "receipt_master_sha",
                        "receipt_workflow_blob_sha",
                    )
                }
            },
        }

        with self.assertRaisesRegex(ValueError, "batch_replan_context_invalid"):
            knowledge_batch.reconcile_merge(batch, endpoint, candidate_store(candidates))


if __name__ == "__main__":
    unittest.main()
