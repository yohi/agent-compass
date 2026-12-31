import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import auto_adoption
import knowledge_pipeline
import knowledge_runtime_budget
import knowledge_batch
import knowledge_curator
import knowledge_domains
import knowledge_extractor
import maintenance
import knowledge_state
from knowledge_state import GitStateBackend, InMemoryStore, empty_state
from knowledge_types import canonical, revision_digest
from knowledge_pipeline_fixtures import make_candidate, make_context, make_curator_result
from test_knowledge_receipts import (
    ReceiptEndpoint,
    authority as receipt_authority,
    candidate as receipt_candidate,
    context_for as receipt_context,
    decision_receipt as curator_decision_receipt,
)


REPOSITORY = "yohi/agent-compass"
MASTER = "refs/heads/master"


def control_snapshot(authority="pipeline", mode="assisted", epoch=7):
    control = {
        "schema_version": 1,
        "epoch": epoch,
        "writer_authority": authority,
        "pipeline_mode": mode,
    }
    body = (json.dumps(control, sort_keys=True, separators=(",", ":"))
            + "\n").encode("utf-8")
    return {
        "ref": MASTER,
        "commit_sha": "e" * 40,
        "path": "registry/knowledge-control.json",
        "blob_sha": hashlib.sha1(
            f"blob {len(body)}\0".encode("ascii") + body,
        ).hexdigest(),
        "content": body,
    }


def source(ident):
    return {
        "id": ident,
        "publisher": "Fixture",
        "url": f"https://fixture.example/{ident}",
        "target": "codex",
        "kind": "official",
        "verification_state": "UNVERIFIED",
        "content_sha256": None,
        "inspected": None,
        "expires": None,
        "last_attempt_at": None,
    }


def pipeline_context(epoch=7):
    return {
        "registry_sha256": "1" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": epoch,
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "sources": {},
        "targets": {},
        "practices": {},
        "generation": {},
        "audit": {},
        "selection_registry": {},
        "source_snapshots": {},
        "today_utc": "2026-12-05",
        "evidence": [],
        "conflicts": [],
    }


def shared_pipeline_context(context):
    fields = (
        "registry_sha256", "sources", "targets", "practices", "generation",
        "audit", "selection_registry", "source_snapshots", "conflicts",
        "today_utc", "context_digest", "policy_identity", "master_sha",
        "workflow_blob_sha", "control_epoch",
    )
    return {field: copy.deepcopy(context[field]) for field in fields}


class Clock:
    def __call__(self):
        return datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


class PipelineEndpoint:
    def __init__(self, *, authority="pipeline", mode="assisted", sources=(),
                 runtime_mode=None):
        self.control = control_snapshot(authority, mode)
        self.snapshot = {
            "sources": copy.deepcopy(list(sources)),
            "evidence": [],
            "observations": [],
            "context": pipeline_context(),
            "manifest_sha256": "9" * 64,
        }
        self.runtime = {
            "repository": REPOSITORY,
            "ref": MASTER,
            "master_sha": "e" * 40,
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "workflow_blob_sha": "f" * 40,
            "control_epoch": 7,
            "run_id": 101,
            "run_attempt": 1,
            "job_id": 102,
            "event": "schedule",
            "actor": "github-actions[bot]",
            "triggering_actor": "yohi",
            "legacy_enabled": False,
            "evidence_reviewed": False,
            "mode": runtime_mode or mode,
            "pipeline_mode": runtime_mode or mode,
        }
        self.receipts = {}
        self.snapshot_calls = 0

    def read_master_control(self):
        return self.control

    def pipeline_snapshot(self):
        self.snapshot_calls += 1
        return copy.deepcopy(self.snapshot)

    def runtime_context(self):
        return copy.deepcopy(self.runtime)

    def receipt_authority(self):
        return {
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
        }


class ReceiptPipelineEndpoint(PipelineEndpoint, ReceiptEndpoint):
    def __init__(self, **kwargs):
        PipelineEndpoint.__init__(self, **kwargs)
        ReceiptEndpoint.__init__(self)


def publish_maintenance(endpoint, candidate, observation, context, authority):
    receipt = knowledge_domains.maintenance_receipt(
        candidate, observation, context, authority,
    )
    comment_id = 201 + len(endpoint.receipts)
    pointer = {
        "issue_number": 77,
        "comment_id": comment_id,
        "receipt_sha256": hashlib.sha256(canonical(receipt)).hexdigest(),
    }
    endpoint.receipts[comment_id] = receipt
    return {"candidate": copy.deepcopy(candidate), "pointer": pointer}


def authenticate_pipeline_fixture(pointer, candidate, context, *_):
    result = make_curator_result(candidate, context)
    if pointer != result["pointer"]:
        raise ValueError("fixture_receipt_pointer")
    return result["decision"]


def patch_shared_snapshot_context(endpoint, candidate, context):
    contexts = {candidate["candidate_id"]: context}
    endpoint.snapshot["context"]["candidate_contexts"] = contexts
    for field in (
        "sources", "targets", "practices", "generation", "audit",
        "selection_registry", "source_snapshots", "today_utc",
    ):
        endpoint.snapshot["context"][field] = copy.deepcopy(context[field])
    return contexts


def share_snapshot_contexts(endpoint, candidates, contexts):
    endpoint.snapshot["context"]["candidate_contexts"] = contexts
    for field in (
        "sources", "targets", "practices", "generation", "audit",
        "source_snapshots", "today_utc",
    ):
        endpoint.snapshot["context"][field] = copy.deepcopy(
            contexts[candidates[0]["candidate_id"]][field],
        )
    return contexts


def two_validated_candidates(endpoint):
    """Two independent VALIDATED pipeline candidates with isolated contexts."""
    candidates = []
    contexts = {}
    for ident in ("c" * 64, "d" * 64):
        candidate = make_candidate(candidate_id=ident)
        candidate["state"] = "VALIDATED"
        candidates.append(candidate)
        contexts[ident] = make_context(candidate)
    return candidates, share_snapshot_contexts(endpoint, candidates, contexts)


class BatchPipelineEndpoint(PipelineEndpoint):
    def __init__(self, context, store):
        super().__init__(sources=[])
        self.context = copy.deepcopy(context)
        self.snapshot["context"] = copy.deepcopy(context)
        self.store = store
        self.current_master = context["master_sha"]
        self.current_batch_head = None
        self.created = {}
        self.plan = None
        self.merge_calls = 0
        self.dispatch_calls = 0
        self.publication_started = False
        self.verified_manifest = "9" * 64
        self.observed_manifest = "9" * 64
        self.lose_merge_response = False
        self.lose_dispatch_response = False
        self.canonical_merge_result = None
        self.publication_date = "2026-12-05"
        self.publication_build_dates = []
        self.publication_results = []
        self.dispatch_observed_intents = []
        self.publication_attempt_calls = []
        self.dispatch_result = None
        self.verified_run_ids = []

    def current_ref(self, ref):
        if ref == "master":
            return self.current_master
        if ref.startswith("knowledge-batches/"):
            return self.current_batch_head
        raise ValueError("unknown_ref")

    def find_batch(self, batch_id):
        return copy.deepcopy(self.created.get(batch_id))

    def create_batch(self, batch_id, base, branch, files, expected_tree):
        self.plan = {
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": "b" * 40,
            "pr_number": 71,
            "expected_tree": expected_tree,
            "files": copy.deepcopy(files),
        }
        self.created[batch_id] = copy.deepcopy(self.plan)
        self.current_batch_head = "b" * 40
        return copy.deepcopy(self.plan)

    def read_batch(self, batch_id):
        return copy.deepcopy(self.created.get(batch_id))

    def validation_authority(self, plan):
        return {
            "receipt": {
                "repository": REPOSITORY,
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
                "control_epoch": plan["control_epoch"],
                "master_sha": plan["base"],
            },
            "validation": {
                "repository": REPOSITORY,
                "workflow_path": ".github/workflows/validate.yml",
                "workflow_blob_sha": "a" * 40,
                "run_id": 42,
                "run_attempt": 1,
                "job_id": 43,
                "control_epoch": plan["control_epoch"],
                "master_sha": plan["base"],
            },
        }

    def validation_snapshot(self, batch_id, base, head, authority):
        plan = {
            "batch_id": batch_id,
            "base": base,
            "head": head,
            "branch": f"knowledge-batches/{batch_id}",
            "files": self.plan["files"],
            "control_epoch": authority[1]["control_epoch"],
        }
        base_tree = {"README.md": ("100644", "blob", "1" * 40)}
        head_tree = copy.deepcopy(base_tree)
        for path, content in self.plan["files"].items():
            head_tree[path] = ("100644", "blob", auto_adoption.blob_id(content))
        _, state = self.store.load()
        contexts = copy.deepcopy(self.context["candidate_contexts"])
        for ident, candidate_context in contexts.items():
            candidate_context["candidate_state"] = state["candidates"][ident]["state"]
        return {
            "master_sha": base,
            "base": base,
            "head": head,
            "branch": f"knowledge-batches/{batch_id}",
            "protected": True,
            "checks": {
                "head_sha": head,
                "required": ["validate"],
                "runs": {"validate": {"head_sha": head, "conclusion": "success"}},
            },
            "run": {
                "repository": REPOSITORY,
                "workflow_path": ".github/workflows/validate.yml",
                "workflow_blob_sha": "a" * 40,
                "run_id": 42,
                "run_attempt": 1,
                "job_id": 43,
                "control_epoch": plan["control_epoch"],
                "master_sha": base,
                "event": "pull_request",
                "branch": f"knowledge-batches/{batch_id}",
                "status": "completed",
                "conclusion": "success",
            },
            "tree": copy.deepcopy(self.plan["files"]),
            "base_tree": base_tree,
            "head_tree": head_tree,
            "shared_context": shared_pipeline_context(self.context),
            "contexts": contexts,
        }

    def current_control_epoch(self):
        return 7

    def merge_batch(self, batch_id, base, head, validation):
        self.merge_calls += 1
        if not validation.get("valid") or head != self.current_batch_head:
            raise ValueError("invalid_batch_merge")
        self.canonical_merge_result = {
            "status": "MERGED",
            "ancestor": True,
            "base": base,
            "batch_id": batch_id,
            "tree_digest": self.plan["expected_tree"],
            "receipt_digest": hashlib.sha256(
                self.plan["files"][f"adoptions/{batch_id}.json"].encode("utf-8")
            ).hexdigest(),
            "record_digests": validation["record_digests"],
            "merge_sha": "c" * 40,
        }
        self.control["commit_sha"] = "c" * 40
        self.current_master = "c" * 40
        if self.lose_merge_response:
            self.lose_merge_response = False
            raise OSError("simulated lost merge response")

    def canonical_merge(self, batch_id):
        if self.canonical_merge_result is None:
            return {"status": "NOT_MERGED"}
        return copy.deepcopy(self.canonical_merge_result)

    def publication_build_date(self, batch_id, merge_sha):
        if merge_sha != "c" * 40:
            raise ValueError("merge_not_verified")
        return self.publication_date

    def publication_dispatch_attempt(self, batch_id, merge_sha):
        if merge_sha != "c" * 40:
            raise ValueError("merge_not_verified")
        self.publication_attempt_calls.append((batch_id, merge_sha))
        return self.dispatch_calls + 1

    def expected_publication_manifest(self, batch_id, merge_sha, build_date=None):
        if merge_sha != "c" * 40:
            raise ValueError("merge_not_verified")
        self.publication_build_dates.append(build_date)
        return self.verified_manifest

    def dispatch_pages(self, batch_id):
        self.dispatch_calls += 1
        self.publication_started = True
        _, state = self.store.load()
        row = state["batches"].get(batch_id)
        self.dispatch_observed_intents.append(
            copy.deepcopy(row.get("publication_dispatch"))
            if isinstance(row, dict) else None
        )
        if self.lose_dispatch_response:
            self.lose_dispatch_response = False
            raise OSError("simulated lost deployment response")
        return copy.deepcopy(self.dispatch_result)

    def verify_publication(self, batch_id, build_date=None):
        self.publication_build_dates.append(build_date)
        _, state = self.store.load()
        row = state["batches"].get(batch_id)
        intent = row.get("publication_dispatch") if isinstance(row, dict) else None
        self.verified_run_ids.append(
            intent.get("run_id") if isinstance(intent, dict) else None
        )
        if self.publication_results:
            return copy.deepcopy(self.publication_results.pop(0))
        if not self.publication_started:
            return {"status": "NOT_FOUND"}
        return {"manifest_sha256": self.observed_manifest}


class CountingStore(InMemoryStore):
    def __init__(self, state=None):
        super().__init__(state)
        self.commit_calls = 0

    def commit(self, expected_head, state):
        self.commit_calls += 1
        return super().commit(expected_head, state)


class ReceiptBatchPipelineEndpoint(BatchPipelineEndpoint, ReceiptEndpoint):
    """Batch endpoint with the real receipt API/run-authentication fixture."""

    def __init__(self, context, store):
        BatchPipelineEndpoint.__init__(self, context, store)
        ReceiptEndpoint.__init__(self)


class StaticCuratorProvider:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.routes = [{
            "provider": "groq",
            "model": "openai/gpt-oss-120b",
            "max_tokens": 1024,
        }]
        self.responses = []
        self.calls = 0

    def queue_adopt(self, candidate, context):
        decision = make_curator_result(candidate, context)["decision"]
        self.responses.append(json.dumps({
            "items": [{
                field: decision[field]
                for field in (
                    "candidate_id", "revision_digest", "verdict",
                    "semantic_risk", "risk_reason", "reason",
                    "revision_or_null", "evidence_requests",
                )
            }],
        }, separators=(",", ":")))

    def answer_items(self, _route, _prompt):
        self.calls += 1
        if not self.responses:
            raise AssertionError("unexpected inference during receipt recovery")
        return self.responses.pop(0)


class AdvancingFixtureClock:
    def __init__(self):
        self.instant = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        current = self.instant
        self.instant += timedelta(seconds=15)
        return current


def pipeline_authority(endpoint):
    authority = endpoint.receipt_authority()
    runtime = endpoint.runtime_context()
    authority.update({
        "repository": REPOSITORY,
        "master_sha": runtime["master_sha"],
        "workflow_path": runtime["workflow_path"],
        "workflow_blob_sha": runtime["workflow_blob_sha"],
        "run_id": runtime["run_id"],
        "run_attempt": runtime["run_attempt"],
        "job_id": runtime["job_id"],
        "control_epoch": runtime["control_epoch"],
    })
    return authority


def raising_exchange(error):
    def exchange():
        raise error

    return exchange


def curate_with_fixture_provider(candidate, store, provider, endpoint):
    return knowledge_curator.curate(
        candidate, make_context(candidate), store, provider, None,
        AdvancingFixtureClock(), pipeline_authority(endpoint),
    )


def provider_pipeline_fixture(
    test_case, *, store_type=CountingStore, status=429,
    reason="rate limited", response_body=None,
):
    from urllib.error import HTTPError

    candidate = make_candidate()
    candidate["state"] = "VALIDATED"
    state = empty_state()
    state["candidates"][candidate["candidate_id"]] = candidate
    store = store_type(state)
    endpoint = ReceiptPipelineEndpoint()
    route = {"provider": "groq", "model": "openai/gpt-oss-120b", "max_tokens": 1024}
    provider = knowledge_curator.CuratorProvider(
        [route], {"groq": "synthetic-key"}, endpoint,
    )
    http_error = HTTPError(
        "https://provider.invalid/chat/completions",
        status,
        reason,
        {},
        response_body,
    )
    test_case.addCleanup(http_error.close)
    return candidate, store, endpoint, route, provider, http_error


@contextmanager
def fenced_provider_http_error(provider, endpoint, http_error):
    with patch(
        "advisory._prepare_http_json",
        side_effect=lambda *_args, **_kwargs: raising_exchange(http_error),
    ) as transport, patch("knowledge_curator.time.sleep"):
        fenced = knowledge_pipeline._FencedProvider(
            provider, endpoint, 7, endpoint.runtime,
        )
        yield fenced, transport


def stale_recovered_under_dual_change(candidate, endpoint, *, runtime_blob="d" * 40):
    """Mutate to a new master + workflow blob and run maintenance recovery the
    same way knowledge_pipeline assembles the stale-retry context."""
    endpoint.runtime.update({
        "master_sha": "c" * 40,
        "workflow_blob_sha": runtime_blob,
        "run_id": 103,
        "job_id": 104,
    })
    context = copy.deepcopy(endpoint.snapshot["context"])
    context["master_sha"] = "c" * 40
    context["workflow_blob_sha"] = runtime_blob
    scoped = context["candidate_contexts"].get(candidate["candidate_id"])
    receipt_context = copy.deepcopy(context)
    if isinstance(scoped, dict):
        receipt_context.update(copy.deepcopy(scoped))
    for field in (
        "context_digest", "policy_identity", "master_sha",
        "workflow_blob_sha", "control_epoch",
    ):
        receipt_context[field] = context.get(field)
    return knowledge_state.recover_maintenance_receipt_for_candidate(
        candidate, receipt_context, endpoint, pipeline_authority(endpoint),
    )


def move_maintenance_fixture_from_epoch2_to4(candidate, observation, endpoint):
    """Seed a committed epoch-2 issuer, then expose a current epoch-4 context."""
    ident = candidate["candidate_id"]
    for key in [
        key for key, comment in endpoint.comments.items()
        if ident in comment.get("body", "")
    ]:
        del endpoint.comments[key]
    old_master = endpoint.runtime["master_sha"]
    endpoint.runtime["control_epoch"] = 2
    endpoint.control = control_snapshot(epoch=2)
    old_context = copy.deepcopy(endpoint.snapshot["context"])
    old_context["control_epoch"] = 2
    old_binding = old_context["candidate_contexts"][ident]
    old_binding["control_epoch"] = 2
    old_authority = pipeline_authority(endpoint)
    receipt = knowledge_domains.maintenance_receipt(
        candidate, observation, old_binding, old_authority,
    )
    knowledge_state.publish_receipt(receipt, endpoint, old_authority)
    endpoint.attest(receipt)
    endpoint.committed_maintenance_bindings[old_master] = {
        "control_epoch": 2,
        "writer_authority": "pipeline",
        "pipeline_mode": "assisted",
        "workflow_blob_sha": old_authority["workflow_blob_sha"],
        "policy_identity": "d" * 64,
    }
    endpoint.runtime.update({
        "master_sha": "c" * 40, "workflow_blob_sha": "d" * 40,
        "control_epoch": 4,
    })
    endpoint.control = control_snapshot(epoch=4)
    endpoint.control["commit_sha"] = "c" * 40
    endpoint.current_master = "c" * 40
    endpoint.snapshot["context"].update({
        "master_sha": "c" * 40,
        "workflow_blob_sha": "d" * 40,
        "control_epoch": 4,
    })
    endpoint.snapshot["context"]["candidate_contexts"][ident].update({
        "master_sha": "c" * 40,
        "workflow_blob_sha": "d" * 40,
        "control_epoch": 4,
    })
    return old_master


def seed_authenticated_curated(endpoint, store, provider, candidate, context, clock):
    """Create a real attested CURATOR receipt and persist its CURATED state."""
    authority = pipeline_authority(endpoint)
    with patch("knowledge_curator.time.sleep", side_effect=lambda _seconds: None), \
            patch.object(knowledge_curator, "_last_provider_request_at", None):
        provider.queue_adopt(candidate, context)
        pending = knowledge_curator.curate(
            candidate, context, store, provider, None, clock, authority,
        )
        if pending.get("authenticated") is not True:
            endpoint.attest(pending["receipt"])
            curated = knowledge_curator.curate(
                pending["candidate"], context, store, provider, None, clock, authority,
            )
        else:
            curated = pending
    if curated.get("authenticated") is not True or curated.get("state") != "CURATED":
        raise AssertionError(f"failed to seed authenticated curated candidate: {curated}")
    return curated


def saved_semantic_fixture(candidate_ids=("c" * 64,), *, dependencies=None):
    candidates = []
    contexts = {}
    for ident in candidate_ids:
        candidate = make_candidate(
            candidate_id=ident,
            dependencies=(dependencies or {}).get(ident, []),
        )
        candidate["state"] = "VALIDATED"
        candidates.append(candidate)
        contexts[ident] = make_context(candidate)
    shared = shared_pipeline_context(contexts[candidates[0]["candidate_id"]])
    shared["candidate_contexts"] = copy.deepcopy(contexts)
    shared["receipts"] = {}
    store = CountingStore()
    endpoint = ReceiptBatchPipelineEndpoint(shared, store)
    provider = StaticCuratorProvider(endpoint)
    clock = AdvancingFixtureClock()
    for index, candidate in enumerate(candidates):
        # ReceiptEndpoint models one attestation log per run/job. Keep seeded
        # receipts independently recoverable instead of overwriting the prior
        # candidate's attestation when several candidates share this fixture.
        endpoint.runtime["run_id"] = 101 + index
        endpoint.runtime["job_id"] = 102 + index
        seed_authenticated_curated(
            endpoint, store, provider, candidate,
            contexts[candidate["candidate_id"]], clock,
        )
    return candidates, contexts, shared, store, endpoint, provider


def resume_saved_candidates(store, endpoint, provider, *, discover=None):
    def curate(candidate, context, fenced_store, fenced_provider, fetch, clock, authority):
        return knowledge_curator.curate(
            candidate, context, fenced_store, fenced_provider, fetch, clock, authority,
        )

    return knowledge_pipeline.run(
        "assisted",
        store,
        {
            "discover_candidates": discover or (lambda *_, **__: []),
            "curate": curate,
            "curator_provider": provider,
        },
        endpoint,
        Clock(),
    )


def saved_pending_maintenance_fixture(*, suspended_source=False):
    semantic = make_candidate()
    shared = shared_pipeline_context(make_context(semantic))
    source_row = shared["sources"][semantic["source_id"]]
    if suspended_source:
        source_row["monitoring"] = {"status": "suspended"}
    entries = knowledge_domains.observe_source(
        source_row,
        {"status": "UNAVAILABLE", "error": "fixture_unavailable"},
        shared,
        "2026-12-05",
    )
    entry = next(
        row for row in entries
        if row["candidate"]["type"] == "SOURCE_UPDATE"
    )
    candidate = copy.deepcopy(entry["candidate"])
    candidate["state"] = "RECOVERABLE"
    observation = copy.deepcopy(entry["observation"])
    state = empty_state()
    state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
    store = CountingStore(state)
    shared["candidate_contexts"] = {}
    shared["receipts"] = {}
    shared["maintenance_observations"] = {}
    endpoint = ReceiptBatchPipelineEndpoint(shared, store)
    maintenance_context = knowledge_pipeline._maintenance_candidate_context(
        shared, candidate, observation, source_row, None, "2026-12-05",
    )
    shared["candidate_contexts"][candidate["candidate_id"]] = maintenance_context
    endpoint.context = copy.deepcopy(shared)
    endpoint.snapshot["context"] = copy.deepcopy(shared)
    authority = pipeline_authority(endpoint)
    receipt = knowledge_domains.maintenance_receipt(
        candidate, observation, maintenance_context, authority,
    )
    knowledge_state.publish_receipt(receipt, endpoint, authority)
    endpoint.attest(receipt)
    return candidate, observation, store, endpoint


class FencedGitEndpoint(PipelineEndpoint):
    def __init__(self):
        super().__init__()
        self.state_ref = "refs/heads/knowledge-state/v1"
        self.state_head = "a" * 40
        self.state_tree = GitStateBackend.files_for(empty_state())
        self.state_commits = {}
        self.ref_updates = []

    def get_ref(self, ref):
        if ref != self.state_ref:
            raise ValueError("unknown_ref")
        return self.state_head

    def get_tree(self, commit):
        return copy.deepcopy(self.state_commits.get(commit, self.state_tree))

    def create_commit(self, parent, files):
        sha = hashlib.sha1(
            (parent + str(len(self.state_commits))).encode(),
        ).hexdigest()
        self.state_commits[sha] = copy.deepcopy(files)
        self.control = control_snapshot(epoch=8)
        return sha

    def update_ref(self, ref, expected_sha, new_sha, *, force=False):
        self.ref_updates.append((ref, expected_sha, new_sha, force))
        if ref != self.state_ref or self.state_head != expected_sha or force:
            return False
        self.state_head = new_sha
        self.state_tree = copy.deepcopy(self.state_commits[new_sha])
        return True


class KnowledgePipelineTests(unittest.TestCase):
    def test_suspended_source_does_not_consume_revalidation_slot_or_due_carry(self):
        sources = [
            {"id": f"active-{index}", "verification_state": "UNVERIFIED"}
            for index in range(knowledge_domains._REVALIDATION_SLOTS)
        ] + [{"id": "cursor-rules", "verification_state": "UNVERIFIED"}]
        registry_sources = {
            "cursor-rules": {
                "monitoring": {"status": "suspended"},
            },
        }
        eligible_sources = knowledge_pipeline._active_revalidation_sources(
            sources, registry_sources,
        )
        due = knowledge_domains.select_revalidation(
            eligible_sources, [], [], "2026-12-29",
        )

        self.assertEqual(len(due), knowledge_domains._REVALIDATION_SLOTS)
        self.assertEqual(
            {row["source_id"] for row in due},
            {row["id"] for row in sources if row["id"] != "cursor-rules"},
        )
        self.assertEqual(
            knowledge_pipeline._due_carry(eligible_sources, [], [], "2026-12-29", due),
            [],
        )

    def test_observed_candidate_context_rejects_suspended_evidence_source(self):
        text, candidate, endpoint, _ = self._saved_extracted_candidate_fixture()
        source_row = endpoint.snapshot["context"]["sources"][candidate["source_id"]]
        source_row["monitoring"] = {
            "status": "suspended",
            "reason": "cross-host redirect outside the approved source boundary",
            "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
        }
        fetched = {
            "complete": True,
            "normalized_content": text,
            "final_url": source_row["url"],
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
        }

        self.assertIsNone(knowledge_pipeline._observed_candidate_context(
            candidate, endpoint.snapshot["context"], source_row, fetched,
            "2026-12-29",
        ))

    @staticmethod
    def _publication_batch_identity(row):
        return hashlib.sha256(canonical({
            field: row.get(field)
            for field in (
                "batch_id", "base", "head", "pr_number", "items",
                "record_digests", "file_digests", "expected_tree",
                "policy_identity", "control_epoch", "merge_sha",
            )
        })).hexdigest()

    @staticmethod
    def _publication_model_variables():
        return {
            "expected_sha256": "2" * 64,
            "published_sha256": "3" * 64,
            "difference_paths": ["api/v1/model-variables.json"],
            "values_sha256": "4" * 64,
        }

    @staticmethod
    def _scheduled_publication_evidence(payload):
        return {
            "kind": "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION",
            "manifest_sha256": payload["manifest_sha256"],
            "expected_manifest_sha256": payload["expected_manifest_sha256"],
            "build_date": payload["build_date"],
            "run_id": payload["pages_run_id"],
            "run_attempt": payload["pages_run_attempt"],
            "health_run_id": payload["health_run_id"],
            "health_run_attempt": payload["health_run_attempt"],
            "artifact_id": payload["artifact_id"],
            "artifact_sha256": payload["artifact_archive_sha256"],
            "pages_workflow_id": payload["pages_workflow_id"],
            "health_workflow_id": payload["health_workflow_id"],
            "model_variables": payload["model_variables"],
        }

    def test_owner_publication_settlement_moves_intent_and_preserves_other_state(self):
        batch_id = "a" * 64
        row = {
            "batch_id": batch_id,
            "status": "MERGED",
            "merge_sha": "b" * 40,
            "control_epoch": 4,
            "publication_dispatch": {
                "merge_sha": "b" * 40,
                "manifest_sha256": "c" * 64,
                "build_date": "2026-12-30",
                "attempt": 2,
                "run_id": None,
            },
            "items": [],
        }
        other_batch = {"batch_id": "9" * 64, "status": "EXHAUSTED"}
        state = empty_state()
        state["batches"][batch_id] = row
        state["batches"][other_batch["batch_id"]] = other_batch
        store = InMemoryStore(state)
        store._head = "e" * 40
        state_head, initial_state = store.load()
        control = control_snapshot("pipeline", "autonomous", 4)
        control["commit_sha"] = "d" * 40
        variables = self._publication_model_variables()
        identity_sha = self._publication_batch_identity(row)
        payload = {
            "schema_version": 1,
            "repository": REPOSITORY,
            "operation": "reconcile-publication",
            "batch_id": batch_id,
            "batch_identity_sha256": identity_sha,
            "merge_sha": row["merge_sha"],
            "state_head": state_head,
            "master_sha": "d" * 40,
            "control_epoch": 4,
            "dispatch_attempt": 2,
            "expected_manifest_sha256": "c" * 64,
            "pages_workflow_id": 431989275,
            "pages_run_id": 701,
            "pages_run_attempt": 1,
            "health_workflow_id": 432380094,
            "health_run_id": 702,
            "health_run_attempt": 3,
            "artifact_id": 703,
            "artifact_archive_sha256": "4" * 64,
            "manifest_sha256": "d" * 64,
            "build_date": "2026-12-30",
            "model_variables": variables,
        }
        approval_digest = knowledge_state.publication_approval_digest(payload)
        evidence = self._scheduled_publication_evidence(payload)
        runtime = {
            "repository": REPOSITORY,
            "ref": MASTER,
            "event": "workflow_dispatch",
            "actor": "yohi",
            "triggering_actor": "yohi",
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "master_sha": "d" * 40,
            "control_epoch": 4,
            "run_id": 99,
            "run_attempt": 1,
            "workflow_id": 100,
            "owner_id": 5344985,
            "owner_verified": True,
            "mode": "publication_reconciliation",
            "approval_digest": approval_digest,
            "batch_id": batch_id,
            "merge_sha": row["merge_sha"],
            "expected_dispatch_attempt": 2,
            "state_head": state_head,
            "pages_run_id": 701,
            "pages_run_attempt": 1,
            "health_run_id": 702,
            "health_run_attempt": 3,
        }
        endpoint = Mock()
        endpoint.read_master_control.return_value = control
        endpoint.publication_reconciliation_runtime.return_value = runtime
        endpoint.publication_writers_absent.return_value = True
        endpoint.verify_owner_scheduled_publication.return_value = {
            "approval_payload": payload,
            "approval_digest": approval_digest,
            "publication_evidence": evidence,
        }
        quota_before = copy.deepcopy(initial_state["budgets"])
        reservations_before = copy.deepcopy(initial_state["attempts"])

        store._state["batches"][batch_id][
            "publication_manifest_sha256"
        ] = "f" * 64
        conflict = knowledge_pipeline.reconcile_publication(
            endpoint, store, approval_digest,
        )
        self.assertEqual(conflict["status"], "HOLD", conflict)
        self.assertEqual(
            store.load()[1]["batches"][batch_id][
                "publication_manifest_sha256"
            ],
            "f" * 64,
        )
        store._state["batches"][batch_id].pop(
            "publication_manifest_sha256",
        )

        result = knowledge_pipeline.reconcile_publication(
            endpoint, store, approval_digest,
        )

        self.assertEqual(result, {
            "status": "PUBLISHED",
            "batch_id": batch_id,
            "manifest_sha256": "d" * 64,
        })
        new_head, updated = store.load()
        self.assertNotEqual(new_head, state_head)
        settled = updated["batches"][batch_id]
        self.assertEqual(settled["status"], "PUBLISHED")
        self.assertNotIn("publication_dispatch", settled)
        self.assertEqual(settled["publication_manifest_sha256"], "c" * 64)
        self.assertEqual(settled["publication_dispatch_history"], row["publication_dispatch"])
        self.assertEqual(settled["published_manifest_sha256"], "d" * 64)
        self.assertEqual(settled["publication_evidence"]["manifest_sha256"], "d" * 64)
        self.assertEqual(updated["batches"][other_batch["batch_id"]], other_batch)
        self.assertEqual(updated["budgets"], quota_before)
        self.assertEqual(updated["attempts"], reservations_before)
        knowledge_state.validate_state(updated)

    def test_published_owner_reconciliation_requires_exact_saved_run_ids(self):
        batch_id = "a" * 64
        row = {
            "batch_id": batch_id,
            "status": "PUBLISHED",
            "merge_sha": "b" * 40,
            "control_epoch": 4,
            "publication_manifest_sha256": "c" * 64,
            "published_manifest_sha256": "d" * 64,
            "published_build_date": "2026-12-30",
            "published_run_id": 701,
            "published_run_attempt": 1,
            "publication_dispatch_history": {
                "merge_sha": "b" * 40,
                "manifest_sha256": "c" * 64,
                "build_date": "2026-12-30",
                "attempt": 2,
                "run_id": None,
            },
        }
        variables = {
            "expected_sha256": "1" * 64,
            "published_sha256": "2" * 64,
            "difference_paths": ["api/v1/model-variables.json"],
            "values_sha256": "3" * 64,
        }
        identity_sha = self._publication_batch_identity(row)
        payload = {
            "schema_version": 1,
            "repository": REPOSITORY,
            "operation": "reconcile-publication",
            "batch_id": batch_id,
            "batch_identity_sha256": identity_sha,
            "merge_sha": row["merge_sha"],
            "state_head": "e" * 40,
            "master_sha": "f" * 40,
            "control_epoch": 4,
            "dispatch_attempt": 2,
            "expected_manifest_sha256": "c" * 64,
            "pages_workflow_id": 431989275,
            "pages_run_id": 701,
            "pages_run_attempt": 1,
            "health_workflow_id": 432380094,
            "health_run_id": 702,
            "health_run_attempt": 3,
            "artifact_id": 703,
            "artifact_archive_sha256": "4" * 64,
            "manifest_sha256": "d" * 64,
            "build_date": "2026-12-30",
            "model_variables": variables,
        }
        approval_digest = knowledge_state.publication_approval_digest(payload)
        row["publication_evidence"] = {
            "kind": "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION",
            "manifest_sha256": "d" * 64,
            "expected_manifest_sha256": "c" * 64,
            "build_date": "2026-12-30",
            "run_id": 701,
            "run_attempt": 1,
            "health_run_id": 702,
            "health_run_attempt": 3,
            "artifact_id": 703,
            "artifact_sha256": "4" * 64,
            "pages_workflow_id": 431989275,
            "health_workflow_id": 432380094,
            "model_variables": variables,
            "approval": {
                "digest": approval_digest,
                "payload": payload,
                "owner_id": 5344985,
                "run_id": 99,
                "run_attempt": 1,
                "workflow_id": 100,
            },
        }
        state = empty_state()
        state["batches"][batch_id] = row
        store = InMemoryStore(state)
        initial_head, initial_state = store.load()
        control = control_snapshot("pipeline", "autonomous", 4)
        control["commit_sha"] = "f" * 40
        runtime = {
            "repository": REPOSITORY,
            "ref": MASTER,
            "event": "workflow_dispatch",
            "actor": "yohi",
            "triggering_actor": "yohi",
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "master_sha": "f" * 40,
            "control_epoch": 4,
            "run_id": 99,
            "run_attempt": 1,
            "workflow_id": 100,
            "owner_id": 5344985,
            "owner_verified": True,
            "mode": "publication_reconciliation",
            "approval_digest": approval_digest,
            "batch_id": batch_id,
            "merge_sha": row["merge_sha"],
            "expected_dispatch_attempt": 2,
            "state_head": initial_head,
            "pages_run_id": 799,
            "pages_run_attempt": 1,
            "health_run_id": 702,
            "health_run_attempt": 3,
        }
        endpoint = Mock()
        endpoint.read_master_control.return_value = control
        endpoint.publication_reconciliation_runtime.return_value = runtime

        rejected = knowledge_pipeline.reconcile_publication(
            endpoint, store, approval_digest,
        )

        self.assertEqual(rejected, {"status": "HOLD"})
        self.assertEqual(store.load(), (initial_head, initial_state))
        endpoint.verify_owner_scheduled_publication.assert_not_called()

        for field, wrong_value in (
            ("pages_run_id", 799),
            ("pages_run_attempt", 2),
            ("health_run_id", 799),
            ("health_run_attempt", 2),
        ):
            runtime.update({
                "pages_run_id": 701,
                "pages_run_attempt": 1,
                "health_run_id": 702,
                "health_run_attempt": 3,
            })
            runtime[field] = wrong_value
            rejected = knowledge_pipeline.reconcile_publication(
                endpoint, store, approval_digest,
            )
            self.assertEqual(rejected, {"status": "HOLD"}, field)
            self.assertEqual(store.load(), (initial_head, initial_state), field)
        runtime.update({
            "pages_run_id": 701,
            "pages_run_attempt": 1,
            "health_run_id": 702,
            "health_run_attempt": 3,
        })
        accepted = knowledge_pipeline.reconcile_publication(
            endpoint, store, approval_digest,
        )

        self.assertEqual(accepted, {
            "status": "PUBLISHED",
            "batch_id": batch_id,
            "manifest_sha256": "d" * 64,
            "idempotent": True,
        })
        self.assertEqual(store.load(), (initial_head, initial_state))
        endpoint.verify_owner_scheduled_publication.assert_not_called()

    def test_publication_reconciliation_rejects_approval_digest_mismatch(self):
        batch_id = "a" * 64
        row = {
            "batch_id": batch_id, "status": "MERGED",
            "merge_sha": "b" * 40, "control_epoch": 4,
            "publication_manifest_sha256": "c" * 64,
            "publication_dispatch": {
                "merge_sha": "b" * 40, "manifest_sha256": "c" * 64,
                "build_date": "2026-12-30", "attempt": 2, "run_id": None,
            },
            "items": [],
        }
        state = empty_state()
        state["batches"][batch_id] = row
        store = InMemoryStore(state)
        store._head = "e" * 40
        state_head, _ = store.load()
        control = control_snapshot("pipeline", "autonomous", 4)
        control["commit_sha"] = "d" * 40
        runtime = {
            "repository": REPOSITORY, "ref": MASTER,
            "event": "workflow_dispatch", "actor": "yohi",
            "triggering_actor": "yohi",
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "master_sha": "d" * 40, "control_epoch": 4,
            "run_id": 99, "run_attempt": 1, "workflow_id": 100,
            "owner_id": 5344985, "owner_verified": True,
            "mode": "publication_reconciliation",
            "approval_digest": None, "batch_id": batch_id,
            "merge_sha": row["merge_sha"],
            "expected_dispatch_attempt": 2, "state_head": state_head,
            "pages_run_id": 52734520691, "pages_run_attempt": 1,
            "health_run_id": 52734798721, "health_run_attempt": 1,
        }
        endpoint = Mock()
        endpoint.read_master_control.return_value = control
        endpoint.publication_reconciliation_runtime.return_value = runtime
        identity_sha = self._publication_batch_identity(row)
        payload = {
            "schema_version": 1, "repository": REPOSITORY,
            "operation": "reconcile-publication", "batch_id": batch_id,
            "batch_identity_sha256": identity_sha, "merge_sha": row["merge_sha"],
            "state_head": state_head, "master_sha": "d" * 40,
            "control_epoch": 4, "dispatch_attempt": 2,
            "expected_manifest_sha256": "c" * 64,
            "pages_workflow_id": 431989275, "pages_run_id": 52734520691,
            "pages_run_attempt": 1, "health_workflow_id": 432380094,
            "health_run_id": 52734798721, "health_run_attempt": 1,
            "artifact_id": 18233832384, "artifact_archive_sha256": "f" * 64,
            "manifest_sha256": "1" * 64, "build_date": "2026-12-30",
            "model_variables": self._publication_model_variables(),
        }
        valid_digest = knowledge_state.publication_approval_digest(payload)
        runtime["approval_digest"] = valid_digest
        endpoint.verify_owner_scheduled_publication.return_value = {
            "approval_payload": payload,
            "approval_digest": valid_digest,
            "publication_evidence": {},
        }

        result = knowledge_pipeline.reconcile_publication(
            endpoint, store, "5" * 64,
        )

        self.assertEqual(result["status"], "HOLD")
        endpoint.verify_owner_scheduled_publication.assert_called_once()
        self.assertEqual(store.load()[1]["batches"][batch_id], row)

        evidence = self._scheduled_publication_evidence(payload)
        endpoint.verify_owner_scheduled_publication.return_value = {
            "approval_payload": payload,
            "approval_digest": valid_digest,
            "publication_evidence": evidence,
        }
        accepted = knowledge_pipeline.reconcile_publication(
            endpoint, store, valid_digest,
        )
        self.assertEqual(accepted["status"], "PUBLISHED", accepted)
        self.assertEqual(
            accepted["manifest_sha256"], evidence["manifest_sha256"],
        )

    def _baseline_revalidation_selection(self, sources, today, limit=10):
        urgent = sorted(
            (
                source.get("last_attempt_at") or "",
                source["id"],
            )
            for source in sources
            if source.get("verification_state") == "STALE"
        )
        routine = sorted(
            source["id"] for source in sources
            if source.get("verification_state") == "UNVERIFIED"
        )
        if urgent and routine:
            reserved = min(knowledge_domains._REVALIDATION_RESERVED_NONURGENT, len(routine), limit)
            chosen_routine = routine[:reserved]
            chosen_urgent = [source_id for _, source_id in urgent[:limit - reserved]]
            remaining = limit - len(chosen_routine) - len(chosen_urgent)
            chosen_routine.extend(routine[reserved:reserved + remaining])
        elif urgent:
            chosen_urgent, chosen_routine = [source_id for _, source_id in urgent[:limit]], []
        else:
            chosen_urgent, chosen_routine = [], routine[:limit]
        return [
            {"source_id": source_id, "priority": "PROTECTIVE", "reason": "stale"}
            for source_id in chosen_urgent
        ] + [
            {"source_id": source_id, "priority": "DUE", "reason": "unverified_source"}
            for source_id in chosen_routine
        ]

    def test_thirty_run_fixture_compares_baseline_with_liveness_policy(self):
        def simulate(improved):
            sources = [
                {
                    "id": f"stale-{index:02}",
                    "verification_state": "STALE",
                    "last_attempt_at": "2026-11-01T00:00:00Z",
                }
                for index in range(30)
            ] + [
                {
                    "id": f"routine-{index:02}",
                    "verification_state": "UNVERIFIED",
                    "last_attempt_at": None,
                }
                for index in range(30)
            ]
            context_sources = {
                f"context-{run:02}-{side}"
                for run in range(30) for side in ("a", "b")
            }
            source_by_id = {row["id"]: row for row in sources}
            source_by_id.update({
                ident: {
                    "id": ident, "verification_state": "ACTIVE",
                    "last_attempt_at": None, "content_sha256": "a" * 64,
                    "expires": "2027-12-31",
                }
                for ident in context_sources
            })
            sources = list(source_by_id.values())
            selected_once = set()
            context_selection_opportunities = 0
            selected_source_observations = 0
            stale_selected_source_observations = 0
            duplicate_fetches = 0
            unused_slots = 0
            wait_runs = []
            for run in range(30):
                today = (datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(days=run)).date().isoformat()
                if improved:
                    due = knowledge_domains.select_revalidation(sources, [], [], today)
                else:
                    due = self._baseline_revalidation_selection(sources, today)
                group = {f"context-{run:02}-a", f"context-{run:02}-b"}
                eligible = {
                    row["id"] for row in sources
                    if row.get("verification_state") in {"ACTIVE", "UNVERIFIED"}
                }
                selected, held = knowledge_pipeline._select_resume_sources(
                    due, set(), {f"candidate-{run:02}": group},
                    eligible, set(), today,
                )
                if improved:
                    self.assertEqual(held, [])
                    context_selection_opportunities += 1
                    self.assertTrue(group <= {row["source_id"] for row in selected})
                else:
                    self.assertEqual(held, [f"candidate-{run:02}"])
                selected_ids = [row["source_id"] for row in selected]
                self.assertEqual(len(selected_ids), len(set(selected_ids)))
                self.assertLessEqual(len(selected_ids), 10)
                selected_source_observations += len(selected_ids)
                stale_selected_source_observations += sum(
                    source_id.startswith("stale-") for source_id in selected_ids
                )
                duplicate_fetches += len(selected_ids) - len(set(selected_ids))
                unused_slots += 10 - len(selected_ids)
                selected_once.update(selected_ids)
                wait_runs.append(0 if improved else None)
                for source_id in selected_ids:
                    row = source_by_id[source_id]
                    row["last_attempt_at"] = today + "T00:00:00Z"
                    if row["verification_state"] == "UNVERIFIED":
                        row.update(
                            verification_state="ACTIVE",
                            content_sha256="b" * 64,
                            expires="2027-12-31",
                        )
            return {
                "unique_sources_selected": len(selected_once),
                "max_context_selection_wait_runs": (
                    max(wait_runs) if all(value is not None for value in wait_runs)
                    else None
                ),
                "never_selected_context_sources": len(context_sources - selected_once),
                "context_selection_opportunities": context_selection_opportunities,
                "context_recovery_result": "NOT_SIMULATED",
                "unique_routine_sources_selected": sum(
                    source_id.startswith("routine-")
                    for source_id in selected_once
                ),
                "unique_stale_sources_selected": sum(
                    source_id.startswith("stale-") for source_id in selected_once
                ),
                "stale_selected_source_observations": stale_selected_source_observations,
                "unused_slots": unused_slots,
                "duplicate_fetches": duplicate_fetches,
                "selected_source_observations": selected_source_observations,
                "provider_fetches": 0,
            }

        baseline = simulate(False)
        improved = simulate(True)
        self.simulation_metrics = {"baseline": baseline, "improved": improved}

        self.assertEqual(baseline["context_selection_opportunities"], 0)
        self.assertEqual(improved["context_selection_opportunities"], 30)
        self.assertEqual(baseline["never_selected_context_sources"], 60)
        self.assertEqual(improved["never_selected_context_sources"], 0)
        self.assertEqual(improved["context_recovery_result"], "NOT_SIMULATED")
        self.assertEqual(improved["max_context_selection_wait_runs"], 0)
        self.assertIsNone(baseline["max_context_selection_wait_runs"])
        self.assertEqual(improved["provider_fetches"], 0)
        self.assertEqual(baseline["provider_fetches"], 0)
        self.assertLessEqual(improved["selected_source_observations"], 300)
        self.assertEqual(improved["unused_slots"], 0)
        self.assertEqual(improved["duplicate_fetches"], 0)
        self.assertEqual(
            improved["unique_stale_sources_selected"],
            baseline["unique_stale_sources_selected"],
        )
        self.assertGreater(
            improved["unique_sources_selected"],
            baseline["unique_sources_selected"],
        )

    def test_source_selection_observability_reports_overlap_and_reallocation(self):
        summary = knowledge_pipeline._source_selection_observability(
            [
                {"source_id": "stale", "priority": "DUE", "reason": "stale"},
                {"source_id": "unselected", "priority": "DUE", "reason": "stale"},
            ],
            [
                {"source_id": "stale", "priority": "DUE", "reason": "stale"},
                {"source_id": "context-a", "priority": "DUE", "reason": "candidate_context_resume"},
                {"source_id": "context-b", "priority": "DUE", "reason": "candidate_context_resume"},
            ],
            {
                "candidate-a": {"context-a", "context-b"},
                "candidate-b": {"context-b"},
            },
            [],
            {"context-b"},
            "2026-12-28",
            10,
            sources=[
                {"id": "stale", "last_attempt_at": "2026-12-24T00:00:00Z"},
                {"id": "unselected", "last_attempt_at": "2026-12-26T00:00:00Z"},
            ],
            due_carry=["unselected"],
            eligible={"context-b"},
        )

        self.assertEqual(summary["capacity"], 10)
        self.assertEqual(summary["selected_unique_sources"], 3)
        self.assertEqual(summary["purpose_counts"], {
            "protective_revalidation": 0,
            "candidate_context_recovery": 2,
            "extraction_resume": 1,
            "routine_or_aged_revalidation": 1,
        })
        self.assertEqual(summary["reallocated_source_ids"], ["context-a", "context-b"])
        self.assertEqual(summary["eligible_due_not_selected_ids"], ["unselected"])
        self.assertEqual(summary["eligible_due_not_selected_age_days"], {
            "unselected": 2,
        })
        self.assertEqual(summary.get("initial_due_reallocated_out_ids"), ["unselected"])
        self.assertEqual(summary["unused_capacity"], 7)

    def test_source_selection_observability_identifies_full_protective_capacity(self):
        summary = knowledge_pipeline._source_selection_observability(
            [{"source_id": f"conflict-{index:02}", "priority": "PROTECTIVE"} for index in range(10)],
            [{"source_id": f"conflict-{index:02}", "priority": "PROTECTIVE"} for index in range(10)],
            {"candidate": {"context-source"}},
            ["candidate"],
            set(),
            "2026-12-28",
            10,
            sources=[],
            due_carry=[],
            eligible=set(),
        )

        self.assertTrue(summary.get("protective_capacity_fully_occupied"))
        self.assertEqual(summary["deferred_candidate_context_ids"], ["candidate"])
        self.assertEqual(
            summary["safety_protected_source_ids"],
            [f"conflict-{index:02}" for index in range(10)],
        )

    def test_due_observability_matches_full_due_carry_without_reallocation(self):
        sources = [
            {
                "id": f"due-{index:02}",
                "verification_state": "STALE",
                "last_attempt_at": (
                    None if index == 9 else f"2026-12-{index + 1:02}T00:00:00Z"
                ),
            }
            for index in range(12)
        ]
        today = "2026-12-28"
        initial_due = knowledge_domains.select_revalidation(sources, [], [], today)
        selected = list(initial_due)
        carry = knowledge_pipeline._due_carry(sources, [], [], today, selected)

        summary = knowledge_pipeline._source_selection_observability(
            initial_due, selected, {}, [], set(), today, 10,
            sources=sources, due_carry=carry,
            eligible=set(),
        )

        self.assertEqual(summary["eligible_due_not_selected_ids"], carry)
        self.assertEqual(summary["eligible_due_not_selected_ids"], ["due-03", "due-09"])
        self.assertEqual(summary["eligible_due_not_selected_age_days"], {
            "due-03": 24,
            "due-09": None,
        })
        self.assertEqual(summary.get("initial_due_reallocated_out_ids"), [])

    def test_due_observability_separates_full_carry_from_initial_due_eviction(self):
        due_sources = [
            {
                "id": f"due-{index:02}",
                "verification_state": "STALE",
                "last_attempt_at": "2026-12-20T00:00:00Z",
            }
            for index in range(12)
        ]
        context_ids = {"context-a", "context-b"}
        sources = due_sources + [
            {
                "id": ident, "verification_state": "ACTIVE",
                "content_sha256": "a" * 64, "expires": "2027-12-31",
                "last_attempt_at": None,
            }
            for ident in sorted(context_ids)
        ]
        today = "2026-12-28"
        initial_due = knowledge_domains.select_revalidation(sources, [], [], today)
        selected, deferred = knowledge_pipeline._select_resume_sources(
            initial_due, set(), {"candidate": context_ids},
            {row["id"] for row in sources}, set(), today,
        )
        carry = knowledge_pipeline._due_carry(sources, [], [], today, selected)

        summary = knowledge_pipeline._source_selection_observability(
            initial_due, selected, {"candidate": context_ids}, deferred,
            set(), today, 10, sources=sources, due_carry=carry,
            eligible=set(),
        )

        self.assertEqual(summary["eligible_due_not_selected_ids"], carry)
        self.assertEqual(summary["eligible_due_not_selected_ids"], [
            "due-03", "due-07", "due-08", "due-09",
        ])
        selected_ids = {row["source_id"] for row in selected}
        initial_due_ids = {row["source_id"] for row in initial_due}
        self.assertEqual(
            summary.get("initial_due_reallocated_out_ids"),
            sorted(initial_due_ids - selected_ids),
        )
        self.assertEqual(
            set(summary["eligible_due_not_selected_age_days"]), set(carry),
        )

    def test_protective_capacity_fact_does_not_claim_deferred_cause(self):
        summary = knowledge_pipeline._source_selection_observability(
            [{"source_id": f"protect-{index:02}", "priority": "PROTECTIVE"}
             for index in range(10)],
            [{"source_id": f"protect-{index:02}", "priority": "PROTECTIVE"}
             for index in range(10)],
            {"candidate": {"context-source"}},
            ["candidate"],
            set(),
            "2026-12-28",
            10,
            sources=[],
            due_carry=[],
            eligible=set(),
        )

        self.assertTrue(summary.get("protective_capacity_fully_occupied"))
        self.assertEqual(summary["deferred_candidate_context_ids"], ["candidate"])
        self.assertNotIn("safety_protection_deferred_allocation", summary)

    def test_improved_stale_revalidation_allocates_a_complete_context_group(self):
        sources = [
            {
                "id": f"stale-{index:02}",
                "verification_state": "STALE",
                "last_attempt_at": "2026-12-27T00:00:00Z",
            }
            for index in range(10)
        ]
        required = {"context-a", "context-b"}
        due = knowledge_domains.select_revalidation(
            sources, [], [], "2026-12-28",
        )

        selected, held = knowledge_pipeline._select_resume_sources(
            due, set(), {"candidate": required}, required, set(),
            "2026-12-28",
        )

        selected_ids = {row["source_id"] for row in selected}
        self.assertTrue(required <= selected_ids)
        self.assertEqual(len(selected_ids), len(selected))
        self.assertLessEqual(len(selected), 10)
        self.assertEqual(held, [])

    def _assert_context_fit_rotates_stale_revalidation(
        self, sources, stale_ids, context_ids, *,
        expected_due_ids=None, expected_due_positions=None,
        additional_rotating_ids=None,
    ):
        selected_stale_once = set()
        selected_additional_once = set()

        for offset in range(30):
            today = (
                datetime(2026, 12, 1, tzinfo=timezone.utc)
                + timedelta(days=offset)
            ).date().isoformat()
            due = knowledge_domains.select_revalidation(sources, [], [], today)
            due_ids = [row["source_id"] for row in due]
            if expected_due_ids is not None:
                self.assertEqual(len(due_ids), 10)
                self.assertEqual(set(due_ids), expected_due_ids)
            for ident, position in (expected_due_positions or {}).items():
                self.assertEqual(due_ids.index(ident), position)

            selected, held = knowledge_pipeline._select_resume_sources(
                due, set(), {"candidate": context_ids},
                {row["id"] for row in sources}, set(), today,
            )
            repeated_due = knowledge_domains.select_revalidation(
                sources, [], [], today,
            )
            repeated, repeated_held = knowledge_pipeline._select_resume_sources(
                repeated_due, set(), {"candidate": context_ids},
                {row["id"] for row in sources}, set(), today,
            )

            selected_ids = [row["source_id"] for row in selected]
            self.assertEqual(selected, repeated)
            self.assertEqual(held, repeated_held)
            self.assertEqual(len(selected_ids), len(set(selected_ids)))
            self.assertLessEqual(len(selected_ids), 10)
            self.assertTrue(context_ids <= set(selected_ids))
            self.assertEqual(held, [])
            selected_stale_once.update(
                ident for ident in selected_ids if ident in stale_ids
            )
            selected_additional_once.update(
                ident for ident in selected_ids
                if ident in (additional_rotating_ids or set())
            )

        self.assertEqual(selected_stale_once, stale_ids)
        if additional_rotating_ids is not None:
            self.assertEqual(selected_additional_once, additional_rotating_ids)

    def test_context_group_eight_slots_preserves_daily_stale_rotation(self):
        stale_ids = {f"stale-{index:02}" for index in range(20)}
        context_ids = {f"context-{index:02}" for index in range(8)}
        sources = [
            {
                "id": ident, "verification_state": "STALE",
                "last_attempt_at": "2026-11-01T00:00:00Z",
            }
            for ident in sorted(stale_ids)
        ] + [
            {
                "id": ident, "verification_state": "ACTIVE",
                "content_sha256": "a" * 64, "expires": "2027-12-31",
                "last_attempt_at": None,
            }
            for ident in sorted(context_ids)
        ]

        self._assert_context_fit_rotates_stale_revalidation(
            sources, stale_ids, context_ids,
        )

    def test_full_due_pool_rotates_context_fit_remainders(self):
        context_ids = {f"context-{index:02}" for index in range(8)}
        for pool_size in (8, 10):
            with self.subTest(pool_size=pool_size):
                sources = [
                    {
                        "id": f"stale-{index:02}",
                        "verification_state": "STALE",
                        "last_attempt_at": "2026-11-01T00:00:00Z",
                    }
                    for index in range(pool_size)
                ] + [
                    {
                        "id": ident, "verification_state": "ACTIVE",
                        "content_sha256": "a" * 64,
                        "expires": "2027-12-31",
                        "last_attempt_at": None,
                    }
                    for ident in sorted(context_ids)
                ]
                stale_ids = {f"stale-{index:02}" for index in range(pool_size)}

                self._assert_context_fit_rotates_stale_revalidation(
                    sources, stale_ids, context_ids,
                )

    def test_mixed_full_due_pool_rotates_stale_context_fit_remainders(self):
        stale_ids = {f"stale-{index:02}" for index in range(8)}
        unverified_ids = {"zz-unverified-00", "zz-unverified-01"}
        context_ids = {f"context-{index:02}" for index in range(8)}
        sources = [
            {
                "id": ident,
                "verification_state": "STALE",
                "last_attempt_at": "2026-11-01T00:00:00Z",
            }
            for ident in sorted(stale_ids)
        ] + [
            {
                "id": ident,
                "verification_state": "UNVERIFIED",
                "content_sha256": None,
                "last_attempt_at": None,
            }
            for ident in sorted(unverified_ids)
        ] + [
            {
                "id": ident, "verification_state": "ACTIVE",
                "content_sha256": "a" * 64, "expires": "2027-12-31",
                "last_attempt_at": None,
            }
            for ident in sorted(context_ids)
        ]
        self._assert_context_fit_rotates_stale_revalidation(
            sources, stale_ids, context_ids,
            expected_due_ids=stale_ids | unverified_ids,
            additional_rotating_ids=unverified_ids,
        )

    def test_extraction_resume_observability_counts_only_eligible_sources(self):
        selected = [
            {"source_id": "stale", "priority": "DUE"},
            {"source_id": "active", "priority": "DUE"},
        ]
        summary = knowledge_pipeline._source_selection_observability(
            [], selected, {}, [], {"stale", "active"}, "2026-12-28", 10,
            sources=[], due_carry=[], eligible={"active"},
        )

        self.assertEqual(summary["purpose_counts"]["extraction_resume"], 1)

    def test_explicit_protective_sources_are_not_evicted_for_context(self):
        due = [
            {
                "source_id": f"conflict-{index:02}",
                "priority": "PROTECTIVE",
                "reason": "conflict",
            }
            for index in range(10)
        ]
        required = {"context-a", "context-b"}

        selected, held = knowledge_pipeline._select_resume_sources(
            due, set(), {"candidate": required}, required, set(),
            "2026-12-28",
        )

        self.assertEqual([row["source_id"] for row in selected], [
            row["source_id"] for row in due
        ])
        self.assertEqual(held, ["candidate"])

    def test_discovery_persists_only_dependency_closed_candidates_and_resumes_with_parent(self):
        _saved, _observation, store, endpoint = saved_pending_maintenance_fixture()
        child = make_candidate(candidate_id="1" * 64, dependencies=["2" * 64])
        parent = make_candidate(candidate_id="2" * 64)
        unrelated = make_candidate(candidate_id="3" * 64)
        for candidate in (child, parent, unrelated):
            candidate["state"] = "DISCOVERED"

        first = knowledge_pipeline.run(
            "assisted", store,
            {"discover_candidates": lambda *_, **__: [child, unrelated]},
            endpoint, Clock(), stage="maintenance",
        )
        _, after_first = store.load()
        self.assertNotIn(child["candidate_id"], after_first["candidates"])
        self.assertIn(unrelated["candidate_id"], after_first["candidates"])

        endpoint.runtime.update({"run_id": 301, "job_id": 302})
        second = knowledge_pipeline.run(
            "assisted", store,
            {"discover_candidates": lambda *_, **__: [child, parent]},
            endpoint, Clock(), stage="maintenance",
        )
        _, after_second = store.load()
        self.assertIn(parent["candidate_id"], after_second["candidates"])
        self.assertIn(child["candidate_id"], after_second["candidates"])
        self.assertEqual(
            after_second["candidates"][child["candidate_id"]]["dependencies"],
            [parent["candidate_id"]],
        )
        self.assertIn("candidate_dependency_unavailable", {
            item["reason"] for item in first.get("exceptions", [])
        })

    def test_discovery_provider_receives_only_persisted_registration_resume_rows(self):
        _saved, _observation, base_store, endpoint = saved_pending_maintenance_fixture()
        candidates = []
        for ident, kind, state_name, status in (
            ("a", "SOURCE_REGISTER", "READY", "CONSUMED"),
            ("b", "MODEL_REGISTER", "VALIDATED", "RESERVED"),
            ("c", "MODEL_LIFECYCLE_UPDATE", "DISCOVERED", None),
            ("d", "SOURCE_REGISTER", "MERGED", "CONSUMED"),
            ("e", "MODEL_REGISTER", "BATCHED", "CONSUMED"),
        ):
            candidate = make_candidate(candidate_id=ident * 64)
            candidate["type"] = kind
            candidate["state"] = state_name
            candidate["attempts"] = {
                "extraction": 0, "curation": 1 if status else 0,
                "recovery": 0, "revision": 0, "evidence": 0,
            }
            candidates.append((candidate, status))
        state = base_store.load()[1]
        for candidate, status in candidates:
            state["candidates"][candidate["candidate_id"]] = candidate
            if status is None:
                continue
            reservation_id = "f" * 64 if status == "CONSUMED" \
                and candidate["candidate_id"].startswith("a") else (
                    "1" * 64 if status == "RESERVED" else (
                        "2" * 64 if candidate["candidate_id"].startswith("d")
                        else "3" * 64
                    )
                )
            state["attempts"][reservation_id] = {
                "reservation_id": reservation_id,
                "candidate_id": candidate["candidate_id"],
                "kind": "curator",
                "provider": "fixture",
                "model": "fixture-model",
                "purpose": "decision",
                "role": "classify",
                "reserved_at": "2026-12-05T00:00:00Z",
                "status": status,
            }
        store = InMemoryStore(state)
        received = []

        def discover(_snapshot, _today, *, resume_candidates=()):
            received.extend(resume_candidates)
            return []

        knowledge_pipeline.run(
            "assisted", store, {"discover_candidates": discover},
            endpoint, Clock(), stage="maintenance",
        )

        self.assertEqual(
            [(priority, saved["candidate_id"]) for priority, saved in received],
            [
                (0, candidates[0][0]["candidate_id"]),
                (1, candidates[1][0]["candidate_id"]),
                (2, candidates[2][0]["candidate_id"]),
            ],
        )
        self.assertEqual(received[0][1], candidates[0][0])

    def test_failed_parent_persistence_holds_child_but_saves_unrelated_candidate(self):
        _saved, _observation, base_store, endpoint = saved_pending_maintenance_fixture()
        parent = make_candidate(candidate_id="4" * 64)
        child = make_candidate(candidate_id="5" * 64, dependencies=[parent["candidate_id"]])
        unrelated = make_candidate(candidate_id="6" * 64)
        for candidate in (parent, child, unrelated):
            candidate["state"] = "DISCOVERED"

        class ParentCommitFailsOnce(CountingStore):
            failed_parent_commit = False

            def commit(self, expected_head, state):
                if parent["candidate_id"] in state["candidates"] \
                        and not self.failed_parent_commit:
                    self.failed_parent_commit = True
                    raise OSError("simulated parent persistence failure")
                return super().commit(expected_head, state)

        store = ParentCommitFailsOnce(base_store.load()[1])
        result = knowledge_pipeline.run(
            "assisted", store,
            {"discover_candidates": lambda *_, **__: [child, unrelated, parent]},
            endpoint, Clock(), stage="maintenance",
        )

        persisted = store.load()[1]["candidates"]
        self.assertNotIn(parent["candidate_id"], persisted)
        self.assertNotIn(child["candidate_id"], persisted)
        self.assertIn(unrelated["candidate_id"], persisted)
        self.assertIn(child["candidate_id"], result["held_candidate_ids"])

    def test_already_persisted_eligible_parent_allows_child_to_be_staged(self):
        _saved, _observation, base_store, endpoint = saved_pending_maintenance_fixture()
        parent = make_candidate(candidate_id="c" * 64)
        child = make_candidate(candidate_id="d" * 64, dependencies=[parent["candidate_id"]])
        parent["state"] = "VALIDATED"
        child["state"] = "DISCOVERED"
        state = base_store.load()[1]
        state["candidates"][parent["candidate_id"]] = parent
        store = InMemoryStore(state)

        result = knowledge_pipeline.run(
            "assisted", store,
            {"discover_candidates": lambda *_, **__: [child]},
            endpoint, Clock(), stage="maintenance",
        )

        persisted = store.load()[1]["candidates"]
        self.assertIn(parent["candidate_id"], persisted)
        self.assertIn(child["candidate_id"], persisted)
        self.assertIn(child["candidate_id"], result["staged_candidate_ids"])

    def test_persisted_dependency_closure_requires_transitive_eligible_ancestors(self):
        root = make_candidate(candidate_id="7" * 64)
        parent = make_candidate(candidate_id="8" * 64, dependencies=[root["candidate_id"]])
        child = make_candidate(candidate_id="9" * 64, dependencies=[parent["candidate_id"]])
        persisted = {item["candidate_id"]: item for item in (root, parent)}

        self.assertTrue(
            knowledge_pipeline._persisted_dependency_closure_available(child, persisted),
        )
        del persisted[root["candidate_id"]]
        self.assertFalse(
            knowledge_pipeline._persisted_dependency_closure_available(child, persisted),
        )

        persisted[root["candidate_id"]] = copy.deepcopy(root)
        persisted[root["candidate_id"]]["state"] = "REJECTED"
        self.assertFalse(
            knowledge_pipeline._persisted_dependency_closure_available(child, persisted),
        )

    def test_lost_parent_commit_response_reconciles_from_latest_state_before_child(self):
        _saved, _observation, base_store, endpoint = saved_pending_maintenance_fixture()
        parent = make_candidate(candidate_id="a" * 64)
        child = make_candidate(candidate_id="b" * 64, dependencies=[parent["candidate_id"]])
        for candidate in (parent, child):
            candidate["state"] = "DISCOVERED"

        class ParentCommitResponseLost(CountingStore):
            lost_response = False

            def commit(self, expected_head, state):
                result = super().commit(expected_head, state)
                if parent["candidate_id"] in state["candidates"] and not self.lost_response:
                    self.lost_response = True
                    raise OSError("simulated lost parent commit response")
                return result

        store = ParentCommitResponseLost(base_store.load()[1])
        result = knowledge_pipeline.run(
            "assisted", store,
            {"discover_candidates": lambda *_, **__: [child, parent]},
            endpoint, Clock(), stage="maintenance",
        )

        persisted = store.load()[1]["candidates"]
        self.assertIn(parent["candidate_id"], persisted)
        self.assertIn(child["candidate_id"], persisted)
        self.assertEqual(
            set(result["staged_candidate_ids"]),
            {parent["candidate_id"], child["candidate_id"]},
        )
        self.assertNotIn(parent["candidate_id"], result["held_candidate_ids"])

    def _run_extraction_pick(self, endpoint, store, selected, content):
        def fetch(row, _):
            return {
                "complete": True,
                "normalized_content": content,
                "final_url": row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            return knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: selected.append(row["id"])
                    or {"status": "CONTINUE", "candidates": []},
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

    def _run_with_due_source(self, endpoint, store, source_id, providers):
        with patch.object(
            knowledge_domains, "select_revalidation",
            return_value=[{"source_id": source_id, "priority": "DUE", "reason": "expired"}],
        ), patch.object(knowledge_domains, "_REVALIDATION_SLOTS", 1), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            return knowledge_pipeline.run(
                "assisted", store, providers, endpoint, Clock(), stage="maintenance",
            )

    def _saved_extracted_candidate_fixture(self):
        text = "Codex settings require verified workflow guidance."
        candidate = make_candidate(
            source_text=text, scope="Codex workflow settings",
            en="Configure Codex workflow settings.",
        )
        candidate["state"] = "EXTRACTED"
        candidate["provenance"]["origin"] = "gemini-extractor"
        context = make_context(candidate)
        row = copy.deepcopy(context["sources"][candidate["source_id"]])
        row.update(
            verification_state="ACTIVE", content_sha256=None,
            inspected="2026-12-04", expires="2027-03-01",
            last_attempt_at="2026-12-04T01:00:00Z",
        )
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.snapshot["context"].update(context)
        endpoint.snapshot["context"]["sources"][candidate["source_id"]] = row
        store = CountingStore()
        return text, candidate, endpoint, store

    def test_extraction_stages_persist_and_bind_candidate_for_curator(self):
        row = source("fixture")
        row.update(target="claude", publisher="Anthropic")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        endpoint.snapshot["context"]["sources"] = {"fixture": row}
        endpoint.snapshot["context"]["targets"] = {
            "common": {"id": "common", "kind": "common", "name": "Shared conventions"},
            "claude": {"id": "claude", "kind": "family", "name": "Claude"},
        }
        text = "Agents use event-driven scheduling to handle external events."
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        response = iter([
            {"decision": "analyze", "reason": "fixture"},
            {"proposals": [{"action": "add", "practice_id": "", "target": "common",
                            "category": "workflow", "status": "candidate",
                            "en": "Use event-driven scheduling.", "ja": "イベントに応じて処理する。",
                            "scope": "General agent architectures", "reason": "Fixture.",
                            "evidence_quote": text}]},
        ])
        store = CountingStore()
        config = maintenance.config()
        now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        def extract(source_row, content, context, s, e, runtime, epoch, instant, clock):
            return knowledge_extractor.extract_observation(
                s, e, runtime, epoch, source_row, content, context["targets"],
                context["practices"], context["registry_sha256"], "fixture-key", True,
                config, instant,
            )
        def fetch(*_):
            return {"complete": True, "normalized_content": text,
                    "final_url": row["url"], "sha256": fingerprint}
        with patch.object(maintenance, "_prepare_model_transport",
                          side_effect=lambda *_: lambda: next(response)), \
                patch.object(knowledge_domains, "observe_source", return_value=[]):
            for instant in (now, now + timedelta(seconds=15)):
                knowledge_pipeline.run(
                    "assisted", store, {"fetch_source": fetch, "extract": extract},
                    endpoint, lambda: instant, stage="maintenance",
                )
        saved = store.load()[1]["candidates"]
        self.assertEqual(len(saved), 1)
        candidate = next(iter(saved.values()))
        self.assertEqual(candidate["target"], "common")
        binding = endpoint.snapshot["context"]["candidate_contexts"][candidate["candidate_id"]]
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(
            candidate, binding, endpoint.snapshot["context"],
        ))
        received = []
        result = knowledge_pipeline.run(
            "assisted", store,
            {"curate": lambda candidate, context, *_: received.append((candidate, context)) or None},
            endpoint, lambda: now + timedelta(seconds=30), stage="curate",
        )
        self.assertEqual(received[0][0]["candidate_id"], candidate["candidate_id"])
        self.assertEqual(received[0][0]["state"], "VALIDATED")
        self.assertIn(candidate["candidate_id"], result["held_candidate_ids"])

    def test_extracted_candidate_contexts_are_not_partially_committed(self):
        row = source("fixture")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        endpoint.snapshot["context"]["sources"] = {"fixture": row}
        content = "Agents can verify changes."
        fingerprint = hashlib.sha256(content.encode()).hexdigest()
        candidates = []
        for label in ("first", "unpersisted", "last"):
            candidate = make_candidate(
                source_id="fixture", source_text=content, en=f"Use {label} guidance.",
            )
            candidate["state"] = "EXTRACTED"
            candidate["provenance"]["origin"] = "gemini-extractor"
            candidates.append(candidate)

        store = CountingStore()

        def extract(*_):
            head, state = store.load()
            for candidate in (candidates[0], candidates[2]):
                state["candidates"][candidate["candidate_id"]] = candidate
            store.commit(head, state)
            return {"candidates": candidates}

        fetch = lambda *_: {
            "complete": True, "normalized_content": content,
            "final_url": row["url"], "sha256": fingerprint,
        }
        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            result = knowledge_pipeline.run(
                "assisted", store, {"fetch_source": fetch, "extract": extract},
                endpoint, Clock(), stage="maintenance",
            )

        bound_ids = set(
            endpoint.snapshot["context"].get("candidate_contexts", {}),
        )
        valid_ids = {
            candidates[0]["candidate_id"], candidates[2]["candidate_id"],
        }
        self.assertIn("extraction_failed", {
            item["reason"] for item in result["exceptions"]
        })
        self.assertIn(bound_ids, (set(), valid_ids))

    def test_extractor_receives_verified_maintenance_fetch_without_second_fetch(self):
        row = source("fixture")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.snapshot["context"]["sources"] = {"fixture": row}
        content = "Agents use event-driven scheduling to handle external events."
        fingerprint = hashlib.sha256(content.encode()).hexdigest()
        calls, observed = [], []
        def fetch(*_):
            calls.append("fetch")
            return {"complete": True, "normalized_content": content,
                    "final_url": row["url"], "sha256": fingerprint}
        def extract(*args):
            observed.append(args)
            return {"status": "COMPLETE", "candidates": []}
        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            result = knowledge_pipeline.run(
                "assisted", CountingStore(),
                {"fetch_source": fetch, "extract": extract}, endpoint, Clock(),
                stage="maintenance",
            )
        self.assertEqual(result["extractor"], {"source_id": "fixture", "status": "COMPLETE"})
        self.assertEqual(calls, ["fetch"])
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][0]["id"], "fixture")
        self.assertEqual(observed[0][1], content)

    def test_extraction_eligibility_respects_source_verification_state(self):
        # Explicit scenario inputs, not the live registry's state.
        for verification_state, expected in (
            ("UNVERIFIED", ["fixture"]),
            ("ACTIVE", ["fixture"]),
            ("STALE", []),
            ("UNAVAILABLE", []),
            ("SUPPRESSED", []),
        ):
            with self.subTest(verification_state=verification_state):
                row = source("fixture")
                row["verification_state"] = verification_state
                endpoint = PipelineEndpoint(sources=[row])
                endpoint.snapshot["context"]["sources"] = {"fixture": row}
                content = "Synthetic verified source content."
                selected = []

                def fetch(source_row, _):
                    return {
                        "complete": True,
                        "normalized_content": content,
                        "final_url": source_row["url"],
                        "sha256": hashlib.sha256(content.encode()).hexdigest(),
                    }

                with patch.object(
                    knowledge_domains, "select_revalidation",
                    return_value=[{
                        "source_id": "fixture", "priority": "DUE",
                        "reason": "restore_probe",
                    }],
                ), patch.object(knowledge_domains, "observe_source", return_value=[]):
                    knowledge_pipeline.run(
                        "assisted", CountingStore(),
                        {
                            "fetch_source": fetch,
                            "extract": lambda source_row, *_: selected.append(source_row["id"])
                            or {"status": "CONTINUE", "candidates": []},
                        },
                        endpoint, Clock(), stage="maintenance",
                    )

                self.assertEqual(selected, expected)

    def test_extractor_quota_reconciliation_blocks_discovery(self):
        row = source("fixture")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.snapshot["context"]["sources"] = {"fixture": row}
        content = "Agents can verify changes."
        store = CountingStore()
        discovered = []

        def fetch(source_row, _):
            return {
                "complete": True,
                "normalized_content": content,
                "final_url": source_row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        def extract(*_):
            head, state = store.load()
            state["budgets"]["extractor"]["reconciliation_required"] = True
            store.commit(head, state)
            return {"status": "CONTINUE", "candidates": []}

        with patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": fetch,
                    "extract": extract,
                    "discover_candidates": lambda *_, **__: discovered.append(True) or [],
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        self.assertEqual(discovered, [])
        self.assertTrue(result["quota_reconciliation_required"])
        self.assertEqual(result["status"], "QUOTA_RECONCILIATION_REQUIRED")

    def test_extractor_exception_refreshes_quota_reconciliation(self):
        row = source("fixture")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.snapshot["context"]["sources"] = {"fixture": row}
        content = "Agents can verify changes."
        store = CountingStore()
        load_calls = []
        original_load = store.load

        def load():
            load_calls.append(True)
            return original_load()

        store.load = load
        loads_at_failure = []

        def fetch(source_row, _):
            return {
                "complete": True,
                "normalized_content": content,
                "final_url": source_row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        def extract(*_):
            head, state = store.load()
            state["budgets"]["extractor"]["reconciliation_required"] = True
            store.commit(head, state)
            loads_at_failure.append(len(load_calls))
            raise RuntimeError("extractor interrupted after persistence")

        with patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {"fetch_source": fetch, "extract": extract},
                endpoint,
                Clock(),
                stage="maintenance",
            )

        self.assertTrue(result["quota_reconciliation_required"])
        self.assertEqual(result["status"], "QUOTA_RECONCILIATION_REQUIRED")
        self.assertGreater(len(load_calls), loads_at_failure[0])

    def test_pending_extraction_is_refetched_within_existing_revalidation_limit(self):
        row = source("pending")
        row.update(verification_state="ACTIVE", content_sha256="a" * 64,
                   inspected="2026-12-05", expires="2027-03-01",
                   last_attempt_at="2026-12-05T01:00:00Z")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.snapshot["context"]["sources"] = {"pending": row}
        store = CountingStore()
        head, state = store.load()
        knowledge_state.begin_extraction(state, "pending", "a" * 64)
        store.commit(head, state)
        calls = []
        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": lambda row, _: calls.append(row["id"]) or {},
                 "extract": lambda *_: {"status": "COMPLETE", "candidates": []}},
                endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(calls, ["pending"])

    def test_pending_extraction_resume_is_selected_for_extraction(self):
        resume = source("a-resume")
        resume.update(verification_state="ACTIVE", content_sha256="a" * 64,
                      inspected="2026-12-04", expires="2027-03-01",
                      last_attempt_at="2026-12-04T01:00:00Z")
        due = source("z-due")
        endpoint = PipelineEndpoint(sources=[resume, due])
        endpoint.snapshot["context"]["sources"] = {
            row["id"]: row for row in (resume, due)
        }
        store = CountingStore()
        head, state = store.load()
        knowledge_state.begin_extraction(state, "a-resume", "a" * 64)
        store.commit(head, state)
        selected = []
        content = "Agents can verify changes."

        self._run_extraction_pick(endpoint, store, selected, content)

        self.assertEqual(selected, ["a-resume"])

    def test_naturally_due_pending_extraction_is_selected_for_resume(self):
        pending = source("a-pending")
        pending.update(
            verification_state="ACTIVE", content_sha256="a" * 64,
            inspected="2026-12-04", expires="2026-12-06",
        )
        other_due = source("b-due")
        other_due.update(
            verification_state="ACTIVE", content_sha256="b" * 64,
            inspected="2026-12-04", expires="2026-12-06",
        )
        endpoint = PipelineEndpoint(sources=[pending, other_due])
        endpoint.snapshot["context"]["sources"] = {
            row["id"]: row for row in (pending, other_due)
        }
        store = CountingStore()
        head, state = store.load()
        knowledge_state.begin_extraction(state, "a-pending", "a" * 64)
        store.commit(head, state)
        selected = []
        content = "Agents can verify changes."

        def fetch(row, _):
            return {
                "complete": True,
                "normalized_content": content,
                "final_url": row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            result = knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: selected.append(row["id"])
                    or {"status": "CONTINUE", "candidates": []},
                },
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(set(result["due_source_ids"]), {"a-pending", "b-due"})
        self.assertEqual(selected, ["a-pending"])

    def test_quota_unknown_does_not_inject_pending_extraction_due_source(self):
        pending = source("pending")
        pending["verification_state"] = "ACTIVE"
        due = source("due")
        endpoint = PipelineEndpoint(sources=[pending, due])
        endpoint.snapshot["context"]["sources"] = {
            row["id"]: row for row in (pending, due)
        }
        store = CountingStore()
        head, state = store.load()
        knowledge_state.begin_extraction(state, "pending", "a" * 64)
        state["budgets"]["extractor"]["reconciliation_required"] = True
        store.commit(head, state)
        fetched, extracted = [], []
        result = self._run_with_due_source(
            endpoint,
            store,
            "due",
            {
                "fetch_source": lambda row, _: fetched.append(row["id"]) or {},
                "extract": lambda row, *_: extracted.append(row["id"]) or {
                    "status": "CONTINUE", "candidates": [],
                },
            },
        )

        self.assertEqual(result["due_source_ids"], ["due"])
        self.assertEqual(fetched, ["due"])
        self.assertEqual(extracted, [])

    def test_ready_maintenance_resume_with_pending_extraction_does_not_evict_due_source(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        resume_source_id = candidate["source_id"]
        head, state = store.load()
        knowledge_state.begin_extraction(
            state, resume_source_id, "a" * 64,
        )
        store.commit(head, state)
        other = source("other-due")
        endpoint.snapshot["sources"] = [other]
        endpoint.snapshot["context"]["sources"][other["id"]] = other
        fetched, extracted = [], []
        result = self._run_with_due_source(
            endpoint,
            store,
            "other-due",
            {
                "fetch_source": lambda row, _: fetched.append(row["id"]) or {},
                "extract": lambda row, *_: extracted.append(row["id"]) or {
                    "status": "CONTINUE", "candidates": [],
                },
            },
        )

        self.assertNotEqual(resume_source_id, "other-due")
        self.assertEqual(result["due_source_ids"], ["other-due"])
        self.assertEqual(fetched, ["other-due"])
        self.assertEqual(extracted, [])

    def test_candidate_context_resume_does_not_evict_pending_extraction(self):
        text, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        resume_source_id = candidate["source_id"]
        pending = source("pending-extraction")
        pending["verification_state"] = "ACTIVE"
        endpoint.snapshot["sources"] = [pending, endpoint.snapshot["sources"][0]]
        endpoint.snapshot["context"]["sources"][pending["id"]] = pending
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = candidate
        knowledge_state.begin_extraction(state, pending["id"], "a" * 64)
        store.commit(head, state)
        extracted = []

        def fetch(source_row, _):
            return {
                "complete": True,
                "normalized_content": text,
                "final_url": source_row["url"],
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }

        with patch.object(
            knowledge_domains, "select_revalidation",
            return_value=[{
                "source_id": pending["id"], "priority": "DUE",
                "reason": "expired",
            }],
        ), patch.object(
            knowledge_domains, "_REVALIDATION_SLOTS", 1,
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": fetch,
                    "extract": lambda source_row, *_: extracted.append(source_row["id"])
                    or {"status": "CONTINUE", "candidates": []},
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        self.assertNotEqual(resume_source_id, pending["id"])
        self.assertEqual(result["due_source_ids"], [pending["id"]])
        self.assertEqual(extracted, [pending["id"]])

    def test_candidate_group_allocation_preserves_budget_and_is_deterministic(self):
        select = knowledge_pipeline._select_resume_sources
        groups = {"candidate-a": {"a", "b"}, "candidate-b": {"b", "c"}}
        with patch.object(knowledge_domains, "_REVALIDATION_SLOTS", 3):
            chosen, held = select([], set(), groups, {"a", "b", "c"}, set(), "2026-12-05")
            self.assertEqual({row["source_id"] for row in chosen}, {"a", "b", "c"})
            self.assertEqual(len(chosen), 3)
            self.assertEqual(held, [])
            self.assertEqual((chosen, held), select(
                [], set(), dict(reversed(list(groups.items()))), {"a", "b", "c"}, set(), "2026-12-05",
            ))
        due = [
            {"source_id": "urgent", "priority": "PROTECTIVE", "reason": "expired"},
            {"source_id": "routine", "priority": "DUE", "reason": "unverified_source"},
            {"source_id": "pending", "priority": "DUE", "reason": "extraction_resume"},
        ]
        with patch.object(knowledge_domains, "_REVALIDATION_SLOTS", 3):
            chosen, held = select(
                due, {"pending"}, {"candidate-a": {"a", "b"}},
                {"a", "b", "pending"}, set(), "2026-12-05",
            )
        self.assertEqual(chosen, due)
        self.assertEqual(held, ["candidate-a"])

    def test_curator_is_not_called_when_receipt_authority_becomes_unavailable(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = candidate
        endpoint = PipelineEndpoint()
        answers = [endpoint.receipt_authority()]
        endpoint.receipt_authority = lambda: answers.pop() if answers else None
        store = CountingStore(state)
        result = knowledge_pipeline.run(
            "assisted", store,
            {"curate": lambda *_: self.fail("curator reached without authority")},
            endpoint, Clock(),
        )
        self.assertEqual(result["curator_holds"], [{
            "candidate_id": candidate["candidate_id"],
            "reason": "receipt_authority_unavailable",
        }])
        self.assertEqual(store.load()[1], state)

    def test_candidate_groups_preserve_routine_reservation_without_protective_due(self):
        due = [
            {"source_id": "routine-a", "priority": "DUE", "reason": "unverified_source"},
            {"source_id": "routine-b", "priority": "DUE", "reason": "unverified_source"},
            {"source_id": "changed", "priority": "DUE", "reason": "changed"},
        ]
        with patch.object(knowledge_domains, "_REVALIDATION_SLOTS", 3):
            chosen, held = knowledge_pipeline._select_resume_sources(
                due, set(), {"candidate": {"source-a", "source-b"}},
                {"source-a", "source-b"}, set(), "2026-12-05",
            )

        self.assertEqual(
            {row["source_id"] for row in chosen},
            {"routine-a", "routine-b", "changed"},
        )
        self.assertEqual(held, ["candidate"])

    def test_multi_source_recovery_round_trips_handoff_without_curate_fetch(self):
        import tempfile
        from pathlib import Path
        import knowledge_github

        for scenario in (
            "non_due", "partial_due", "invalid_secondary", "insufficient",
            "stale_group",
        ):
            with self.subTest(scenario=scenario):
                text_a = "First independent source supports scoped guidance."
                text_b = "Second independent source confirms the same scope."
                candidate = make_candidate(source_id="source-a", source_text=text_a)
                candidate["state"] = "VALIDATED"
                secondary = make_candidate(source_id="source-b", source_text=text_b)
                candidate["evidence"].extend(secondary["evidence"])
                rows = [source("source-a"), source("source-b")]
                for row, content in zip(rows, (text_a, text_b)):
                    row.update(
                        verification_state=(
                            "STALE" if scenario == "stale_group" else "ACTIVE"
                        ),
                        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
                        expires="2027-03-01",
                    )
                endpoint = PipelineEndpoint(sources=rows)
                context = endpoint.snapshot["context"]
                context["sources"] = {row["id"]: row for row in rows}
                context["candidate_contexts"] = {}
                endpoint.pipeline_snapshot = lambda: endpoint.snapshot
                state = empty_state()
                state["candidates"][candidate["candidate_id"]] = candidate
                store = CountingStore(state)
                calls = []

                def fetch(row, _):
                    ident = row["id"]
                    calls.append(ident)
                    content = text_a if ident == "source-a" else text_b
                    if scenario == "invalid_secondary" and ident == "source-b":
                        content += " changed"
                    return {"complete": True, "normalized_content": content,
                            "final_url": row["url"], "sha256": hashlib.sha256(content.encode()).hexdigest()}

                due = ([{"source_id": "source-a", "priority": "DUE", "reason": "unverified_source"}]
                       if scenario == "partial_due" else [])
                with patch.object(knowledge_domains, "select_revalidation", return_value=due), patch.object(
                    knowledge_domains, "_REVALIDATION_SLOTS", 1 if scenario == "insufficient" else 10,
                ), patch.object(knowledge_domains, "observe_source", return_value=[]):
                    result = knowledge_pipeline.run(
                        "assisted", store, {"fetch_source": fetch}, endpoint, Clock(), stage="maintenance",
                    )
                ident = candidate["candidate_id"]
                bindings = context["candidate_contexts"]
                if scenario == "insufficient":
                    self.assertEqual(calls, [])
                    self.assertIn(ident, result["held_candidate_ids"])
                    self.assertNotIn(ident, bindings)
                else:
                    self.assertCountEqual(calls, ["source-a", "source-b"])
                    self.assertEqual(len(calls), 2)
                if scenario == "invalid_secondary":
                    self.assertNotIn(ident, bindings)
                if scenario in {"non_due", "partial_due", "stale_group"}:
                    self.assertTrue(knowledge_pipeline._staged_evidence_matches(
                        candidate, bindings[ident], context,
                    ))
                payload = {
                    "schema_version": 1, "repository": REPOSITORY,
                    "run_id": endpoint.runtime["run_id"], "run_attempt": endpoint.runtime["run_attempt"],
                    **{field: context[field] for field in (
                        "master_sha", "workflow_blob_sha", "control_epoch",
                        "context_digest", "policy_identity",
                    )},
                    "candidate_contexts": {
                        key: knowledge_github._scope_handoff_binding(candidate, binding)
                        for key, binding in bindings.items()
                    },
                }
                with tempfile.TemporaryDirectory() as temporary:
                    path = Path(temporary) / "handoff.json"
                    knowledge_github._write_candidate_handoff(
                        path, knowledge_github._fit_handoff_payload(payload),
                    )
                    context["candidate_contexts"] = knowledge_github._read_candidate_handoff(
                        path, context, endpoint.runtime,
                    )
                received = []
                knowledge_pipeline.run(
                    "assisted", store, {
                        "fetch_source": lambda *_: self.fail("curate must not fetch"),
                        "curate": lambda value, binding, *_: received.append((value, binding)),
                    }, endpoint, Clock(), stage="curate",
                )
                if scenario in {"non_due", "partial_due", "stale_group"}:
                    self.assertEqual(len(received), 1)
                    self.assertEqual(received[0][1]["verified_evidence"], candidate["evidence"])
                else:
                    self.assertEqual(received, [])

    def test_candidate_context_resume_fetches_source_without_assigning_extraction(self):
        text, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = candidate
        store.commit(head, state)
        fetched, extracted = [], []

        def fetch(source_row, _):
            fetched.append(source_row["id"])
            return {
                "complete": True, "normalized_content": text,
                "final_url": source_row["url"],
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }

        with patch.object(
            knowledge_domains, "select_revalidation", return_value=[],
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": fetch,
                    "extract": lambda source_row, *_: extracted.append(source_row["id"]) or {
                        "status": "CONTINUE", "candidates": [],
                    },
                },
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(fetched, [candidate["source_id"]])
        self.assertEqual(extracted, [])
        self.assertEqual(result["due_source_ids"], [candidate["source_id"]])
        self.assertEqual(
            result["source_selection"]["purpose_counts"]["candidate_context_recovery"],
            1,
        )

    def test_candidate_context_resume_does_not_fetch_suspended_evidence_source(self):
        _, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        source_id = candidate["source_id"]
        endpoint.snapshot["context"]["sources"][source_id]["monitoring"] = {
            "status": "suspended",
            "reason": "cross-host redirect outside the approved source boundary",
            "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
        }
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = candidate
        store.commit(head, state)
        fetched = []

        with patch.object(
            knowledge_domains, "select_revalidation", return_value=[],
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": lambda row, _: fetched.append(row["id"]) or {}},
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(fetched, [])
        self.assertIn(candidate["candidate_id"], result["held_candidate_ids"])
        self.assertIn(
            {"candidate_id": candidate["candidate_id"],
             "reason": "source_suspended"},
            result.get("candidate_context_holds", []),
        )
        self.assertEqual(
            result["held_candidate_ids"].count(candidate["candidate_id"]), 1,
        )

    def test_suspended_semantic_hold_survives_deferred_resume_selection(self):
        _, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        candidate["state"] = "CURATED"
        candidate["operation_kind"] = "SEMANTIC"
        source_id = candidate["source_id"]
        endpoint.snapshot["context"]["sources"][source_id]["monitoring"] = {
            "status": "suspended",
            "reason": "source boundary changed",
            "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
        }
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = candidate
        store.commit(head, state)

        with patch.object(
            knowledge_domains, "select_revalidation", return_value=[],
        ), patch.object(
            knowledge_pipeline, "_select_resume_sources",
            return_value=([], ["deferred-candidate"]),
        ):
            result = knowledge_pipeline.run(
                "assisted", store, {}, endpoint, Clock(), stage="all",
            )

        self.assertIn(
            {"candidate_id": candidate["candidate_id"],
             "reason": "source_suspended"},
            result.get("candidate_context_holds", []),
            result,
        )

    def test_candidate_context_resume_reobserves_stale_evidence_source(self):
        text, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        source_id = candidate["source_id"]
        endpoint.snapshot["sources"][0]["verification_state"] = "STALE"
        endpoint.snapshot["context"]["sources"][source_id]["verification_state"] = "STALE"
        unrelated = source("unrelated-stale")
        unrelated["verification_state"] = "STALE"
        endpoint.snapshot["sources"].append(unrelated)
        endpoint.snapshot["context"]["sources"][unrelated["id"]] = unrelated
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        head, state = store.load()
        candidate["state"] = "VALIDATED"
        state["candidates"][candidate["candidate_id"]] = candidate
        store.commit(head, state)
        fetched = []
        fingerprint = hashlib.sha256(text.encode()).hexdigest()

        def fetch(row, _):
            fetched.append(row["id"])
            return {
                "complete": True,
                "normalized_content": text,
                "final_url": row["url"],
                "sha256": fingerprint,
            }

        with patch.object(
            knowledge_domains, "select_revalidation", return_value=[],
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {"fetch_source": fetch},
                endpoint,
                Clock(),
                stage="maintenance",
            )

        binding = endpoint.snapshot["context"].get("candidate_contexts", {}).get(
            candidate["candidate_id"],
        )
        self.assertEqual(fetched, [source_id])
        self.assertNotIn(candidate["candidate_id"], result["held_candidate_ids"])
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(
            candidate, binding, endpoint.snapshot["context"],
        ))
        _head, updated = store.load()
        self.assertEqual(updated["attempts"], state["attempts"])
        self.assertEqual(updated["candidates"][candidate["candidate_id"]], candidate)

    def test_stale_semantic_context_resume_does_not_resume_pending_extraction(self):
        text, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        source_id = candidate["source_id"]
        candidate["state"] = "VALIDATED"
        row = endpoint.snapshot["sources"][0]
        row["verification_state"] = "STALE"
        row["content_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        endpoint.snapshot["context"]["sources"][source_id] = row
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        progress = knowledge_state.begin_extraction(
            state, source_id, hashlib.sha256(text.encode()).hexdigest(),
        )
        self.assertEqual(progress["status"], "PENDING")
        store.commit(head, state)
        fetched, extracted = [], []

        def fetch(source_row, _):
            fetched.append(source_row["id"])
            return {
                "complete": True, "normalized_content": text,
                "final_url": source_row["url"],
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }

        with patch.object(
            knowledge_domains, "select_revalidation",
            return_value=[{
                "source_id": source_id, "priority": "DUE", "reason": "stale",
            }],
        ), patch.object(
            knowledge_domains, "_REVALIDATION_SLOTS", 4,
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": fetch,
                    "extract": lambda source_row, *_: extracted.append(
                        source_row["id"],
                    ) or {"status": "CONTINUE", "candidates": []},
                },
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(fetched, [source_id])
        self.assertEqual(extracted, [])
        self.assertEqual(result["due_source_ids"], [source_id])
        self.assertEqual(
            result["source_selection"]["purpose_counts"]["extraction_resume"], 0,
        )
        self.assertNotIn(candidate["candidate_id"], result["held_candidate_ids"])
        binding = endpoint.snapshot["context"]["candidate_contexts"][
            candidate["candidate_id"]
        ]
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(
            candidate, binding, endpoint.snapshot["context"],
        ))
        updated = store.load()[1]
        self.assertEqual(updated["extraction_progress"][source_id], progress)
        self.assertEqual(updated["attempts"], state["attempts"])
        self.assertEqual(updated["candidates"][candidate["candidate_id"]], candidate)

    def test_stale_semantic_group_fit_reason_does_not_resume_pending_extraction(self):
        text, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        source_id = candidate["source_id"]
        candidate["state"] = "VALIDATED"
        row = endpoint.snapshot["sources"][0]
        row["verification_state"] = "STALE"
        endpoint.snapshot["context"]["sources"][source_id] = row
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        pending = knowledge_state.begin_extraction(state, source_id, fingerprint)
        self.assertEqual(pending["status"], "PENDING")
        store.commit(head, state)
        fetched, extracted = [], []

        def fetch(source_row, _):
            fetched.append(source_row["id"])
            return {
                "complete": True, "normalized_content": text,
                "final_url": source_row["url"], "sha256": fingerprint,
            }

        with patch.object(
            knowledge_domains, "select_revalidation", return_value=[],
        ), patch.object(
            knowledge_domains, "_REVALIDATION_SLOTS", 4,
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": fetch,
                    "extract": lambda source_row, *_: extracted.append(
                        source_row["id"],
                    ) or {"status": "CONTINUE", "candidates": []},
                },
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(result["due_source_ids"], [source_id])
        self.assertEqual(fetched, [source_id])
        self.assertEqual(extracted, [])
        self.assertNotIn(candidate["candidate_id"], result["held_candidate_ids"])
        binding = endpoint.snapshot["context"]["candidate_contexts"][
            candidate["candidate_id"]
        ]
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(
            candidate, binding, endpoint.snapshot["context"],
        ))

    def test_stale_pending_extraction_is_not_selected_when_semantic_group_cannot_fit(self):
        text_a = "First source contains the saved semantic evidence."
        text_b = "Second source is also required for the complete evidence group."
        fingerprint_a = hashlib.sha256(text_a.encode()).hexdigest()
        candidate = make_candidate(source_text=text_a)
        candidate["state"] = "VALIDATED"
        second_source_id = "copilot-instructions"
        candidate["evidence"].extend(make_candidate(
            source_id=second_source_id, source_text=text_b,
        )["evidence"])
        candidate_context = make_context(candidate)
        first_source_id = candidate["source_id"]
        row_a, row_b = source(first_source_id), source(second_source_id)
        row_a.update(verification_state="STALE", content_sha256=fingerprint_a)
        row_b.update(verification_state="ACTIVE", content_sha256=hashlib.sha256(
            text_b.encode(),
        ).hexdigest())
        endpoint = PipelineEndpoint(sources=[row_a, row_b])
        endpoint.snapshot["context"].update(candidate_context)
        endpoint.snapshot["context"]["sources"] = {
            row["id"]: row for row in (row_a, row_b)
        }
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        store = CountingStore()
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        pending = knowledge_state.begin_extraction(
            state, first_source_id, fingerprint_a,
        )
        self.assertEqual(pending["status"], "PENDING")
        store.commit(head, state)

        for scenario in ("required_source_unavailable", "group_over_budget"):
            with self.subTest(scenario=scenario):
                row_b["verification_state"] = (
                    "UNAVAILABLE" if scenario == "required_source_unavailable" else "ACTIVE"
                )
                endpoint.snapshot["sources"] = [row_a, row_b]
                fetched, extracted = [], []

                def fetch(source_row, _):
                    fetched.append(source_row["id"])
                    if (scenario == "required_source_unavailable"
                            and source_row["id"] == second_source_id):
                        raise OSError("fixture source unavailable")
                    content = text_a if source_row["id"] == first_source_id else text_b
                    return {
                        "complete": True, "normalized_content": content,
                        "final_url": source_row["url"],
                        "sha256": hashlib.sha256(content.encode()).hexdigest(),
                    }

                limit = 4 if scenario == "required_source_unavailable" else 1
                before = store.load()[1]
                with patch.object(
                    knowledge_domains, "select_revalidation",
                    return_value=[{
                        "source_id": first_source_id, "priority": "DUE",
                        "reason": "stale",
                    }],
                ), patch.object(
                    knowledge_domains, "_REVALIDATION_SLOTS", limit,
                ), patch.object(
                    knowledge_domains, "observe_source", return_value=[],
                ):
                    result = knowledge_pipeline.run(
                        "assisted", store,
                        {
                            "fetch_source": fetch,
                            "extract": lambda source_row, *_: extracted.append(
                                source_row["id"],
                            ) or {"status": "CONTINUE", "candidates": []},
                        },
                        endpoint, Clock(), stage="maintenance",
                    )

                self.assertEqual(fetched, [first_source_id])
                self.assertEqual(extracted, [])
                self.assertIn(candidate["candidate_id"], result["held_candidate_ids"])
                updated = store.load()[1]
                self.assertEqual(updated["attempts"], before["attempts"])
                self.assertEqual(
                    updated["candidates"][candidate["candidate_id"]],
                    before["candidates"][candidate["candidate_id"]],
                )

    def test_stale_semantic_group_exception_does_not_apply_to_operational_group(self):
        today = "2026-12-05"
        due = []
        eligible = set()
        stale = {"required-stale"}

        selected, held = knowledge_pipeline._select_resume_sources(
            due, set(),
            {"semantic-candidate": stale, "operational-candidate": stale},
            eligible, set(), today,
            candidate_group_eligible={"semantic-candidate": stale},
        )

        self.assertEqual(
            [row["source_id"] for row in selected],
            ["required-stale"],
        )
        self.assertEqual(
            [row["reason"] for row in selected],
            ["candidate_context_resume"],
        )
        self.assertEqual(held, ["operational-candidate"])

    def test_linked_batched_semantic_candidate_reobserves_its_stale_group(self):
        prepared, store, endpoint = self._run_autonomous_flow(mode="assisted")
        self.assertEqual(prepared["status"], "BATCH_PREPARED", prepared)
        batch_id = prepared["batch_id"]
        state = store.load()[1]
        candidate_id = state["batches"][batch_id]["items"][0]["candidate_id"]
        candidate = state["candidates"][candidate_id]
        self.assertEqual(candidate["state"], "BATCHED")
        source_id = candidate["source_id"]
        source_row = endpoint.snapshot["context"]["sources"][source_id]
        endpoint.snapshot["sources"] = [source_row]
        content = endpoint.snapshot["context"]["source_snapshots"][source_id][
            "normalized_content"
        ]
        source_row["verification_state"] = "STALE"
        endpoint.snapshot["context"]["sources"][source_id]["verification_state"] = "STALE"
        endpoint.snapshot["context"]["candidate_contexts"].pop(candidate_id, None)
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        fetched, extracted = [], []

        def fetch(row, _):
            fetched.append(row["id"])
            return {
                "complete": True, "normalized_content": content,
                "final_url": row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        with patch.object(
            knowledge_domains, "select_revalidation", return_value=[],
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: extracted.append(row["id"]) or {
                        "status": "CONTINUE", "candidates": [],
                    },
                },
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(fetched, [source_id])
        self.assertEqual(extracted, [])
        self.assertNotIn(candidate_id, result["held_candidate_ids"])
        binding = endpoint.snapshot["context"]["candidate_contexts"][candidate_id]
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(
            candidate, binding, endpoint.snapshot["context"],
        ))
        final_state = store.load()[1]
        self.assertEqual(final_state["batches"][batch_id], state["batches"][batch_id])
        self.assertEqual(
            final_state["candidates"][candidate_id],
            state["candidates"][candidate_id],
        )

    def test_duplicate_extracted_candidate_is_added_to_work_once(self):
        text, candidate, endpoint, store = self._saved_extracted_candidate_fixture()
        real_validate = knowledge_pipeline.validate_candidate
        validated_ids = []

        def persist_and_return_duplicate(*_):
            head, state = store.load()
            state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
            store.commit(head, state)
            return {"status": "COMPLETE", "candidates": [
                copy.deepcopy(candidate), copy.deepcopy(candidate),
            ]}

        def validate_and_count(value):
            checked = real_validate(value)
            validated_ids.append(checked["candidate_id"])
            return checked

        def fetch(source_row, _):
            return {
                "complete": True, "normalized_content": text,
                "final_url": source_row["url"],
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
            }

        with patch.object(
            knowledge_domains, "select_revalidation",
            return_value=[{"source_id": candidate["source_id"],
                           "priority": "DUE", "reason": "expired"}],
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ), patch.object(
            knowledge_pipeline, "validate_candidate", side_effect=validate_and_count,
        ):
            knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": fetch, "extract": persist_and_return_duplicate},
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(validated_ids.count(candidate["candidate_id"]), 5)

    def test_extraction_source_selection_rotates_without_changing_fetch_count(self):
        rows = [source("fixture-a"), source("fixture-b")]
        endpoint = PipelineEndpoint(sources=rows)
        endpoint.snapshot["context"]["sources"] = {row["id"]: row for row in rows}
        today = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        selected, fetched = [], []
        def fetch(row, _):
            fetched.append(row["id"])
            content = "Agents can verify changes."
            return {"complete": True, "normalized_content": content, "final_url": row["url"],
                    "sha256": hashlib.sha256(content.encode()).hexdigest()}
        def extract(row, *_):
            selected.append(row["id"])
            return {"status": "CONTINUE", "candidates": []}
        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            for instant in (today, today + timedelta(days=1)):
                knowledge_pipeline.run(
                    "assisted", CountingStore(), {"fetch_source": fetch, "extract": extract},
                    endpoint, lambda: instant, stage="maintenance",
                )
        self.assertEqual(len(fetched), 4)
        self.assertEqual(len(selected), 2)
        self.assertEqual(set(selected), {"fixture-a", "fixture-b"})

    def test_completed_due_snapshot_does_not_take_extraction_pick_from_new_source(self):
        completed = source("z-completed")
        pending = source("a-new")
        rows = [completed, pending]
        endpoint = PipelineEndpoint(sources=rows)
        endpoint.snapshot["context"]["sources"] = {row["id"]: row for row in rows}
        store = CountingStore()
        content = "Agents can verify changes."
        digest = hashlib.sha256(content.encode()).hexdigest()
        head, state = store.load()
        progress = knowledge_state.begin_extraction(state, "z-completed", digest)
        work = knowledge_state.register_extraction_work(
            state, "z-completed", digest, 0, len(content), "classify",
        )
        reservation = knowledge_state.reserve(state, work, {
            "kind": "extractor",
            "provider": "google-ai-studio-free-tier",
            "role": "classify",
            "model": "gemini-3.8-flash",
        }, Clock()())
        state["attempts"][reservation["reservation_id"]]["status"] = "FINISHED"
        progress.update(
            status="COMPLETE", stage="done", cursor=len(content),
            completed={
                "work_id": work,
                "reservation_id": reservation["reservation_id"],
                "chunk_end": len(content),
                "disposition": "NO_PROPOSAL",
            },
        )
        store.commit(head, state)
        selected = []

        def fetch(row, _):
            return {
                "complete": True,
                "normalized_content": content,
                "final_url": row["url"],
                "sha256": digest,
            }

        with patch.object(
            knowledge_domains, "select_revalidation",
            return_value=[
                {"source_id": "z-completed", "priority": "DUE", "reason": "expired"},
                {"source_id": "a-new", "priority": "DUE", "reason": "expired"},
            ],
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: selected.append(row["id"])
                    or {"status": "CONTINUE", "candidates": []},
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        self.assertEqual(selected, ["a-new"])

    def test_migrated_held_sources_do_not_consume_the_extraction_slot(self):
        rows = [source("fixture-a"), source("fixture-b"), source("fixture-c"),
                source("fixture-d"), source("fixture-e")]
        endpoint = PipelineEndpoint(sources=rows)
        endpoint.snapshot["context"]["sources"] = {row["id"]: row for row in rows}
        content = "Agents can verify changes."
        digest = hashlib.sha256(content.encode()).hexdigest()
        state = empty_state()
        state["migration"]["source_cursors"] = {
            "fixture-a": {"stage": "done", "fingerprint": digest, "cursor": len(content)},
            "fixture-b": {"stage": "ready", "fingerprint": "a" * 64, "cursor": 1},
            "fixture-d": {"stage": ["analyze"], "fingerprint": digest, "cursor": 1},
            "fixture-e": {"stage": {}, "fingerprint": "a" * 64, "cursor": 1},
        }
        store = CountingStore(state)
        selected, fetched = [], []

        def fetch(row, _):
            fetched.append(row["id"])
            return {"complete": True, "normalized_content": content,
                    "final_url": row["url"], "sha256": digest}

        with patch.object(knowledge_domains, "observe_source", return_value=[]), \
                patch.object(knowledge_domains, "select_revalidation",
                             return_value=[{"source_id": row["id"]} for row in rows]):
            result = knowledge_pipeline.run(
                "assisted", store, {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: selected.append(row["id"])
                    or {"status": "CONTINUE", "candidates": []},
                }, endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(fetched, ["fixture-a", "fixture-b", "fixture-c",
                                   "fixture-d", "fixture-e"])
        self.assertEqual(selected, ["fixture-c"])
        self.assertEqual(result["extractor"]["source_id"], "fixture-c")
        self.assertEqual(store.load()[1]["migration"], state["migration"])

    def test_changed_snapshot_is_eligible_after_prior_extraction_completed(self):
        row = source("changed")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.snapshot["context"]["sources"] = {"changed": row}
        store = CountingStore()
        old_content = "Previously extracted content."
        old_digest = hashlib.sha256(old_content.encode()).hexdigest()
        new_content = "Updated content that needs extraction."
        head, state = store.load()
        progress = knowledge_state.begin_extraction(state, "changed", old_digest)
        work = knowledge_state.register_extraction_work(
            state, "changed", old_digest, 0, len(old_content), "classify",
        )
        reservation = knowledge_state.reserve(state, work, {
            "kind": "extractor",
            "provider": "google-ai-studio-free-tier",
            "role": "classify",
            "model": "gemini-3.8-flash",
        }, Clock()())
        state["attempts"][reservation["reservation_id"]]["status"] = "FINISHED"
        progress.update(
            status="COMPLETE", stage="done", cursor=len(old_content),
            completed={
                "work_id": work,
                "reservation_id": reservation["reservation_id"],
                "chunk_end": len(old_content),
                "disposition": "NO_PROPOSAL",
            },
        )
        store.commit(head, state)
        selected = []

        def fetch(source_row, _):
            return {
                "complete": True,
                "normalized_content": new_content,
                "final_url": source_row["url"],
                "sha256": hashlib.sha256(new_content.encode()).hexdigest(),
            }

        with patch.object(
            knowledge_domains, "select_revalidation",
            return_value=[
                {"source_id": "changed", "priority": "DUE", "reason": "expired"},
            ],
        ), patch.object(
            knowledge_domains, "observe_source", return_value=[],
        ):
            knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": fetch,
                    "extract": lambda source_row, *_: selected.append(source_row["id"])
                    or {"status": "CONTINUE", "candidates": []},
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        self.assertEqual(selected, ["changed"])

    def test_ready_resume_source_can_win_eligible_extraction_pick(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        ready_source = copy.deepcopy(
            endpoint.snapshot["context"]["sources"][candidate["source_id"]],
        )
        ready_source.update(
            verification_state="UNVERIFIED",
            content_sha256=None,
            inspected=None,
            expires=None,
            last_attempt_at=None,
        )
        endpoint.snapshot["sources"] = [ready_source]
        endpoint.snapshot["context"]["sources"][candidate["source_id"]] = ready_source
        other = source("aaa")
        endpoint.snapshot["sources"].append(other)
        endpoint.snapshot["context"]["sources"][other["id"]] = other
        selected = []
        content = "Synthetic extraction source."

        def fetch(row, _):
            return {
                "complete": True,
                "normalized_content": content,
                "final_url": row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: selected.append(row["id"])
                    or {"status": "CONTINUE", "candidates": []},
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        self.assertEqual(candidate["source_id"], "codex-harness")
        self.assertEqual(selected, ["codex-harness"])

    def test_curator_fence_outcomes_never_trigger_retry_or_replay(self):
        for scenario, expected_calls, reason in (
            ("denied", 0, "live_control_changed_before_inference"),
            ("post_read", 1, "inference_reconcile_required"),
            ("transition", 1, "inference_reconcile_required"),
            ("reconciled", 1, "inference_reconciled_without_result"),
        ):
            with self.subTest(scenario=scenario):
                candidate = make_candidate()
                candidate["state"] = "VALIDATED"
                state = empty_state()
                state["candidates"][candidate["candidate_id"]] = candidate
                store = CountingStore(state)
                endpoint = ReceiptPipelineEndpoint()
                provider = StaticCuratorProvider(endpoint)
                provider.responses = ["{}", "{}"]
                context = make_context(candidate)
                authority = pipeline_authority(endpoint)
                original = endpoint.control
                interrupted = False

                def read_control():
                    nonlocal interrupted
                    if scenario == "denied":
                        return control_snapshot(authority="stopped", mode="manual")
                    if provider.calls and scenario == "post_read" and not interrupted:
                        interrupted = True
                        raise ValueError("fixture control read failed")
                    if provider.calls and scenario in {"transition", "reconciled"}:
                        return control_snapshot(epoch=8)
                    return original

                endpoint.read_master_control = read_control
                if scenario == "reconciled":
                    endpoint.reconcile_effect = lambda _: {"status": "RECONCILED"}
                fenced = knowledge_pipeline._FencedProvider(provider, endpoint, 7, endpoint.runtime)
                with patch("knowledge_curator.time.sleep"):
                    outcome = knowledge_curator.curate(
                        candidate, context, store, fenced, None, AdvancingFixtureClock(), authority,
                    )
                self.assertEqual(outcome["reason"], reason)
                self.assertEqual(outcome["state"], "RECOVERABLE")
                self.assertEqual(provider.calls, expected_calls)
                self.assertEqual(store.commit_calls, 1)
                durable = store.load()[1]
                self.assertEqual(len(durable["attempts"]), 1)
                self.assertEqual(next(iter(durable["attempts"].values()))["status"], "RESERVED")
                self.assertEqual(durable["candidates"][candidate["candidate_id"]]["attempts"]["recovery"], 0)
                self.assertFalse(outcome.get("authenticated"))
                self.assertEqual(endpoint.comments, {})
                endpoint.read_master_control = lambda: original
                with patch("knowledge_curator.time.sleep"):
                    resumed = knowledge_curator.curate(
                        outcome["candidate"], context, store, fenced, None,
                        AdvancingFixtureClock(), {**authority, "run_id": 103, "job_id": 104},
                    )
                self.assertEqual(resumed["reason"], "inference_reservation_unresolved")
                self.assertEqual(provider.calls, expected_calls)
                self.assertEqual(store.load()[1], durable)
                self.assertEqual(store.commit_calls, 1)

    def test_curator_fenced_ordinary_failure_keeps_bounded_retry(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = candidate
        store = CountingStore(state)
        endpoint = ReceiptPipelineEndpoint()
        provider = StaticCuratorProvider(endpoint)
        provider.responses = ["not-json", "not-json"]
        fenced = knowledge_pipeline._FencedProvider(provider, endpoint, 7, endpoint.runtime)
        with patch("knowledge_curator.time.sleep"):
            outcome = knowledge_curator.curate(
                candidate, make_context(candidate), store, fenced, None,
                AdvancingFixtureClock(), pipeline_authority(endpoint),
            )
        self.assertEqual(outcome["reason"], "technical_recovery_exhausted")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(len(store.load()[1]["attempts"]), 2)
        self.assertEqual(store.load()[1]["candidates"][candidate["candidate_id"]]["attempts"]["recovery"], 1)

    def test_real_curator_transport_uses_pipeline_fence_not_legacy_guard(self):
        endpoint = PipelineEndpoint()
        route = {"provider": "groq", "model": "openai/gpt-oss-120b", "max_tokens": 1024}
        provider = knowledge_curator.CuratorProvider(
            [route], {"groq": "synthetic-key"}, endpoint,
        )
        response = {"model": route["model"], "choices": [{
            "finish_reason": "stop", "message": {"content": "fixture"},
        }]}
        with patch("advisory._prepare_http_json", return_value=lambda: response) as transport:
            with self.assertRaisesRegex(ValueError, "pipeline_control_required"):
                provider.answer_items(route, "fixture")
            transport.assert_not_called()
            fenced = knowledge_pipeline._FencedProvider(provider, endpoint, 7, endpoint.runtime)
            self.assertEqual(fenced.answer_items(route, "fixture"), "fixture")
            self.assertEqual(transport.call_count, 1)
            endpoint.control = control_snapshot(authority="stopped", mode="manual")
            with self.assertRaisesRegex(ValueError, "live_control_changed_before_inference"):
                fenced.answer_items(route, "fixture")
            self.assertEqual(transport.call_count, 1)

    def test_confirmed_provider_http_error_is_consumed_after_successful_fence(self):
        from io import BytesIO

        response_stream = BytesIO(b"not found")
        candidate, store, endpoint, _, provider, http_error = provider_pipeline_fixture(
            self, status=404, reason="not found", response_body=response_stream,
        )
        with fenced_provider_http_error(provider, endpoint, http_error) as (fenced, transport):
            outcome = knowledge_curator.curate(
                candidate, make_context(candidate), store, fenced, None,
                AdvancingFixtureClock(), pipeline_authority(endpoint),
            )

        durable = store.load()[1]
        reservation = next(iter(durable["attempts"].values()))
        self.assertEqual(outcome["reason"], "curator_route_unavailable")
        self.assertEqual(reservation["status"], "CONSUMED")
        self.assertEqual(durable["budgets"]["curator"]["daily"], 1)
        self.assertEqual(durable["budgets"]["curator"]["monthly"], 1)
        self.assertEqual(durable["candidates"][candidate["candidate_id"]]["attempts"]["curation"], 2)
        self.assertFalse(outcome.get("authenticated"))
        self.assertEqual(endpoint.comments, {})
        self.assertEqual(transport.call_count, 1)
        self.assertTrue(response_stream.closed)

    def test_provider_http_error_with_failed_post_effect_fence_stays_reserved(self):
        candidate, store, endpoint, _, provider, http_error = provider_pipeline_fixture(self)
        original_read = endpoint.read_master_control
        reads = 0

        def interrupted_post_read():
            nonlocal reads
            reads += 1
            if reads == 2:
                raise ValueError("fixture control read unavailable")
            return original_read()

        endpoint.read_master_control = interrupted_post_read
        with fenced_provider_http_error(provider, endpoint, http_error) as (fenced, transport):
            outcome = knowledge_curator.curate(
                candidate, make_context(candidate), store, fenced, None,
                AdvancingFixtureClock(), pipeline_authority(endpoint),
            )

        durable = store.load()[1]
        reservation = next(iter(durable["attempts"].values()))
        self.assertEqual(outcome["reason"], "inference_reconcile_required")
        self.assertEqual(reservation["status"], "RESERVED")
        self.assertEqual(durable["budgets"]["curator"]["daily"], 1)
        self.assertEqual(durable["candidates"][candidate["candidate_id"]]["attempts"]["curation"], 2)
        self.assertFalse(outcome.get("authenticated"))
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(reads, 2)

    def test_control_http_error_does_not_suppress_or_consume_provider_route(self):
        from urllib.error import HTTPError

        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = candidate
        store = CountingStore(state)
        endpoint = ReceiptPipelineEndpoint()
        route = {"provider": "groq", "model": "openai/gpt-oss-120b", "max_tokens": 1024}
        provider = knowledge_curator.CuratorProvider(
            [route], {"groq": "synthetic-key"}, endpoint,
        )
        control_error = HTTPError(
            "https://api.github.invalid/control", 404, "not found", {}, None,
        )
        self.addCleanup(control_error.close)
        reads = 0

        def failed_control_read():
            nonlocal reads
            reads += 1
            raise control_error

        endpoint.read_master_control = failed_control_read
        with patch(
            "advisory._prepare_http_json",
            side_effect=AssertionError("control failure must not reach provider transport"),
        ) as transport, patch("knowledge_curator.time.sleep"):
            fenced = knowledge_pipeline._FencedProvider(
                provider, endpoint, 7, endpoint.runtime,
            )
            outcome = knowledge_curator.curate(
                candidate, make_context(candidate), store, fenced, None,
                AdvancingFixtureClock(), pipeline_authority(endpoint),
            )

        durable = store.load()[1]
        self.assertEqual(outcome["reason"], "live_control_changed_before_inference")
        self.assertEqual(reads, 1)
        self.assertEqual(transport.call_count, 0)
        self.assertEqual(provider.unavailable_routes, set())
        self.assertEqual(
            [row["status"] for row in durable["attempts"].values()],
            ["RESERVED"],
        )

    def test_receipt_endpoint_http_error_does_not_resolve_provider_reservation(self):
        from urllib.error import HTTPError

        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = candidate
        store = CountingStore(state)
        endpoint = ReceiptPipelineEndpoint()
        route = {"provider": "groq", "model": "openai/gpt-oss-120b", "max_tokens": 1024}
        provider = knowledge_curator.CuratorProvider(
            [route], {"groq": "synthetic-key"}, endpoint,
        )
        response = {
            "model": route["model"],
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({
                        "items": [{
                            "candidate_id": candidate["candidate_id"],
                            "revision_digest": revision_digest(candidate),
                            "verdict": "ADOPT",
                            "semantic_risk": "LOW",
                            "risk_reason": "Fixture risk.",
                            "reason": "Fixture reason.",
                            "revision_or_null": None,
                            "evidence_requests": [],
                        }],
                    }, separators=(",", ":")),
                },
            }],
        }
        receipt_error = HTTPError(
            "https://api.github.invalid/issues/comments", 500, "unavailable", {}, None,
        )
        self.addCleanup(receipt_error.close)
        with patch("advisory._prepare_http_json", return_value=lambda: response) as transport:
            with patch.object(
                endpoint, "create_comment",
                side_effect=receipt_error,
            ):
                fenced = knowledge_pipeline._FencedProvider(
                    provider, endpoint, 7, endpoint.runtime,
                )
                outcome = knowledge_curator.curate(
                    candidate, make_context(candidate), store, fenced, None,
                    AdvancingFixtureClock(), pipeline_authority(endpoint),
                )

        durable = store.load()[1]
        reservation = next(iter(durable["attempts"].values()))
        self.assertEqual(outcome["reason"], "receipt_attestation_pending")
        self.assertEqual(reservation["status"], "RESERVED")
        self.assertEqual(transport.call_count, 1)
        self.assertFalse(outcome.get("authenticated"))
        self.assertEqual(endpoint.comments, {})

    def test_provider_status_responses_preserve_route_and_retry_contracts(self):
        from urllib.error import HTTPError

        for status, expected_calls, expected_reason, expected_budget in (
            (404, 1, "curator_route_unavailable", 1),
            (410, 1, "curator_route_unavailable", 1),
            (429, 2, "technical_recovery_exhausted", 2),
            (503, 2, "technical_recovery_exhausted", 2),
        ):
            with self.subTest(status=status):
                candidate = make_candidate()
                candidate["state"] = "VALIDATED"
                state = empty_state()
                state["candidates"][candidate["candidate_id"]] = candidate
                store = CountingStore(state)
                endpoint = ReceiptPipelineEndpoint()
                route = {
                    "provider": "groq", "model": "openai/gpt-oss-120b",
                    "max_tokens": 1024,
                }
                provider = knowledge_curator.CuratorProvider(
                    [route], {"groq": "synthetic-key"}, endpoint,
                )
                errors = [
                    HTTPError(
                        "https://provider.invalid/chat/completions",
                        status,
                        "synthetic response",
                        {},
                        None,
                    )
                    for _ in range(expected_calls)
                ]
                for error in errors:
                    self.addCleanup(error.close)

                def fail_with_next_response(*_args, **_kwargs):
                    error = errors.pop(0)

                    def exchange():
                        raise error

                    return exchange

                with patch(
                    "advisory._prepare_http_json",
                    side_effect=fail_with_next_response,
                ) as transport, patch("knowledge_curator.time.sleep"):
                    fenced = knowledge_pipeline._FencedProvider(
                        provider, endpoint, 7, endpoint.runtime,
                    )
                    outcome = knowledge_curator.curate(
                        candidate, make_context(candidate), store, fenced, None,
                        AdvancingFixtureClock(), pipeline_authority(endpoint),
                    )

                durable = store.load()[1]
                reservations = list(durable["attempts"].values())
                self.assertEqual(outcome["reason"], expected_reason)
                self.assertEqual(transport.call_count, expected_calls)
                self.assertEqual(len(reservations), expected_calls)
                self.assertTrue(all(row["status"] == "CONSUMED" for row in reservations))
                self.assertEqual(durable["budgets"]["curator"]["daily"], expected_budget)
                self.assertEqual(durable["budgets"]["curator"]["monthly"], expected_budget)
                self.assertEqual(
                    durable["candidates"][candidate["candidate_id"]]["attempts"]["curation"],
                    1 + expected_calls,
                )
                self.assertEqual(
                    durable["candidates"][candidate["candidate_id"]]["attempts"]["recovery"],
                    expected_calls - 1,
                )
                self.assertFalse(outcome.get("authenticated"))
                self.assertEqual(endpoint.comments, {})

    def test_confirmed_http_error_allows_later_new_reservation_on_another_route(self):
        from urllib.error import HTTPError

        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = candidate
        store = CountingStore(state)
        endpoint = ReceiptPipelineEndpoint()
        route = {"provider": "groq", "model": "openai/gpt-oss-120b", "max_tokens": 1024}
        alternate = {
            "provider": "nvidia",
            "model": "fixture/alternate",
            "max_tokens": 1024,
        }
        provider = knowledge_curator.CuratorProvider(
            [route], {"groq": "synthetic-key", "nvidia": "synthetic-key"}, endpoint,
        )
        http_error = HTTPError(
            "https://provider.invalid/chat/completions", 404, "not found", {}, None,
        )
        self.addCleanup(http_error.close)
        decision = {
            "candidate_id": candidate["candidate_id"],
            "revision_digest": revision_digest(candidate),
            "verdict": "ADOPT",
            "semantic_risk": "LOW",
            "risk_reason": "Fixture risk.",
            "reason": "Fixture reason.",
            "revision_or_null": None,
            "evidence_requests": [],
        }
        response = {
            "model": alternate["model"],
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps({"items": [decision]}, separators=(",", ":"))},
            }],
        }
        prepared = 0
        clock = AdvancingFixtureClock()

        def prepare_exchange(*_args, **_kwargs):
            nonlocal prepared
            prepared += 1
            if prepared == 1:
                def first_exchange():
                    raise http_error

                return first_exchange
            return lambda: response

        with patch(
            "advisory._prepare_http_json",
            side_effect=prepare_exchange,
        ) as transport, patch("knowledge_curator.time.sleep"):
            fenced = knowledge_pipeline._FencedProvider(
                provider, endpoint, 7, endpoint.runtime,
            )
            first = knowledge_curator.curate(
                candidate, make_context(candidate), store, fenced, None,
                clock, pipeline_authority(endpoint),
            )
            after_first = copy.deepcopy(store.load()[1])
            repeated = knowledge_curator.curate(
                first["candidate"], make_context(candidate), store, fenced, None,
                clock, pipeline_authority(endpoint),
            )
            self.assertEqual(repeated["reason"], "curator_routes_unavailable")
            self.assertEqual(store.load()[1], after_first)
            provider.routes.append(alternate)
            second_authority = {
                **pipeline_authority(endpoint), "run_id": 103, "job_id": 104,
            }
            second = knowledge_curator.curate(
                first["candidate"], make_context(candidate), store, fenced, None,
                clock, second_authority,
            )

        durable = store.load()[1]
        reservations = sorted(
            durable["attempts"].values(), key=lambda row: row["reserved_at"],
        )
        self.assertEqual(first["reason"], "curator_route_unavailable")
        self.assertEqual(first["state"], "RECOVERABLE")
        self.assertEqual(second["reason"], "attestation_pending")
        self.assertEqual(second["receipt"]["provider"], "nvidia")
        self.assertEqual([row["status"] for row in reservations], ["CONSUMED", "RESERVED"])
        self.assertEqual([row["provider"] for row in reservations], ["groq", "nvidia"])
        self.assertEqual(durable["budgets"]["curator"]["daily"], 2)
        self.assertEqual(durable["budgets"]["curator"]["monthly"], 2)
        self.assertEqual(
            durable["candidates"][candidate["candidate_id"]]["attempts"]["curation"], 3,
        )
        self.assertFalse(second.get("authenticated"))
        self.assertEqual(transport.call_count, 2)

    def test_provider_transport_uncertainty_keeps_each_reserved_attempt(self):
        from urllib.error import URLError

        for first_error in (
            TimeoutError("synthetic timeout"),
            URLError(ConnectionResetError("synthetic disconnect")),
        ):
            with self.subTest(error=type(first_error).__name__):
                candidate = make_candidate()
                candidate["state"] = "VALIDATED"
                state = empty_state()
                state["candidates"][candidate["candidate_id"]] = candidate
                store = CountingStore(state)
                endpoint = ReceiptPipelineEndpoint()
                route = {
                    "provider": "groq", "model": "openai/gpt-oss-120b",
                    "max_tokens": 1024,
                }
                provider = knowledge_curator.CuratorProvider(
                    [route], {"groq": "synthetic-key"}, endpoint,
                )
                errors = [first_error, TimeoutError("synthetic second timeout")]

                def fail_with_next_error(*_args, **_kwargs):
                    error = errors.pop(0)

                    def exchange():
                        raise error

                    return exchange

                with patch(
                    "advisory._prepare_http_json",
                    side_effect=fail_with_next_error,
                ) as transport, patch("knowledge_curator.time.sleep"):
                    fenced = knowledge_pipeline._FencedProvider(
                        provider, endpoint, 7, endpoint.runtime,
                    )
                    outcome = knowledge_curator.curate(
                        candidate, make_context(candidate), store, fenced, None,
                        AdvancingFixtureClock(), pipeline_authority(endpoint),
                    )

                durable = store.load()[1]
                self.assertEqual(outcome["reason"], "technical_recovery_exhausted")
                self.assertEqual(transport.call_count, 2)
                self.assertEqual(
                    [row["status"] for row in durable["attempts"].values()],
                    ["RESERVED", "RESERVED"],
                )
                self.assertEqual(durable["budgets"]["curator"]["daily"], 2)
                self.assertEqual(durable["budgets"]["curator"]["monthly"], 2)
                self.assertFalse(outcome.get("authenticated"))

    def test_provider_response_settlement_commit_failure_does_not_retry(self):
        class FailingSettlementStore(CountingStore):
            def commit(self, expected_head, next_state):
                if self.commit_calls == 1:
                    self.commit_calls += 1
                    raise OSError("synthetic settlement write failure")
                return super().commit(expected_head, next_state)

        candidate, store, endpoint, _, provider, http_error = provider_pipeline_fixture(
            self, store_type=FailingSettlementStore,
        )
        with fenced_provider_http_error(provider, endpoint, http_error) as (fenced, transport):
            with self.assertRaisesRegex(OSError, "synthetic settlement write failure"):
                curate_with_fixture_provider(candidate, store, fenced, endpoint)

        durable = store.load()[1]
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(len(durable["attempts"]), 1)
        self.assertEqual(next(iter(durable["attempts"].values()))["status"], "RESERVED")
        self.assertEqual(durable["budgets"]["curator"]["daily"], 1)
        self.assertEqual(durable["budgets"]["curator"]["monthly"], 1)

    def test_http_error_during_provider_request_preparation_is_not_a_response(self):
        candidate, store, endpoint, _, provider, setup_error = provider_pipeline_fixture(
            self, status=404, reason="synthetic setup error",
        )
        prepared = 0

        def fail_during_setup(*_args, **_kwargs):
            nonlocal prepared
            prepared += 1
            if prepared == 1:
                raise setup_error

            def exchange():
                raise TimeoutError("synthetic response uncertainty")

            return exchange

        with patch(
            "advisory._prepare_http_json",
            side_effect=fail_during_setup,
        ) as transport, patch("knowledge_curator.time.sleep"):
            fenced = knowledge_pipeline._FencedProvider(
                provider, endpoint, 7, endpoint.runtime,
            )
            outcome = knowledge_curator.curate(
                candidate, make_context(candidate), store, fenced, None,
                AdvancingFixtureClock(), pipeline_authority(endpoint),
            )

        durable = store.load()[1]
        self.assertEqual(outcome["reason"], "technical_recovery_exhausted")
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(provider.unavailable_routes, set())
        self.assertEqual(
            [row["status"] for row in durable["attempts"].values()],
            ["RESERVED", "RESERVED"],
        )
        self.assertEqual(durable["budgets"]["curator"]["daily"], 2)
        self.assertEqual(durable["budgets"]["curator"]["monthly"], 2)

    def test_provider_response_settlement_cas_conflict_does_not_retry(self):
        class ConflictingSettlementStore(CountingStore):
            def commit(self, expected_head, next_state):
                if self.commit_calls == 1:
                    self.commit_calls += 1
                    current_head, current = super().load()
                    super().commit(current_head, current)
                return super().commit(expected_head, next_state)

        candidate, store, endpoint, _, provider, http_error = provider_pipeline_fixture(
            self, store_type=ConflictingSettlementStore,
        )
        with fenced_provider_http_error(provider, endpoint, http_error) as (fenced, transport):
            with self.assertRaisesRegex(ValueError, "state_head_changed"):
                curate_with_fixture_provider(candidate, store, fenced, endpoint)

        durable = store.load()[1]
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(len(durable["attempts"]), 1)
        self.assertEqual(next(iter(durable["attempts"].values()))["status"], "RESERVED")
        self.assertEqual(durable["budgets"]["curator"]["daily"], 1)
        self.assertEqual(durable["budgets"]["curator"]["monthly"], 1)

    def test_curate_stage_missing_candidate_context_does_not_invoke_provider(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = candidate
        result = knowledge_pipeline.run(
            "assisted", CountingStore(state),
            {"curate": lambda *_: self.fail("missing binding reached curator")},
            PipelineEndpoint(), Clock(), stage="curate",
        )
        self.assertEqual(result["curator_holds"], [{
            "candidate_id": candidate["candidate_id"],
            "reason": "candidate_context_unavailable",
        }])

    def test_suspended_candidate_source_holds_without_invoking_curator_in_each_stage(self):
        cases = (
            ("all", "VALIDATED", "PRACTICE_ADD"),
            ("curate", "VALIDATED", "PRACTICE_ADD"),
            ("all", "CURATED", "PRACTICE_ADD"),
            ("all", "READY", "PRACTICE_ADD"),
            ("all", "VALIDATED", "SOURCE_REGISTER"),
            ("curate", "CURATED", "PRACTICE_ADD"),
            ("curate", "READY", "PRACTICE_ADD"),
            ("curate", "VALIDATED", "SOURCE_REGISTER"),
        )
        for stage, state_name, candidate_type in cases:
            with self.subTest(
                stage=stage, state=state_name, candidate_type=candidate_type,
            ):
                candidate = make_candidate()
                candidate["state"] = state_name
                candidate["type"] = candidate_type
                candidate_context = make_context(candidate)
                endpoint = PipelineEndpoint()
                endpoint.snapshot["context"].update(copy.deepcopy(candidate_context))
                endpoint.snapshot["context"]["sources"][candidate["source_id"]][
                    "monitoring"
                ] = {
                    "status": "suspended",
                    "reason": "fixture suspension",
                    "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
                }
                endpoint.snapshot["context"]["candidate_contexts"] = {
                    candidate["candidate_id"]: copy.deepcopy(candidate_context),
                }
                store = CountingStore()
                head, state = store.load()
                state["candidates"][candidate["candidate_id"]] = candidate
                store.commit(head, state)
                curator_calls = []

                result = knowledge_pipeline.run(
                    "assisted",
                    store,
                    {
                        "curate": lambda *args: curator_calls.append(
                            args[0]["candidate_id"],
                        ),
                    },
                    endpoint,
                    Clock(),
                    stage=stage,
                )

                self.assertEqual(curator_calls, [])
                self.assertIn(candidate["candidate_id"], result["held_candidate_ids"])
                self.assertNotIn(candidate["candidate_id"], result["ready_candidate_ids"])
                _, final_state = store.load()
                self.assertEqual(
                    final_state["candidates"][candidate["candidate_id"]]["state"],
                    state_name,
                )

    def test_suspended_source_discovery_is_held_before_curator(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        candidate_context = make_context(candidate)
        endpoint = PipelineEndpoint()
        endpoint.snapshot["context"].update(copy.deepcopy(candidate_context))
        endpoint.snapshot["context"]["sources"][candidate["source_id"]][
            "monitoring"
        ] = {
            "status": "suspended",
            "reason": "fixture suspension",
            "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
        }
        endpoint.snapshot["context"]["candidate_contexts"] = {
            candidate["candidate_id"]: copy.deepcopy(candidate_context),
        }
        curator_calls = []

        result = knowledge_pipeline.run(
            "assisted",
            CountingStore(),
            {
                "discover_candidates": lambda *_args, **_kwargs: [candidate],
                "curate": lambda *args: curator_calls.append(
                    args[0]["candidate_id"],
                ),
            },
            endpoint,
            Clock(),
            stage="all",
        )

        self.assertEqual(curator_calls, [])
        self.assertIn(candidate["candidate_id"], result["held_candidate_ids"])
        self.assertNotIn(candidate["candidate_id"], result["ready_candidate_ids"])

    def test_saved_extractor_candidate_rebuilds_context_when_extractor_disabled(self):
        candidate = make_candidate()
        candidate["state"] = "EXTRACTED"
        candidate["provenance"]["origin"] = "gemini-extractor"
        context = make_context(candidate)
        row = copy.deepcopy(context["sources"][candidate["source_id"]])
        row.update(verification_state="ACTIVE", content_sha256=candidate["source_sha256"],
                   expires="2027-03-01", last_attempt_at="2026-12-05T01:00:00Z")
        endpoint = PipelineEndpoint(sources=[row])
        endpoint.snapshot["context"].update(context)
        endpoint.snapshot["context"]["sources"][candidate["source_id"]] = row
        endpoint.snapshot["context"]["source_snapshots"] = {}
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        store = CountingStore()
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = candidate
        store.commit(head, state)
        original_snapshot = make_context(candidate)["source_snapshots"][candidate["source_id"]]
        calls = []
        with patch.object(knowledge_domains, "observe_source", return_value=[]):
            knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": lambda *_: calls.append("fetch") or copy.deepcopy(original_snapshot)},
                endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(calls, ["fetch"])
        binding = endpoint.snapshot["context"]["candidate_contexts"][candidate["candidate_id"]]
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(candidate, binding, endpoint.snapshot["context"]))
    def _run_autonomous_flow(self, *, mode="autonomous", endpoint_setup=None,
                             runtime_budget=None, curator_result=None,
                             additional_candidates=None,
                             prior_attempt_status=None):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        candidate_context = make_context(candidate)
        candidate_context["candidate_contexts"] = {
            candidate["candidate_id"]: copy.deepcopy(candidate_context),
        }
        additional_candidates = additional_candidates or []
        for extra in additional_candidates:
            candidate_context["candidate_contexts"][
                extra["candidate_id"]
            ] = make_context(extra)
        candidate_context["receipts"] = {}
        store = CountingStore()
        if prior_attempt_status is not None:
            candidate["attempts"]["curation"] = 1
            head, state = store.load()
            state["candidates"][candidate["candidate_id"]] = copy.deepcopy(
                candidate,
            )
            state["attempts"]["a" * 64] = {
                "reservation_id": "a" * 64,
                "candidate_id": candidate["candidate_id"],
                "kind": "curator",
                "provider": "fixture",
                "model": "fixture-model",
                "purpose": "decision",
                "role": "classify",
                "reserved_at": "2026-12-05T00:00:00Z",
                "status": prior_attempt_status,
            }
            store.commit(head, state)
        endpoint = BatchPipelineEndpoint(candidate_context, store)
        endpoint.control = control_snapshot(mode=mode)
        endpoint.runtime["pipeline_mode"] = mode
        endpoint.runtime_budget = runtime_budget
        if endpoint_setup is not None:
            endpoint_setup(endpoint)
        receipt = make_curator_result(candidate, candidate_context)
        receipt["candidate"]["state"] = "CURATED"
        with patch(
            "knowledge_batch.authenticate_receipt",
            side_effect=lambda _pointer, bound_candidate, *_args: copy.deepcopy(
                receipt["decision"]
            ) if bound_candidate["candidate_id"] == candidate["candidate_id"]
            else self.fail("unexpected receipt candidate"),
        ), patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            result = knowledge_pipeline.run(
                mode,
                store,
                {
                    "discover_candidates": lambda *_, **__: [
                        candidate, *additional_candidates,
                    ],
                    "curate": lambda *_args: copy.deepcopy(
                        receipt if curator_result is None else curator_result,
                    ),
                },
                endpoint,
                Clock(),
            )
        return result, store, endpoint

    def test_time_budget_source_deferral_excludes_processed_sources(self):
        due = [
            {"source_id": "processed"},
            {"source_id": "current"},
            {"source_id": "later"},
            {"source_id": "later"},
        ]
        result = {}
        identities = set()

        knowledge_pipeline._record_time_budget_source_deferral(
            result, due, 1, identities,
        )

        self.assertEqual(
            result["time_budget_deferred_source_ids"],
            ["current", "later"],
        )
        self.assertEqual(result["time_budget_deferred_source_count"], 2)

        knowledge_pipeline._record_time_budget_source_deferral(
            result, due, 0, identities,
        )
        self.assertEqual(
            result["time_budget_deferred_source_ids"],
            ["current", "later", "processed"],
        )
        self.assertEqual(result["time_budget_deferred_source_count"], 3)

    def test_stage_all_deferred_candidate_ids_use_unprocessed_work_suffix(self):
        work = [
            {"candidate_id": "processed"},
            {"candidate_id": "current"},
            {"candidate_id": "later"},
        ]

        deferred = knowledge_pipeline._unprocessed_candidate_ids(work, 1)

        self.assertEqual(deferred, ["current", "later"])

    def test_time_budget_deferred_count_is_independent_of_display_cap(self):
        result = {}
        first_batch = [f"candidate-{index:03}" for index in range(102)]

        knowledge_pipeline._record_time_budget_deferral(result, first_batch)
        knowledge_pipeline._record_time_budget_deferral(
            result, ["candidate-102"],
        )

        self.assertEqual(result["time_budget_deferred_count"], 103)
        self.assertEqual(
            len(result["time_budget_deferred_candidate_ids"]),
            knowledge_pipeline.MAX_TIME_BUDGET_DEFERRED_IDENTITIES,
        )

    def test_deferred_maintenance_observation_candidates_are_persisted(self):
        semantic = make_candidate()
        context = shared_pipeline_context(make_context(semantic))
        source_row = context["sources"][semantic["source_id"]]
        items = knowledge_domains.observe_source(
            source_row,
            {"status": "UNAVAILABLE", "error": "fixture_unavailable"},
            context,
            "2026-12-05",
        )
        deferred = next(
            row for row in items
            if row["candidate"]["type"] == "SOURCE_UPDATE"
        )
        store = CountingStore()

        knowledge_pipeline._persist_deferred_maintenance_candidates(
            store, items, items.index(deferred),
        )

        _, saved = store.load()
        self.assertEqual(
            saved["candidates"][deferred["candidate"]["candidate_id"]],
            deferred["candidate"],
        )

    def test_quota_unknown_preserves_known_state_when_extractor_was_not_called(self):
        self.assertFalse(
            knowledge_pipeline._quota_unknown_after_extraction(
                None, False, extractor_invoked=False,
            ),
        )
        self.assertTrue(
            knowledge_pipeline._quota_unknown_after_extraction(
                None, True, extractor_invoked=False,
            ),
        )
        self.assertTrue(
            knowledge_pipeline._quota_unknown_after_extraction(
                None, False, extractor_invoked=True,
            ),
        )

    def test_time_budget_deferred_candidate_identity_is_preserved(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        deferred = {
            "candidate": copy.deepcopy(candidate),
            "state": "VALIDATED",
            "reason": "time_budget_deferred",
        }
        budget = knowledge_runtime_budget.RuntimeBudget(
            5400.0, monotonic=lambda: 5400.0,
        )

        result, store, _ = self._run_autonomous_flow(
            runtime_budget=budget, curator_result=deferred,
        )

        self.assertEqual(result["status"], "TIME_BUDGET_DEFERRED")
        self.assertNotIn(
            "_time_budget_deferred_candidate_id_set", result,
        )
        self.assertEqual(
            result["time_budget_deferred_candidate_ids"],
            [candidate["candidate_id"]],
        )
        _, state = store.load()
        self.assertEqual(state["batches"], {})

    def test_stage_all_persists_unprocessed_candidates_after_curator_deferral(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        deferred_candidate = copy.deepcopy(candidate)
        deferred_candidate["candidate_id"] = "b" * 64
        deferred = {
            "candidate": copy.deepcopy(candidate),
            "state": "VALIDATED",
            "reason": "time_budget_deferred",
        }

        result, store, _ = self._run_autonomous_flow(
            curator_result=deferred,
            additional_candidates=[deferred_candidate],
        )

        _, state = store.load()
        self.assertEqual(result["status"], "TIME_BUDGET_DEFERRED")
        self.assertIn(
            deferred_candidate["candidate_id"], state["candidates"],
        )

    def test_prior_curator_attempt_budget_deferral_persists_unprocessed_candidates(self):
        for status in ("RESERVED", "CONSUMED"):
            with self.subTest(status=status):
                candidate = make_candidate()
                candidate["state"] = "VALIDATED"
                deferred_candidate = copy.deepcopy(candidate)
                deferred_candidate["candidate_id"] = "c" * 64
                budget = knowledge_runtime_budget.RuntimeBudget(
                    5400.0, monotonic=lambda: 5400.0,
                )

                result, store, endpoint = self._run_autonomous_flow(
                    runtime_budget=budget,
                    additional_candidates=[deferred_candidate],
                    prior_attempt_status=status,
                )

                _, state = store.load()
                self.assertEqual(result["status"], "TIME_BUDGET_DEFERRED")
                self.assertIn(
                    deferred_candidate["candidate_id"], state["candidates"],
                )
                endpoint.runtime_budget = None
                curated_ids = []
                knowledge_pipeline.run(
                    "autonomous",
                    store,
                    {
                        "discover_candidates": lambda *_, **__: [],
                        "curate": lambda value, *_: curated_ids.append(
                            value["candidate_id"],
                        ) or {"state": "WAIT_QUOTA"},
                    },
                    endpoint,
                    Clock(),
                )
                self.assertIn(
                    deferred_candidate["candidate_id"], curated_ids,
                )

    def test_validated_maintenance_candidate_is_reobserved_on_next_run(self):
        candidate, observation, store, endpoint = (
            saved_pending_maintenance_fixture()
        )
        endpoint.snapshot["sources"] = [
            endpoint.context["sources"][candidate["source_id"]],
        ]
        candidate["state"] = "VALIDATED"
        head, state = store.load()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        store.commit(head, state)
        maintained = []

        def maintain(value, observed, context, *args):
            maintained.append(value["candidate_id"])
            return publish_maintenance(
                endpoint, value, observed, context, args[-1],
            )

        with patch(
            "knowledge_domains.observe_source",
            return_value=[{
                "candidate": copy.deepcopy(candidate),
                "observation": copy.deepcopy(observation),
            }],
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": lambda *_: {
                        "status": "UNAVAILABLE",
                        "error": "fixture_unavailable",
                    },
                    "discover_candidates": lambda *_, **__: [],
                    "maintain": maintain,
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        self.assertEqual(maintained, [candidate["candidate_id"]], result)
        _, state = store.load()
        self.assertEqual(
            state["candidates"][candidate["candidate_id"]]["state"],
            "RECOVERABLE",
        )

    def test_time_budget_operation_status_waits_for_next_schedule(self):
        observation = knowledge_pipeline.operation_status({
            "status": "TIME_BUDGET_DEFERRED",
            "time_budget_deferred_count": 2,
        })

        self.assertEqual(observation["classification"], "TIME_BUDGET_DEFERRED")
        self.assertEqual(observation["action"], "WAIT_NEXT_SCHEDULE")
        self.assertFalse(observation["owner_required"])

    def test_batch_effects_do_not_start_without_finalization_reserve(self):
        budget = knowledge_runtime_budget.RuntimeBudget(
            5400.0, monotonic=lambda: 4300.0,
        )

        result, store, endpoint = self._run_autonomous_flow(
            runtime_budget=budget,
        )

        self.assertEqual(result["status"], "TIME_BUDGET_DEFERRED")
        self.assertEqual(endpoint.created, {})
        _, state = store.load()
        self.assertEqual(state["batches"], {})
        self.assertEqual(result["time_budget_deferred_count"], 1)

    def test_unset_manual_zero_inference_and_state_writes(self):
        endpoint = PipelineEndpoint(
            authority="stopped", mode="manual", runtime_mode="manual",
        )
        store = CountingStore()
        calls = []
        providers = {
            "discover_candidates": lambda *_, **__: calls.append("discover") or [],
            "fetch_source": lambda *_: calls.append("fetch"),
            "curate": lambda *_: calls.append("curate"),
        }

        result = knowledge_pipeline.run(
            "manual", store, providers, endpoint, Clock(),
        )

        self.assertEqual(result["status"], "DISABLED")
        self.assertEqual(calls, [])
        self.assertEqual(store.commit_calls, 0)
        self.assertEqual(endpoint.snapshot_calls, 0)

    def test_maintenance_stage_persists_discovered_candidate_without_curation(self):
        endpoint = PipelineEndpoint()
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        store = CountingStore()
        calls = []
        providers = {
            "discover_candidates": lambda *_, **__: [copy.deepcopy(candidate)],
            "curate": lambda *_: calls.append("curate"),
        }

        result = knowledge_pipeline.run(
            "assisted", store, providers, endpoint, Clock(), stage="maintenance",
        )

        _, state = store.load()
        self.assertEqual(result["status"], "MAINTENANCE_STAGED")
        self.assertEqual(
            state["candidates"][candidate["candidate_id"]]["state"], "VALIDATED",
        )
        self.assertEqual(calls, [])

    def test_maintenance_stage_exports_current_context_for_revalidated_candidate(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        source_row = source(candidate["source_id"])
        endpoint = PipelineEndpoint(sources=[source_row])
        endpoint.snapshot["context"]["sources"] = {
            candidate["source_id"]: copy.deepcopy(source_row),
        }
        live_snapshot = copy.deepcopy(endpoint.snapshot)
        live_snapshot["context"]["candidate_contexts"] = {
            candidate["candidate_id"]: {"stale": True},
        }
        endpoint.pipeline_snapshot = lambda: live_snapshot
        fetched_content = (
            "Require signed requests and reject unauthenticated access in each "
            "workflow. Use least-privilege credentials and preserve the "
            "established approval boundary."
        )
        store = CountingStore()

        with patch(
            "knowledge_domains.observe_source",
            return_value=[{
                "candidate": copy.deepcopy(candidate),
                "observation": {"operation_kind": "SEMANTIC"},
            }],
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": lambda *_: {
                        "status": "VERIFIED_CHANGED",
                        "normalized_content": fetched_content,
                        "sha256": candidate["source_sha256"],
                        "final_url": source_row["url"],
                        "complete": True,
                    },
                    "discover_candidates": lambda *_, **__: [],
                    "curate": lambda *_: self.fail(
                        "maintenance stage must not invoke curation",
                    ),
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        binding = live_snapshot["context"].get(
            "candidate_contexts", {},
        ).get(candidate["candidate_id"])
        self.assertEqual(result["status"], "MAINTENANCE_STAGED")
        self.assertIsInstance(binding, dict)
        self.assertEqual(binding["verified_evidence"], candidate["evidence"])
        self.assertEqual(binding["source_context"][0]["excerpt"], fetched_content)

    def test_maintenance_stage_caches_unverified_receipt_as_recoverable(self):
        endpoint = PipelineEndpoint(sources=[source("fixture-source")])
        store = CountingStore()

        def maintain(candidate, observation, context, *args):
            return publish_maintenance(
                endpoint, candidate, observation, context, args[-1],
            )

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=ValueError("receipt_run_unavailable"),
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [],
                    "fetch_source": lambda *_: {
                        "status": "UNAVAILABLE",
                        "error": "network_or_io_error",
                    },
                    "maintain": maintain,
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        _, state = store.load()
        pending = [
            candidate for candidate in state["candidates"].values()
            if candidate["state"] == "RECOVERABLE"
        ]
        self.assertEqual(len(pending), 1)
        self.assertEqual(
            result["attestation_pending_candidate_ids"],
            [pending[0]["candidate_id"]],
        )

    def test_pending_maintenance_candidate_is_not_sent_to_semantic_curator(self):
        semantic = make_candidate()
        context = shared_pipeline_context(make_context(semantic))
        source_row = context["sources"][semantic["source_id"]]
        entries = knowledge_domains.observe_source(
            source_row,
            {"status": "UNAVAILABLE", "error": "fixture_unavailable"},
            context,
            "2026-12-05",
        )
        candidate = next(
            row["candidate"] for row in entries
            if row["candidate"]["type"] == "SOURCE_UPDATE"
        )
        candidate["state"] = "RECOVERABLE"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        store = CountingStore(state)
        endpoint = ReceiptBatchPipelineEndpoint(context, store)
        calls = []

        result = knowledge_pipeline.run(
            "assisted",
            store,
            {
                "discover_candidates": lambda *_, **__: [],
                "curate": lambda *_: calls.append(candidate["candidate_id"]),
            },
            endpoint,
            Clock(),
            stage="curate",
        )

        self.assertEqual(calls, [])
        self.assertNotIn(candidate["candidate_id"], result["ready_candidate_ids"])
        self.assertIn(candidate["candidate_id"], result["held_candidate_ids"])

    def test_curation_stage_uses_staged_candidates_without_refetch_or_rediscovery(self):
        candidate = make_candidate()
        candidate["state"] = "DISCOVERED"
        context = pipeline_context()
        context["evidence_digest"] = hashlib.sha256(
            canonical(candidate["evidence"]),
        ).hexdigest()
        context["verified_evidence"] = copy.deepcopy(candidate["evidence"])
        context["candidate_contexts"] = {
            candidate["candidate_id"]: make_context(candidate),
        }
        endpoint = PipelineEndpoint()
        endpoint.snapshot["context"] = copy.deepcopy(context)
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        store = CountingStore(state)
        calls = []
        outcomes = []

        def curate(*args):
            calls.append("curate")
            outcome = knowledge_curator.curate(*args)
            outcomes.append(outcome)
            return outcome

        providers = {
            "discover_candidates": lambda *_, **__: calls.append("discover") or [],
            "fetch_source": lambda *_: calls.append("fetch"),
            "curate": curate,
        }

        result = knowledge_pipeline.run(
            "assisted", store, providers, endpoint, Clock(), stage="curate",
        )

        self.assertEqual(result["ready_candidate_ids"], [])
        self.assertEqual(result["held_candidate_ids"], [candidate["candidate_id"]])
        self.assertEqual(outcomes[0]["reason"], "candidate_not_validated")
        self.assertEqual(calls, ["curate"])

    def test_saved_candidate_advances_only_with_revision_bound_evidence(self):
        for saved_state in ("DISCOVERED", "EXTRACTED"):
            with self.subTest(state=saved_state):
                candidate = make_candidate()
                candidate["state"] = saved_state
                binding = make_context(candidate)
                item = candidate["evidence"][0]
                snapshot = binding["source_snapshots"][item["source_id"]]
                locator = item["locator"]
                binding["source_context"] = [{
                    "source_id": item["source_id"],
                    "source_sha256": item["source_sha256"],
                    "complete": True,
                    "url": snapshot["final_url"],
                    "excerpt": snapshot["normalized_content"][locator["start"]:locator["end"]][:2000],
                }]
                binding["candidate_revision_digest"] = revision_digest(candidate)
                context = pipeline_context()
                context["candidate_contexts"] = {candidate["candidate_id"]: binding}
                self.assertTrue(knowledge_pipeline._staged_evidence_matches(candidate, binding, context))
                corrupted = copy.deepcopy(binding)
                corrupted["candidate_revision_digest"] = "0" * 64
                self.assertFalse(knowledge_pipeline._staged_evidence_matches(candidate, corrupted, context))
                corrupted = copy.deepcopy(binding)
                corrupted["source_snapshots"][item["source_id"]]["normalized_content"] += "tampered"
                self.assertFalse(knowledge_pipeline._staged_evidence_matches(candidate, corrupted, context))
                corrupted = copy.deepcopy(binding)
                corrupted["master_sha"] = "a" * 40
                self.assertFalse(knowledge_pipeline._staged_evidence_matches(candidate, corrupted, context))
                state = empty_state()
                state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
                store = CountingStore(state)
                endpoint = ReceiptPipelineEndpoint()
                endpoint.snapshot["context"] = context
                provider = StaticCuratorProvider(endpoint)
                provider.routes = []
                outcomes = []

                def curate(*args):
                    result = knowledge_curator.curate(*args)
                    outcomes.append(result)
                    return result

                result = knowledge_pipeline.run(
                    "assisted", store, {"curate": curate, "curator_provider": provider},
                    endpoint, Clock(), stage="curate",
                )
                self.assertTrue(outcomes, result)
                self.assertNotEqual(outcomes[0].get("reason"), "candidate_not_validated")
                self.assertNotEqual(store.load()[1]["candidates"][candidate["candidate_id"]]["state"], saved_state)

    def test_staged_candidate_accepts_reobservation_only_when_content_matches(self):
        candidate = make_candidate()
        candidate["state"] = "DISCOVERED"
        reobserved = copy.deepcopy(candidate)
        reobserved["provenance"]["checked_at"] = "2026-12-05T00:00:00Z"
        binding = make_context(candidate)
        evidence = candidate["evidence"][0]
        snapshot = binding["source_snapshots"][evidence["source_id"]]
        locator = evidence["locator"]
        binding["source_context"] = [{
            "source_id": evidence["source_id"], "source_sha256": evidence["source_sha256"],
            "complete": True, "url": snapshot["final_url"],
            "excerpt": snapshot["normalized_content"][locator["start"]:locator["end"]][:2000],
        }]
        binding["candidate_revision_digest"] = revision_digest(reobserved)
        binding["candidate_reobservation_digest"] = knowledge_pipeline._reobservation_digest(reobserved)
        context = pipeline_context()
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(candidate, binding, context))
        changed = copy.deepcopy(candidate)
        changed["proposed"]["en"] = "Different proposed content"
        self.assertFalse(knowledge_pipeline._staged_evidence_matches(changed, binding, context))

    def test_discovery_candidate_context_survives_until_curation(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        endpoint = PipelineEndpoint()
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        candidate_context = make_context(candidate)
        seen = []

        def discover(snapshot, _today, *, resume_candidates=()):
            self.assertEqual(resume_candidates, [])
            snapshot["context"]["candidate_contexts"][
                candidate["candidate_id"]
            ] = copy.deepcopy(candidate_context)
            return [copy.deepcopy(candidate)]

        def curate(value, received_context, *_):
            seen.append(copy.deepcopy(received_context))
            return make_curator_result(value, received_context)

        with patch(
            "knowledge_pipeline._candidate_result", return_value=True,
        ), patch("knowledge_pipeline._prepare_and_publish"):
            knowledge_pipeline.run(
                "assisted",
                CountingStore(),
                {"discover_candidates": discover, "curate": curate},
                endpoint,
                Clock(),
            )

        self.assertEqual(len(seen), 1)
        self.assertEqual(
            seen[0]["evidence_digest"], candidate_context["evidence_digest"],
        )
        self.assertEqual(
            seen[0]["verified_evidence"], candidate["evidence"],
        )

    def test_revalidated_candidate_gets_current_verified_source_excerpt(self):
        source_row = source("codex-harness")
        candidate = make_candidate(source_id=source_row["id"])
        candidate["state"] = "VALIDATED"
        context = make_context(candidate)
        endpoint = PipelineEndpoint(sources=[source_row])
        seen = []

        def curate(value, received_context, *_):
            seen.append(copy.deepcopy(received_context))
            return make_curator_result(value, received_context)

        with (
            patch(
                "knowledge_domains.observe_source",
                return_value=[{
                    "candidate": copy.deepcopy(candidate),
                    "observation": {"operation_kind": "SEMANTIC"},
                }],
            ),
            patch("knowledge_pipeline._candidate_result", return_value=True),
            patch("knowledge_pipeline._prepare_and_publish"),
        ):
            knowledge_pipeline.run(
                "assisted",
                CountingStore(),
                {
                    "fetch_source": lambda *_: {
                        "status": "VERIFIED_CHANGED",
                        "normalized_content": context["source_snapshots"][
                            source_row["id"]
                        ]["normalized_content"],
                        "sha256": candidate["source_sha256"],
                        "final_url": source_row["url"],
                        "complete": True,
                    },
                    "curate": curate,
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["verified_evidence"], candidate["evidence"])
        self.assertEqual(
            seen[0]["source_context"][0]["excerpt"],
            context["source_snapshots"][source_row["id"]]["normalized_content"],
        )

    def test_missing_receipt_authority_denies_before_state_or_provider_access(self):
        endpoint = PipelineEndpoint()
        endpoint.receipt_authority = lambda: None

        class UnreadableStore:
            def load(self):
                self.fail("state must not be read without trusted receipt authority")

            def fail(self, message):
                raise AssertionError(message)

        calls = []
        providers = {
            "discover_candidates": lambda *_, **__: calls.append("discover") or [],
            "fetch_source": lambda *_: calls.append("fetch"),
            "curate": lambda *_: calls.append("curate"),
        }

        result = knowledge_pipeline.run(
            "assisted", UnreadableStore(), providers, endpoint, Clock(),
        )

        self.assertEqual(result["status"], "RECEIPT_AUTHORITY_UNAVAILABLE")
        self.assertEqual(calls, [])
        self.assertEqual(endpoint.snapshot_calls, 0)

    def test_incomplete_shared_context_denies_before_provider_effects(self):
        endpoint = PipelineEndpoint()
        endpoint.snapshot["context"].pop("practices")
        store = CountingStore()
        calls = []

        result = knowledge_pipeline.run(
            "assisted",
            store,
            {
                "discover_candidates": lambda *_, **__: calls.append("discover") or [],
                "fetch_source": lambda *_: calls.append("fetch"),
                "curate": lambda *_: calls.append("curate"),
            },
            endpoint,
            Clock(),
        )

        self.assertEqual(result["status"], "CONTEXT_STALE")
        self.assertEqual(calls, [])
        self.assertEqual(store.commit_calls, 0)

    def test_saved_batched_candidate_resumes_without_discovery_or_duplicate_pr(self):
        candidate = make_candidate()
        candidate["state"] = "CURATED"
        context = make_context(candidate)
        context["candidate_contexts"] = {
            candidate["candidate_id"]: copy.deepcopy(context),
        }
        receipt = make_curator_result(candidate, context)
        context["receipts"] = {candidate["candidate_id"]: copy.deepcopy(receipt)}
        plan = knowledge_batch._validate_plan(
            knowledge_batch.plan_batch([candidate], context),
        )

        stored_candidate = copy.deepcopy(candidate)
        stored_candidate["state"] = "BATCHED"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = stored_candidate
        state["batches"][plan["batch_id"]] = knowledge_batch._stored_batch(
            plan, "BATCHED",
        )
        store = CountingStore(state)
        endpoint = BatchPipelineEndpoint(context, store)
        branch = f"knowledge-batches/{plan['batch_id']}"
        prepared = {
            "batch_id": plan["batch_id"],
            "base": plan["base"],
            "branch": branch,
            "head": "b" * 40,
            "pr_number": 71,
            "expected_tree": plan["expected_tree"],
            "files": copy.deepcopy(plan["files"]),
        }
        endpoint.created[plan["batch_id"]] = copy.deepcopy(prepared)
        endpoint.current_batch_head = prepared["head"]
        create_calls = []
        original_create = endpoint.create_batch

        def count_create(*args):
            create_calls.append(args[0])
            return original_create(*args)

        endpoint.create_batch = count_create
        curate_calls = []

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: self.fail(
                        "saved batch recovery must not rediscover",
                    ),
                    "curate": lambda *_: curate_calls.append(candidate["candidate_id"])
                        or copy.deepcopy(receipt),
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(result["status"], "BATCH_PREPARED")
        self.assertEqual(result["batch_id"], plan["batch_id"])
        self.assertEqual(curate_calls, [candidate["candidate_id"]])
        self.assertEqual(create_calls, [])
        self.assertEqual(endpoint.created[plan["batch_id"]], prepared)

    def test_f002_t01_limit_omission_stays_curated_and_resumes_next_run(self):
        candidates, _contexts, _shared, store, endpoint, provider = \
            saved_semantic_fixture(("c" * 64, "d" * 64))
        original_digests = {
            candidate["candidate_id"]: revision_digest(candidate)
            for candidate in candidates
        }
        inference_calls = provider.calls
        actual_plan = knowledge_batch.plan_batch

        with patch.object(
            knowledge_batch, "plan_batch",
            side_effect=lambda ready, context: actual_plan(ready, context, limit=1),
        ):
            first = resume_saved_candidates(store, endpoint, provider)

        self.assertEqual(first["status"], "BATCH_PREPARED", first)
        first_id = first["batch_id"]
        _, first_state = store.load()
        first_batch_ids = {
            item["candidate_id"]
            for item in first_state["batches"][first_id]["items"]
        }
        self.assertEqual(len(first_batch_ids), 1)
        omitted_id = next(
            candidate["candidate_id"] for candidate in candidates
            if candidate["candidate_id"] not in first_batch_ids
        )
        self.assertEqual(first_state["candidates"][omitted_id]["state"], "CURATED")
        self.assertEqual(
            revision_digest(first_state["candidates"][omitted_id]),
            original_digests[omitted_id],
        )

        second = resume_saved_candidates(store, endpoint, provider)
        self.assertEqual(second["status"], "BATCH_PREPARED", second)
        self.assertNotEqual(second["batch_id"], first_id)
        _, second_state = store.load()
        resumed_items = {
            item["candidate_id"]
            for item in second_state["batches"][second["batch_id"]]["items"]
        }
        self.assertEqual(resumed_items, {omitted_id})
        self.assertEqual(
            {item["candidate_id"] for item in second_state["batches"][first_id]["items"]},
            first_batch_ids,
        )
        self.assertEqual(provider.calls, inference_calls)
        for ident, digest in original_digests.items():
            self.assertEqual(revision_digest(second_state["candidates"][ident]), digest)

    def test_f002_t02_pending_maintenance_recovers_after_run_without_reapply(self):
        candidate, observation, store, endpoint = saved_pending_maintenance_fixture()
        candidate_id = candidate["candidate_id"]
        calls = {"maintain": 0, "curate": 0}
        captured = []

        def prepare(ready, curated, context, *_args, expected_batch_id=None):
            self.assertIsNone(expected_batch_id)  # assisted path remains unchanged
            captured.append((
                copy.deepcopy(ready), copy.deepcopy(curated), copy.deepcopy(context),
            ))

        with patch.object(knowledge_pipeline, "_prepare_and_publish", side_effect=prepare):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [],
                    "fetch_source": lambda *_: self.fail(
                        "READY maintenance recovery must not refetch",
                    ),
                    "maintain": lambda *_: calls.__setitem__(
                        "maintain", calls["maintain"] + 1,
                    ),
                    "curate": lambda *_: calls.__setitem__(
                        "curate", calls["curate"] + 1,
                    ),
                },
                endpoint,
                Clock(),
            )

        self.assertIn(candidate_id, result["ready_candidate_ids"])
        self.assertEqual(calls, {"maintain": 0, "curate": 0})
        self.assertEqual(len(captured), 1)
        ready, curated, context = captured[0]
        self.assertEqual([item["candidate_id"] for item in ready], [candidate_id])
        self.assertEqual(ready[0]["state"], "READY")
        recovered = curated[candidate_id]
        self.assertEqual(recovered["decision"]["kind"], "MAINTENANCE")
        _, final_state = store.load()
        self.assertEqual(final_state["candidates"][candidate_id]["state"], "READY")
        self.assertEqual(
            context["maintenance_observations"][candidate_id], observation,
        )
        self.assertEqual(
            context["receipts"][candidate_id]["decision"]["kind"], "MAINTENANCE",
        )

    def test_successful_maintenance_step_waits_for_run_then_recovers_without_reissue(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        candidate_id = candidate["candidate_id"]
        run_id = next(iter(endpoint.runs))
        endpoint.runs[run_id]["status"] = "in_progress"
        providers = {
            "fetch_source": lambda *_: self.fail("pending receipt must not refetch"),
            "maintain": lambda *_: self.fail("pending receipt must not reissue"),
            "curate": lambda *_: self.fail("maintenance must not invoke curator"),
        }
        with patch.object(knowledge_pipeline, "_prepare_and_publish") as prepare:
            pending = knowledge_pipeline.run(
                "assisted", store, providers, endpoint, Clock(), stage="curate",
            )
            self.assertEqual(pending["maintenance_recovery"], [{
                "source_id": candidate["source_id"],
                "statuses": ["PENDING_ATTESTATION"],
            }])
            self.assertNotIn(candidate_id, pending["ready_candidate_ids"])
            self.assertIn(candidate_id, pending["held_candidate_ids"])
            self.assertEqual(store.load()[1]["candidates"][candidate_id]["state"],
                             "RECOVERABLE")
            self.assertFalse(prepare.called)
        endpoint.runs[run_id]["status"] = "completed"
        endpoint.runtime.update({"run_id": run_id + 1, "job_id": 999})
        with patch.object(knowledge_pipeline, "_prepare_and_publish") as prepare:
            recovered = knowledge_pipeline.run(
                "assisted", store, providers, endpoint, Clock(), stage="curate",
            )
            self.assertIn(candidate_id, recovered["ready_candidate_ids"])
            self.assertEqual(recovered["maintenance_recovery"][0]["statuses"],
                             ["AUTHENTICATED"])
            self.assertEqual(store.load()[1]["candidates"][candidate_id]["state"], "READY")
            self.assertTrue(prepare.called)

    def test_suspended_source_holds_authenticated_maintenance_recovery(self):
        for saved_state in ("RECOVERABLE", "READY", "BATCHED"):
            with self.subTest(saved_state=saved_state):
                candidate, _observation, store, endpoint = (
                    saved_pending_maintenance_fixture(suspended_source=True)
                )
                candidate_id = candidate["candidate_id"]
                source_id = candidate["source_id"]
                head, state = store.load()
                state["candidates"][candidate_id]["state"] = saved_state
                if saved_state == "BATCHED":
                    batch_id = "f" * 64
                    state["batches"][batch_id] = {
                        "batch_id": batch_id,
                        "status": "BATCHED",
                        "items": [{"candidate_id": candidate_id}],
                    }
                store.commit(head, state)
                run_id = next(iter(endpoint.runs))
                endpoint.runs[run_id]["status"] = "completed"
                endpoint.runtime.update({"run_id": run_id + 1, "job_id": 999})
                recover_receipt = Mock(
                    wraps=knowledge_state.recover_maintenance_receipt_for_candidate,
                )

                with patch.object(
                    knowledge_state, "recover_maintenance_receipt_for_candidate",
                    recover_receipt,
                ):
                    result = knowledge_pipeline.run(
                        "assisted", store,
                        {
                            "fetch_source": lambda *_: self.fail(
                                "suspended source must not be fetched",
                            ),
                            "maintain": lambda *_: self.fail(
                                "authenticated maintenance must not be reissued",
                            ),
                            "curate": lambda *_: self.fail(
                                "maintenance candidate must not reach curator",
                            ),
                        },
                        endpoint, Clock(), stage="curate",
                    )

                self.assertIn(candidate_id, result["held_candidate_ids"])
                self.assertNotIn(candidate_id, result["ready_candidate_ids"])
                recover_receipt.assert_not_called()
                self.assertEqual(
                    store.load()[1]["candidates"][candidate_id]["state"],
                    saved_state,
                )

    def test_ordinary_maintenance_receipt_prepares_and_recovers_same_batch(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        ident = candidate["candidate_id"]
        endpoint.runtime.update({"run_id": 301, "job_id": 302})
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        providers = {
            "fetch_source": lambda *_: self.fail("curate must not fetch"),
            "maintain": lambda *_: self.fail("receipt recovery must not reissue"),
            "curate": lambda *_: self.fail("maintenance must not invoke curator"),
        }
        result = knowledge_pipeline.run(
            "assisted", store, providers, endpoint, Clock(), stage="curate",
        )
        self.assertEqual(result["status"], "BATCH_PREPARED", result)
        batch_id = result["batch_id"]
        before = store.load()[1]
        self.assertEqual(before["candidates"][ident]["state"], "BATCHED")
        self.assertEqual(before["batches"][batch_id]["status"], "PREPARED")
        self.assertEqual(len(endpoint.created), 1)
        self.assertIn("registry/sources.json", endpoint.created[batch_id]["files"])
        endpoint.runtime.update({"run_id": 401, "job_id": 402})
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        endpoint.snapshot["context"]["receipts"] = {}
        with patch.object(endpoint, "create_batch", side_effect=AssertionError("duplicate batch")):
            resumed = knowledge_pipeline.run(
                "assisted", store, providers, endpoint, Clock(), stage="curate",
            )
        self.assertEqual(resumed["status"], "BATCH_PREPARED", resumed)
        self.assertEqual(resumed["batch_id"], batch_id)
        self.assertEqual(store.load()[1], before)
        self.assertEqual(len(endpoint.created), 1)

    def test_owner_retirement_of_stale_batch_reobserves_and_rebatches(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        ident = candidate["candidate_id"]
        endpoint.runtime.update({"run_id": 301, "job_id": 302})
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        first = knowledge_pipeline.run(
            "assisted", store, {}, endpoint, Clock(), stage="curate",
        )
        self.assertEqual(first["status"], "BATCH_PREPARED", first)
        old_id = first["batch_id"]
        old_row = copy.deepcopy(store.load()[1]["batches"][old_id])
        endpoint.control["commit_sha"] = "c" * 40
        endpoint.current_master = "c" * 40
        endpoint.runtime.update({"master_sha": "c" * 40, "run_id": 103, "job_id": 104,
                                 "event": "workflow_dispatch", "actor": "yohi",
                                 "triggering_actor": "yohi"})
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        endpoint.snapshot["sources"] = [
            endpoint.snapshot["context"]["sources"][candidate["source_id"]]
        ]
        receipts = []

        def maintain(value, obs, context, _store, fenced, _clock, authority):
            receipt = knowledge_domains.maintenance_receipt(value, obs, context, authority)
            pointer = knowledge_state.publish_receipt(receipt, fenced, authority)
            receipts.append(receipt)
            return {"candidate": value, "pointer": pointer}

        proof = {"master_sha": "c" * 40, "pr_number": old_row["pr_number"],
                 "head": old_row["head"], "reason": "owner_closed_unmerged_branch_deleted"}
        endpoint.closed_unmerged_batch = lambda *_: proof
        with patch.object(knowledge_domains, "select_revalidation",
                          return_value=[{"source_id": candidate["source_id"]}]):
            staged = knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": lambda *_: {"status": "UNAVAILABLE", "error": "fixture_unavailable"},
                 "maintain": maintain},
                endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(staged["batch_retirements"], [{"status": "RETIRED", "batch_id": old_id}])
        self.assertEqual(staged.get("attestation_pending_candidate_ids"), [ident], staged)
        retired = store.load()[1]["batches"][old_id]
        self.assertEqual(retired, {**old_row, "status": "RETIRED", "retirement": proof})
        self.assertEqual(store.load()[1]["candidates"][ident]["state"], "RECOVERABLE")
        self.assertEqual(len(receipts), 1)
        endpoint.attest(receipts[0])
        endpoint.runtime.update({"run_id": 401, "job_id": 402})
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        resumed = knowledge_pipeline.run(
            "assisted", store, {}, endpoint, Clock(), stage="curate",
        )
        self.assertEqual(resumed["status"], "BATCH_PREPARED", resumed)
        self.assertNotEqual(resumed["batch_id"], old_id)
        self.assertEqual(store.load()[1]["batches"][old_id], retired)
        self.assertEqual(len(endpoint.created), 2)

    def _prepared_stale_semantic_recovery(self):
        result, store, endpoint = self._run_autonomous_flow(mode="assisted")
        if result["status"] != "BATCH_PREPARED":
            self.fail(f"semantic fixture did not prepare: {result}")
        batch_id = result["batch_id"]
        state_head, state = store.load()
        batch = copy.deepcopy(state["batches"][batch_id])
        if {item["decision_kind"] for item in batch["items"]} != {"CURATOR"}:
            self.fail(f"fixture is not semantic-only: {batch['items']}")
        candidate_id = batch["items"][0]["candidate_id"]
        reservation_id = "f" * 64
        state["candidates"][candidate_id]["attempts"]["curation"] = 1
        state["attempts"][reservation_id] = {
            "reservation_id": reservation_id,
            "candidate_id": candidate_id,
            "kind": "curator",
            "provider": "fixture",
            "model": "fixture-model",
            "purpose": "initial",
            "role": "classify",
            "reserved_at": "2026-12-05T00:00:00Z",
            "status": "CONSUMED",
        }
        store.commit(state_head, state)
        current_master = "c" * 40
        identity = {
            "batch_id": batch_id,
            "base": batch["base"],
            "head": batch["head"],
            "pr_number": batch["pr_number"],
            "control_epoch": batch["control_epoch"],
            "master_sha": current_master,
        }
        proof = {
            "master_sha": current_master,
            "pr_number": batch["pr_number"],
            "head": batch["head"],
            "reason": "owner_closed_unmerged_branch_deleted",
        }
        approval_text = knowledge_state.semantic_recovery_approval_text(
            batch, current_master,
        )
        endpoint.closed_unmerged_batch = Mock(return_value=proof)
        endpoint.owner_semantic_recovery_approval = Mock(return_value={
            "comment_id": 29,
            "sha256": hashlib.sha256(approval_text.encode("utf-8")).hexdigest(),
        })
        endpoint.semantic_recovery_reservations = Mock(
            return_value={candidate_id: [reservation_id]},
        )
        endpoint.current_ref = Mock(return_value=current_master)
        return identity, batch, candidate_id, reservation_id, endpoint, store

    def test_owner_retires_exact_stale_semantic_batch_and_preserves_receipt_history(self):
        identity, batch, candidate_id, reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        batch_id = identity["batch_id"]

        retired = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, store,
        )

        self.assertEqual(retired, {"status": "RETIRED", "batch_id": batch_id})
        _, final_state = store.load()
        self.assertEqual(final_state["batches"][batch_id]["status"], "RETIRED")
        self.assertEqual(
            final_state["batches"][batch_id]["items"], batch["items"],
        )
        self.assertEqual(final_state["candidates"][candidate_id]["state"], "RECOVERABLE")
        self.assertEqual(final_state["attempts"][reservation_id]["status"], "CONSUMED")
        self.assertEqual(
            final_state["batches"][batch_id]["retirement"]["retired_reservations"],
            {candidate_id: [reservation_id]},
        )

    def test_owner_retires_semantic_batch_with_historical_receipt_master(self):
        identity, _batch, candidate_id, reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        state_head, state = store.load()
        item = state["batches"][identity["batch_id"]]["items"][0]
        item["receipt_master_sha"] = "d" * 40
        store.commit(state_head, state)
        row = store.load()[1]["batches"][identity["batch_id"]]
        approval_text = knowledge_state.semantic_recovery_approval_text(
            row, identity["master_sha"],
        )
        endpoint.owner_semantic_recovery_approval.return_value = {
            "comment_id": 29,
            "sha256": hashlib.sha256(approval_text.encode("utf-8")).hexdigest(),
        }

        retired = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, store,
        )

        self.assertEqual(
            retired, {"status": "RETIRED", "batch_id": identity["batch_id"]},
        )
        final_state = store.load()[1]
        self.assertEqual(final_state["candidates"][candidate_id]["state"], "RECOVERABLE")
        self.assertEqual(
            final_state["batches"][identity["batch_id"]]["retirement"][
                "retired_reservations"
            ],
            {candidate_id: [reservation_id]},
        )
        endpoint.semantic_recovery_reservations.assert_called_once()

    def test_semantic_retirement_excludes_only_receipt_proven_reservations(self):
        identity, _batch, candidate_id, linked_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        unrelated_id = "1" * 64
        head, state = store.load()
        linked_attempt = state["attempts"][linked_id]
        state["attempts"][unrelated_id] = {
            **linked_attempt,
            "reservation_id": unrelated_id,
            "reserved_at": "2026-12-06T00:00:00Z",
        }
        store.commit(head, state)

        retired = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, store,
        )

        self.assertEqual(retired["status"], "RETIRED")
        final_state = store.load()[1]
        self.assertEqual(
            final_state["batches"][identity["batch_id"]]["retirement"][
                "retired_reservations"
            ],
            {candidate_id: [linked_id]},
        )
        endpoint.semantic_recovery_reservations.assert_called_once()

    def test_semantic_retirement_holds_when_item_reservation_evidence_is_missing(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        endpoint.semantic_recovery_reservations.return_value = None
        before = store.load()

        result = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, store,
        )

        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(store.load(), before)

    def test_semantic_retirement_holds_on_identity_proof_approval_or_conflict(self):
        identity_fields = (
            ("base", "d" * 40),
            ("head", "e" * 40),
            ("pr_number", 79),
            ("control_epoch", 5),
            ("master_sha", "f" * 40),
        )
        for changed_field, changed_value in identity_fields:
            with self.subTest(field=changed_field):
                identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
                    self._prepared_stale_semantic_recovery()
                )
                before = store.load()
                changed = {**identity, changed_field: changed_value}
                endpoint.current_ref.return_value = changed["master_sha"]
                result = knowledge_batch.retire_stale_semantic_batch(
                    changed, endpoint, store,
                )
                self.assertEqual(result["status"], "HOLD")
                self.assertEqual(store.load(), before)

        for proof, approval in (
            (None, {"comment_id": 29, "sha256": "0" * 64}),
            ({"status": "MERGED"}, {"comment_id": 29, "sha256": "0" * 64}),
        ):
            with self.subTest(proof=proof):
                identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
                    self._prepared_stale_semantic_recovery()
                )
                before = store.load()
                endpoint.closed_unmerged_batch.return_value = proof
                endpoint.owner_semantic_recovery_approval.return_value = approval
                result = knowledge_batch.retire_stale_semantic_batch(
                    identity, endpoint, store,
                )
                self.assertEqual(result["status"], "HOLD")
                self.assertEqual(store.load(), before)

        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        before = store.load()
        endpoint.owner_semantic_recovery_approval.return_value = None
        result = knowledge_batch.retire_stale_semantic_batch(identity, endpoint, store)
        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(store.load(), before)

    def test_semantic_retirement_replay_is_idempotent_without_second_state_write(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        retired = knowledge_batch.retire_stale_semantic_batch(identity, endpoint, store)
        self.assertEqual(retired["status"], "RETIRED")
        before = store.load()
        replay = knowledge_batch.retire_stale_semantic_batch(identity, endpoint, store)
        self.assertEqual(replay, {"status": "ALREADY_RETIRED", "batch_id": identity["batch_id"]})
        self.assertEqual(store.load(), before)

    def test_semantic_retirement_rejects_mixed_or_conflicting_batch_links(self):
        for conflict in ("mixed", "active-link"):
            with self.subTest(conflict=conflict):
                identity, _batch, candidate_id, _reservation_id, endpoint, store = (
                    self._prepared_stale_semantic_recovery()
                )
                head, state = store.load()
                if conflict == "mixed":
                    state["batches"][identity["batch_id"]]["items"][0][
                        "decision_kind"
                    ] = "MAINTENANCE"
                else:
                    state["batches"]["e" * 64] = {
                        "batch_id": "e" * 64,
                        "status": "BATCHED",
                        "items": [{"candidate_id": candidate_id}],
                    }
                store.commit(head, state)
                before = store.load()

                result = knowledge_batch.retire_stale_semantic_batch(
                    identity, endpoint, store,
                )

                self.assertEqual(result["status"], "HOLD")
                self.assertEqual(store.load(), before)

    def test_semantic_retirement_cas_failure_does_not_mutate_state(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        before = store.load()

        class CasFailureStore:
            def load(self):
                return store.load()

            def commit(self, _head, _state):
                raise ValueError("state_head_changed")

        result = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, CasFailureStore(),
        )

        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(store.load(), before)

    def test_semantic_retirement_readback_reports_state_reflected_after_ambiguous_write(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )

        class WriteThenLoseResponseStore:
            writes = 0

            def load(self):
                return store.load()

            def commit(self, head, state):
                self.writes += 1
                store.commit(head, state)
                raise OSError("write response lost")

        uncertain_store = WriteThenLoseResponseStore()
        result = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, uncertain_store,
        )

        self.assertEqual(
            result,
            {"status": "STATE_REFLECTED", "batch_id": identity["batch_id"]},
        )
        self.assertEqual(
            store.load()[1]["batches"][identity["batch_id"]]["status"],
            "RETIRED",
        )
        self.assertEqual(uncertain_store.writes, 1)

    def test_semantic_retirement_readback_failure_reports_write_uncertain(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        before = store.load()

        class UnreadableAfterWriteStore:
            reads = 0

            def load(self):
                self.reads += 1
                if self.reads == 1:
                    return store.load()
                raise OSError("readback unavailable")

            def commit(self, _head, _state):
                raise OSError("write response lost")

        result = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, UnreadableAfterWriteStore(),
        )

        self.assertEqual(
            result,
            {"status": "STATE_WRITE_UNCERTAIN", "batch_id": identity["batch_id"]},
        )
        self.assertEqual(store.load(), before)

    def test_semantic_recovery_requires_owner_dispatch_and_current_control_identity(self):
        for event, actor, triggering_actor in (
            ("schedule", "yohi", "yohi"),
            ("workflow_dispatch", "other", "yohi"),
            ("workflow_dispatch", "yohi", "other"),
        ):
            with self.subTest(event=event, actor=actor, triggering_actor=triggering_actor):
                identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
                    self._prepared_stale_semantic_recovery()
                )
                endpoint.control["commit_sha"] = identity["master_sha"]
                endpoint.runtime.update({
                    "master_sha": identity["master_sha"],
                    "event": event,
                    "actor": actor,
                    "triggering_actor": triggering_actor,
                    "pipeline_mode": "assisted",
                })
                before = store.load()

                result = knowledge_pipeline.recover_stale_semantic_batch(
                    identity, store, endpoint, endpoint.runtime,
                )

                self.assertEqual(result["status"], "DENIED")
                self.assertEqual(store.load(), before)

        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        endpoint.control["commit_sha"] = identity["master_sha"]
        endpoint.runtime.update({
            "master_sha": identity["master_sha"],
            "event": "workflow_dispatch",
            "actor": "yohi",
            "triggering_actor": "yohi",
            "pipeline_mode": "assisted",
        })

        result = knowledge_pipeline.recover_stale_semantic_batch(
            identity, store, endpoint, endpoint.runtime,
        )

        self.assertEqual(result["status"], "RETIRED")

    def test_semantic_recovery_never_reports_success_without_postwrite_control(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        endpoint.control["commit_sha"] = identity["master_sha"]
        endpoint.runtime.update({
            "master_sha": identity["master_sha"],
            "event": "workflow_dispatch",
            "actor": "yohi",
            "triggering_actor": "yohi",
            "pipeline_mode": "assisted",
        })
        control = knowledge_pipeline.load_live_control(endpoint)

        for post_control, expected in (
            (ValueError("control readback unavailable"), "STATE_WRITE_UNCERTAIN"),
            (RuntimeError("control transport failed"), "STATE_WRITE_UNCERTAIN"),
            (None, "STATE_WRITE_UNCERTAIN"),
            (control, "STATE_REFLECTED"),
        ):
            with self.subTest(expected=expected):
                with (
                    patch.object(
                        knowledge_pipeline, "load_live_control",
                        side_effect=[control, post_control],
                    ),
                    patch.object(
                        knowledge_batch, "retire_stale_semantic_batch",
                        return_value={
                            "status": "STATE_REFLECTED",
                            "batch_id": identity["batch_id"],
                        },
                    ),
                ):
                    result = knowledge_pipeline.recover_stale_semantic_batch(
                        identity, store, endpoint, endpoint.runtime,
                    )
                self.assertEqual(
                    result,
                    {"status": expected, "batch_id": identity["batch_id"]},
                )

    def test_semantic_recovery_fenced_write_uncertainty_never_retries_ref_update(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        endpoint.control["commit_sha"] = identity["master_sha"]
        endpoint.runtime.update({
            "master_sha": identity["master_sha"],
            "event": "workflow_dispatch",
            "actor": "yohi",
            "triggering_actor": "yohi",
            "pipeline_mode": "assisted",
        })
        control = knowledge_pipeline.load_live_control(endpoint)
        before_sequence = store._sequence
        with patch.object(
            knowledge_pipeline, "load_live_control",
            side_effect=(
                control,
                control,
                ValueError("postwrite control unavailable"),
                control,
            ),
        ):
            result = knowledge_pipeline.recover_stale_semantic_batch(
                identity, store, endpoint, endpoint.runtime,
            )

        self.assertEqual(
            result,
            {"status": "STATE_REFLECTED", "batch_id": identity["batch_id"]},
        )
        self.assertEqual(store._sequence, before_sequence + 1)
        self.assertEqual(
            store.load()[1]["batches"][identity["batch_id"]]["status"],
            "RETIRED",
        )

    def test_semantic_recovery_rejects_dispatch_identity_mismatch_without_write(self):
        identity, _batch, _candidate_id, _reservation_id, endpoint, store = (
            self._prepared_stale_semantic_recovery()
        )
        endpoint.control["commit_sha"] = identity["master_sha"]
        endpoint.runtime.update({
            "master_sha": identity["master_sha"],
            "event": "workflow_dispatch",
            "actor": "yohi",
            "triggering_actor": "yohi",
            "pipeline_mode": "assisted",
        })
        before = store.load()

        for field, value in (
            ("batch_id", "0" * 64),
            ("base", "1" * 40),
            ("head", "2" * 40),
            ("pr_number", 79),
            ("control_epoch", identity["control_epoch"] + 1),
            ("master_sha", "3" * 40),
        ):
            with self.subTest(field=field):
                changed = {**identity, field: value}
                result = knowledge_pipeline.recover_stale_semantic_batch(
                    changed, store, endpoint, endpoint.runtime,
                )
                self.assertEqual(result["status"], "HOLD")
                self.assertEqual(store.load(), before)

    def test_retirement_requires_explicit_owner_dispatch_even_with_valid_proof(self):
        for event, actor, triggering_actor, valid_proof in (
            ("schedule", "yohi", "yohi", True),
            ("workflow_dispatch", "other", "other", True),
            ("workflow_dispatch", "yohi", "other", True),
            ("workflow_dispatch", "other", "yohi", True),
            ("workflow_dispatch", "yohi", "yohi", False),
        ):
            with self.subTest(event=event, actor=actor,
                              triggering_actor=triggering_actor, proof=valid_proof):
                candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
                endpoint.runtime.update({"run_id": 301, "job_id": 302})
                endpoint.snapshot["context"]["candidate_contexts"] = {}
                first = knowledge_pipeline.run(
                    "assisted", store, {}, endpoint, Clock(), stage="curate",
                )
                self.assertEqual(first["status"], "BATCH_PREPARED", first)
                batch_id = first["batch_id"]
                before = copy.deepcopy(store.load()[1]["batches"][batch_id])
                endpoint.control["commit_sha"] = "c" * 40
                endpoint.current_master = "c" * 40
                endpoint.runtime.update({
                    "master_sha": "c" * 40, "run_id": 103, "job_id": 104,
                    "event": event, "actor": actor, "triggering_actor": triggering_actor,
                })
                endpoint.snapshot["context"]["master_sha"] = "c" * 40
                proof = {
                    "master_sha": "c" * 40, "pr_number": before["pr_number"],
                    "head": before["head"], "reason": "owner_closed_unmerged_branch_deleted",
                }
                endpoint.closed_unmerged_batch = Mock(
                    return_value=proof if valid_proof else None,
                )
                discover = Mock(return_value=[])
                result = knowledge_pipeline.run(
                    "assisted", store, {"discover_candidates": discover},
                    endpoint, Clock(), stage="maintenance",
                )
                if event == "schedule":
                    # A valid proof is available, but schedule is not approval.
                    endpoint.closed_unmerged_batch.assert_not_called()
                    self.assertNotIn("batch_retirements", result)
                    self.assertIn(result["status"], {
                        "MAINTENANCE_COMPLETE", "MAINTENANCE_STAGED", "HELD",
                    })
                    discover.assert_called_once()
                elif actor != "yohi" or triggering_actor != "yohi":
                    self.assertEqual(result["status"], "DENIED", result)
                    endpoint.closed_unmerged_batch.assert_not_called()
                    discover.assert_not_called()
                else:
                    self.assertEqual(result["batch_retirements"], [{
                        "status": "HOLD", "batch_id": batch_id,
                        "reason": "abandonment_unproven_or_batch_ineligible",
                    }])
                    endpoint.closed_unmerged_batch.assert_called_once()
                state = store.load()[1]
                self.assertEqual(state["batches"][batch_id], before)
                self.assertEqual(state["batches"][batch_id]["status"], "PREPARED")
                self.assertEqual(state["candidates"][candidate["candidate_id"]]["state"], "BATCHED")
                self.assertEqual(len(endpoint.created), 1)

    def test_autonomous_scheduled_retirement_requires_independent_owner_approval(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        endpoint.control = control_snapshot(mode="autonomous")
        endpoint.runtime.update({"pipeline_mode": "autonomous", "run_id": 301, "job_id": 302})
        endpoint.validation_authority = Mock(return_value=None)
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        first = knowledge_pipeline.run("autonomous", store, {}, endpoint, Clock(), stage="curate")
        self.assertEqual(first["status"], "VALIDATION_HELD", first)
        batch_id = first["batch_id"]
        row = copy.deepcopy(store.load()[1]["batches"][batch_id])
        endpoint.control["commit_sha"] = endpoint.current_master = "c" * 40
        endpoint.runtime.update({"master_sha": "c" * 40, "run_id": 401, "job_id": 402,
                                 "event": "schedule", "actor": "yohi", "triggering_actor": "yohi"})
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        proof = {"master_sha": "c" * 40, "pr_number": row["pr_number"],
                 "head": row["head"], "reason": "owner_closed_unmerged_branch_deleted"}
        endpoint.closed_unmerged_batch = Mock(return_value=proof)
        endpoint.owner_retirement_approval = Mock(return_value=None)
        result = knowledge_pipeline.run("autonomous", store, {}, endpoint, Clock(), stage="maintenance")
        self.assertEqual(result["batch_retirements"][0]["status"], "HOLD")
        self.assertEqual(store.load()[1]["batches"][batch_id], row)
        self.assertEqual(store.load()[1]["candidates"][candidate["candidate_id"]]["state"], "BATCHED")
        digest = hashlib.sha256(knowledge_state.retirement_approval_text(row, "c" * 40).encode()).hexdigest()
        endpoint.owner_retirement_approval.return_value = {"comment_id": 19, "sha256": digest}
        result = knowledge_pipeline.run("autonomous", store, {}, endpoint, Clock(), stage="maintenance")
        self.assertEqual(result["batch_retirements"], [{"status": "RETIRED", "batch_id": batch_id}])
        retired = store.load()[1]["batches"][batch_id]
        self.assertEqual(retired["status"], "RETIRED")
        self.assertEqual(retired["retirement"], {
            **proof, "reason": "owner_comment_closed_unmerged_branch_deleted",
            "approval_comment_id": 19, "approval_sha256": digest,
        })
        self.assertEqual(store.load()[1]["candidates"][candidate["candidate_id"]]["state"], "RECOVERABLE")
        before = store.load()
        invalid = copy.deepcopy(before[1])
        invalid["batches"][batch_id]["retirement"]["approval_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            knowledge_state.validate_state(invalid)
        self.assertEqual(len(endpoint.created), 1)
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_autonomous_circleci_retirement_requires_exact_owner_approval(self):
        _candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        endpoint.control = control_snapshot(mode="autonomous")
        endpoint.runtime.update({
            "pipeline_mode": "autonomous", "run_id": 301, "job_id": 302,
        })
        endpoint.validation_authority = Mock(return_value=None)
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        first = knowledge_pipeline.run(
            "autonomous", store, {}, endpoint, Clock(), stage="curate",
        )
        self.assertEqual(first["status"], "VALIDATION_HELD", first)
        batch_id = first["batch_id"]
        row = copy.deepcopy(store.load()[1]["batches"][batch_id])
        endpoint.control["commit_sha"] = endpoint.current_master = "c" * 40
        endpoint.runtime.update({
            "master_sha": "c" * 40,
            "run_id": 401,
            "job_id": 402,
            "event": "workflow_dispatch",
            "actor": knowledge_pipeline.SCHEDULER_BOT,
            "triggering_actor": knowledge_pipeline.SCHEDULER_BOT,
            "scheduler_source": "circleci",
            "scheduler_slot": "circleci-20261224-1847z",
            "scheduler_slot_valid": True,
        })
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        proof = {
            "master_sha": "c" * 40,
            "pr_number": row["pr_number"],
            "head": row["head"],
            "reason": "owner_closed_unmerged_branch_deleted",
        }
        endpoint.closed_unmerged_batch = Mock(return_value=proof)
        endpoint.owner_retirement_approval = Mock(return_value=None)

        result = knowledge_pipeline.run(
            "autonomous", store, {}, endpoint, Clock(), stage="maintenance",
        )

        self.assertEqual(result["batch_retirements"][0]["status"], "HOLD")
        self.assertEqual(store.load()[1]["batches"][batch_id], row)

        endpoint.owner_retirement_approval.reset_mock()
        endpoint.runtime.update({
            "actor": "yohi",
            "triggering_actor": "yohi",
            "scheduler_slot_valid": False,
        })
        manual = knowledge_pipeline.run(
            "autonomous", store, {}, endpoint, Clock(), stage="maintenance",
        )
        self.assertNotIn("batch_retirements", manual)
        endpoint.owner_retirement_approval.assert_not_called()
        self.assertEqual(store.load()[1]["batches"][batch_id], row)

        endpoint.runtime.update({
            "actor": knowledge_pipeline.SCHEDULER_BOT,
            "triggering_actor": knowledge_pipeline.SCHEDULER_BOT,
            "scheduler_slot_valid": True,
        })
        digest = hashlib.sha256(
            knowledge_state.retirement_approval_text(row, "c" * 40).encode(),
        ).hexdigest()
        endpoint.owner_retirement_approval.return_value = {
            "comment_id": 29, "sha256": digest,
        }
        result = knowledge_pipeline.run(
            "autonomous", store, {}, endpoint, Clock(), stage="maintenance",
        )

        self.assertEqual(result["batch_retirements"], [{
            "status": "RETIRED", "batch_id": batch_id,
        }])
        retired = store.load()[1]["batches"][batch_id]
        self.assertEqual(retired["status"], "RETIRED")
        self.assertEqual(retired["retirement"]["approval_sha256"], digest)

    def test_retirement_denied_without_exact_closed_unmerged_proof(self):
        _candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        endpoint.runtime.update({"run_id": 301, "job_id": 302})
        endpoint.snapshot["context"]["candidate_contexts"] = {}
        first = knowledge_pipeline.run(
            "assisted", store, {}, endpoint, Clock(), stage="curate",
        )
        self.assertEqual(first["status"], "BATCH_PREPARED", first)
        before = store.load()
        endpoint.current_master = "c" * 40
        for proof in (None, {"status": "MERGED"}, {"status": "RACE"}):
            endpoint.closed_unmerged_batch = lambda *_: proof
            result = knowledge_batch.retire_stale_maintenance_batch(
                first["batch_id"], "c" * 40, 7, endpoint, store,
            )
            self.assertEqual(result["status"], "HOLD")
            self.assertEqual(store.load(), before)

    def test_maintenance_stage_reports_recovered_ready_candidate(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        result = knowledge_pipeline.run(
            "assisted", store, {"discover_candidates": lambda *_, **__: []},
            endpoint, Clock(), stage="maintenance",
        )
        self.assertIn(candidate["candidate_id"], result["ready_candidate_ids"])
        self.assertEqual(result["status"], "MAINTENANCE_STAGED")

    def test_maintenance_receipt_recovery_defers_without_authentication_or_state_write(self):
        _candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        endpoint.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            100.0, monotonic=lambda: 100.0,
        )
        commits_before = store.commit_calls
        with patch(
            "knowledge_state.recover_maintenance_receipt_for_candidate",
            wraps=knowledge_state.recover_maintenance_receipt_for_candidate,
        ) as recover:
            result = knowledge_pipeline.run(
                "assisted", store, {"discover_candidates": lambda *_, **__: []},
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(recover.call_count, 0)
        self.assertEqual(store.commit_calls, commits_before)
        self.assertEqual(result["time_budget_deferred_count"], 1)
        self.assertEqual(result["status"], "TIME_BUDGET_DEFERRED")

    def test_maintenance_receipt_recovery_keeps_completed_candidate_and_defers_rest(self):
        first, observation, store, endpoint = saved_pending_maintenance_fixture()
        second = copy.deepcopy(first)
        second["candidate_id"] = "b" * 64
        head, state = store.load()
        state["candidates"][second["candidate_id"]] = second
        store.commit(head, state)

        class Budget:
            def __init__(self):
                self.checks = iter((True, True, True, False))

            def can_start_finalization(self, _seconds):
                return next(self.checks)

            def can_start_before_soft(self, _seconds):
                return True

        endpoint.runtime_budget = Budget()

        def recover(candidate, *_args):
            return (
                {"candidate": copy.deepcopy(candidate), "authenticated": True},
                copy.deepcopy(observation),
                copy.deepcopy(endpoint.context["candidate_contexts"].get(
                    first["candidate_id"], {},
                )),
            )

        with (
            patch(
                "knowledge_state.recover_maintenance_receipt_for_candidate",
                return_value={"status": "AUTHENTICATED"},
            ),
            patch(
                "knowledge_pipeline._recover_ready_maintenance",
                side_effect=recover,
            ) as recover_ready,
        ):
            result = knowledge_pipeline.run(
                "assisted", store, {"discover_candidates": lambda *_, **__: []},
                endpoint, Clock(), stage="maintenance",
            )

        _, saved = store.load()
        self.assertEqual(recover_ready.call_count, 1)
        self.assertEqual(saved["candidates"][first["candidate_id"]]["state"], "READY")
        self.assertEqual(saved["candidates"][second["candidate_id"]]["state"], "RECOVERABLE")
        self.assertEqual(result["time_budget_deferred_candidate_ids"], [
            second["candidate_id"],
        ])
        self.assertEqual(result["time_budget_deferred_count"], 1)
        self.assertEqual(result["status"], "TIME_BUDGET_DEFERRED")

    def test_maintenance_time_budget_deferral_reports_nested_candidate_identity(self):
        semantic = make_candidate()
        context = shared_pipeline_context(make_context(semantic))
        source_row = context["sources"][semantic["source_id"]]
        entries = knowledge_domains.observe_source(
            source_row,
            {"status": "UNAVAILABLE", "error": "fixture_unavailable"},
            context,
            "2026-12-05",
        )
        maintenance_candidate = next(
            row["candidate"] for row in entries
            if row["candidate"]["type"] == "SOURCE_UPDATE"
        )
        deferred_candidate = copy.deepcopy(maintenance_candidate)
        deferred_candidate["candidate_id"] = "b" * 64
        endpoint = PipelineEndpoint(sources=[source_row])
        endpoint.snapshot["context"].update(context)

        class Budget:
            def __init__(self):
                self.checks = iter((True, True, False))

            def can_start_before_soft(self, _seconds):
                return next(self.checks)

            def can_start_finalization(self, _seconds):
                return True

        endpoint.runtime_budget = Budget()
        with (
            patch(
                "knowledge_domains.select_revalidation",
                return_value=[{"source_id": maintenance_candidate["source_id"]}],
            ),
            patch(
                "knowledge_domains.observe_source",
                return_value=[
                    {
                        "candidate": copy.deepcopy(maintenance_candidate),
                        "observation": {"operation_kind": "REFRESH"},
                    },
                    {
                        "candidate": deferred_candidate,
                        "observation": {"operation_kind": "REFRESH"},
                    },
                ],
            ),
        ):
            maintained = []
            store = CountingStore()
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "fetch_source": lambda *_: {
                        "status": "UNAVAILABLE",
                        "error": "fixture_unavailable",
                    },
                    "discover_candidates": lambda *_, **__: [],
                    "maintain": lambda candidate, *_: maintained.append(
                        candidate["candidate_id"],
                    ) or {},
                },
                endpoint,
                Clock(),
                stage="maintenance",
            )

        _, saved = store.load()
        self.assertEqual(maintained, [maintenance_candidate["candidate_id"]])
        self.assertEqual(
            saved["candidates"][deferred_candidate["candidate_id"]],
            deferred_candidate,
        )
        self.assertEqual(result["time_budget_deferred_candidate_ids"], [
            deferred_candidate["candidate_id"],
        ])
        self.assertEqual(result["time_budget_deferred_count"], 1)
        self.assertEqual(result["status"], "TIME_BUDGET_DEFERRED")

    def test_stale_authenticated_maintenance_receipt_allows_new_observation(self):
        candidate, observation, store, endpoint = saved_pending_maintenance_fixture()
        move_maintenance_fixture_from_epoch2_to4(candidate, observation, endpoint)
        source_row = endpoint.snapshot["context"]["sources"][candidate["source_id"]]
        endpoint.snapshot["sources"] = [source_row]
        fetched = []
        observed_contexts = []
        content = "A verified fresh snapshot after historical recovery."
        fetches_before = endpoint.post_count
        with (
            patch.object(knowledge_domains, "select_revalidation",
                         return_value=[{"source_id": candidate["source_id"]}]),
            patch.object(
                knowledge_domains, "observe_source",
                side_effect=lambda source, value, context, today:
                observed_contexts.append(context) or [],
            ),
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": lambda source, today: fetched.append(source["id"]) or {
                    "complete": True,
                    "normalized_content": content,
                    "final_url": source["url"],
                    "sha256": hashlib.sha256(content.encode()).hexdigest(),
                }},
                endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(fetched, [candidate["source_id"]])
        self.assertEqual(
            result["maintenance_recovery"][0]["statuses"], ["STALE_MASTER"],
        )
        self.assertEqual(endpoint.post_count, fetches_before)
        self.assertEqual(len(observed_contexts), 1)
        self.assertEqual(observed_contexts[0]["master_sha"], "c" * 40)
        self.assertEqual(observed_contexts[0]["control_epoch"], 4)
        self.assertEqual(
            observed_contexts[0]["source_snapshots"][candidate["source_id"]][
                "sha256"
            ],
            hashlib.sha256(content.encode()).hexdigest(),
        )

    def test_stale_maintenance_resume_does_not_suppress_pending_extraction(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        source_id = candidate["source_id"]
        source_row = endpoint.snapshot["context"]["sources"][source_id]
        endpoint.snapshot["sources"] = [source_row]
        endpoint.control["commit_sha"] = "c" * 40
        endpoint.runtime["master_sha"] = "c" * 40
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        head, state = store.load()
        knowledge_state.begin_extraction(state, source_id, "a" * 64)
        store.commit(head, state)
        content = "Synthetic stale source can resume extraction."
        fetched, extracted = [], []

        def fetch(row, _):
            fetched.append(row["id"])
            return {
                "complete": True, "normalized_content": content,
                "final_url": row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        with patch.object(
            knowledge_domains, "select_revalidation", return_value=[],
        ), patch.object(knowledge_domains, "observe_source", return_value=[]):
            result = knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: extracted.append(row["id"]) or {
                        "status": "CONTINUE", "candidates": [],
                    },
                },
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(result["due_source_ids"], [source_id])
        self.assertEqual(fetched, [source_id])
        self.assertEqual(extracted, [source_id])

    def test_stale_maintenance_same_day_observation_reaches_maintainer(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        source_row = endpoint.snapshot["context"]["sources"][candidate["source_id"]]
        endpoint.snapshot["sources"] = [source_row]
        endpoint.control["commit_sha"] = "c" * 40
        endpoint.runtime["master_sha"] = "c" * 40
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        maintained = []
        with patch.object(knowledge_domains, "select_revalidation",
                          return_value=[{"source_id": candidate["source_id"]}]):
            knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": lambda *_: {
                        "status": "UNAVAILABLE", "error": "fixture_unavailable",
                    },
                    "maintain": lambda value, *_: maintained.append(value["candidate_id"]),
                },
                endpoint, Clock(), stage="maintenance",
            )
        self.assertIn(candidate["candidate_id"], maintained)

    def test_uncertain_maintenance_recovery_allows_observation_but_blocks_new_effect(self):
        candidate, observation, store, endpoint = saved_pending_maintenance_fixture()
        source_id = candidate["source_id"]
        source_row = endpoint.snapshot["context"]["sources"][source_id]
        endpoint.snapshot["sources"] = [source_row]
        endpoint.control["commit_sha"] = "c" * 40
        endpoint.runtime["master_sha"] = "c" * 40
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        second_candidate = copy.deepcopy(candidate)
        second_candidate["candidate_id"] = "c" * 64
        head, state = store.load()
        state["candidates"][second_candidate["candidate_id"]] = second_candidate
        store.commit(head, state)
        observed_candidate = copy.deepcopy(candidate)
        observed_candidate["candidate_id"] = "b" * 64
        observed_candidate["state"] = "DISCOVERED"
        observed_candidate["provenance"]["checked_at"] = "2026-12-05T12:00:00Z"
        fetched = []
        maintained = []
        extracted = []

        def fetch(row, _today):
            fetched.append(row["id"])
            content = "Synthetic complete current source snapshot."
            return {
                "complete": True,
                "normalized_content": content,
                "final_url": row["url"],
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            }

        with (
            patch.object(
                knowledge_state, "recover_maintenance_receipt_for_candidate",
                side_effect=[
                    {"status": "STALE_MASTER"}, {"status": "UNAVAILABLE"},
                ],
            ),
            patch.object(
                knowledge_domains, "select_revalidation",
                return_value=[{"source_id": source_id}],
            ),
            patch.object(
                knowledge_domains, "observe_source",
                return_value=[{
                    "candidate": observed_candidate,
                    "observation": observation,
                }],
            ),
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": fetch,
                    "extract": lambda row, *_: extracted.append(row["id"]) or {
                        "status": "CONTINUE", "candidates": [],
                    },
                    "maintain": lambda value, *_: maintained.append(
                        value["candidate_id"],
                    ),
                },
                endpoint, Clock(), stage="maintenance",
            )

        self.assertEqual(fetched, [source_id])
        self.assertEqual(
            result["maintenance_recovery"][0]["statuses"],
            ["STALE_MASTER", "UNAVAILABLE"],
        )
        self.assertEqual(maintained, [])
        self.assertEqual(extracted, [source_id])
        self.assertNotIn(observed_candidate["candidate_id"], store.load()[1]["candidates"])

    def test_unknown_maintenance_recovery_status_is_summarized_as_unavailable(self):
        malformed = [
            None, [], {"status": None}, {"status": "NOT_A_STATUS"},
            {"status": ["UNAVAILABLE"]}, {"status": {"name": "UNAVAILABLE"}},
            RuntimeError("untrusted receipt response"),
        ]
        for recovery_result in malformed:
            with self.subTest(recovery_result=type(recovery_result).__name__):
                candidate, _observation, store, endpoint = \
                    saved_pending_maintenance_fixture()
                source_id = candidate["source_id"]
                source_row = endpoint.snapshot["context"]["sources"][source_id]
                endpoint.snapshot["sources"] = [source_row]
                endpoint.control["commit_sha"] = "c" * 40
                endpoint.runtime["master_sha"] = "c" * 40
                endpoint.snapshot["context"]["master_sha"] = "c" * 40
                fetched = []
                recovery_patch = patch.object(
                    knowledge_state,
                    "recover_maintenance_receipt_for_candidate",
                    **(
                        {"side_effect": recovery_result}
                        if isinstance(recovery_result, Exception)
                        else {"return_value": recovery_result}
                    ),
                )
                with (
                    recovery_patch as recovery_mock,
                    patch.object(
                        knowledge_domains, "select_revalidation",
                        return_value=[{"source_id": source_id}],
                    ),
                    patch.object(
                        knowledge_domains, "observe_source", return_value=[],
                    ),
                ):
                    result = knowledge_pipeline.run(
                        "assisted", store,
                        {"fetch_source": lambda row, _: fetched.append(row["id"]) or {
                            "complete": False,
                        }},
                        endpoint, Clock(), stage="maintenance",
                    )

                self.assertEqual(
                    result["maintenance_recovery"][0]["statuses"], ["UNAVAILABLE"],
                )
                self.assertEqual(fetched, [source_id])
                if isinstance(recovery_result, Exception):
                    self.assertIs(recovery_mock.side_effect, recovery_result)
                else:
                    self.assertIs(recovery_mock.return_value, recovery_result)

    def test_changed_master_and_workflow_allow_reobservation_reaching_maintainer(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        source_row = endpoint.snapshot["context"]["sources"][candidate["source_id"]]
        endpoint.snapshot["sources"] = [source_row]
        endpoint.control["commit_sha"] = "c" * 40
        endpoint.runtime.update({"master_sha": "c" * 40, "workflow_blob_sha": "d" * 40})
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        endpoint.snapshot["context"]["workflow_blob_sha"] = "d" * 40
        maintained = []
        with patch.object(knowledge_domains, "select_revalidation",
                          return_value=[{"source_id": candidate["source_id"]}]):
            knowledge_pipeline.run(
                "assisted", store,
                {
                    "fetch_source": lambda *_: {
                        "status": "UNAVAILABLE", "error": "fixture_unavailable",
                    },
                    "maintain": lambda value, *_: maintained.append(value["candidate_id"]),
                },
                endpoint, Clock(), stage="maintenance",
            )
        self.assertIn(candidate["candidate_id"], maintained)

    def test_current_maintenance_receipt_wins_over_authenticated_old_master(self):
        candidate, observation, _store, endpoint = saved_pending_maintenance_fixture()
        endpoint.runtime.update({"master_sha": "c" * 40, "run_id": 103, "job_id": 104})
        context = copy.deepcopy(endpoint.snapshot["context"])
        context["master_sha"] = "c" * 40
        source_row = context["sources"][candidate["source_id"]]
        binding = knowledge_pipeline._maintenance_candidate_context(
            context, candidate, observation, source_row, None, "2026-12-05",
        )
        authority = pipeline_authority(endpoint)
        receipt = knowledge_domains.maintenance_receipt(candidate, observation, binding, authority)
        knowledge_state.publish_receipt(receipt, endpoint, authority)
        endpoint.attest(receipt)
        recovered = knowledge_state.recover_maintenance_receipt_for_candidate(
            candidate, binding, endpoint, authority,
        )
        self.assertEqual(recovered["status"], "AUTHENTICATED")
        self.assertEqual(recovered["receipt"]["master_sha"], "c" * 40)

    def test_distinct_historical_maintenance_receipts_do_not_conflict(self):
        candidate, observation, _store, endpoint = saved_pending_maintenance_fixture()
        context = copy.deepcopy(endpoint.snapshot["context"])
        endpoint.runtime.update({"master_sha": "c" * 40, "run_id": 103, "job_id": 104})
        context["master_sha"] = "c" * 40
        binding = knowledge_pipeline._maintenance_candidate_context(
            context, candidate, observation, context["sources"][candidate["source_id"]],
            None, "2026-12-05",
        )
        authority = pipeline_authority(endpoint)
        receipt = knowledge_domains.maintenance_receipt(candidate, observation, binding, authority)
        knowledge_state.publish_receipt(receipt, endpoint, authority)
        endpoint.attest(receipt)
        # Historical authentication independently resolves the committed blob.
        endpoint.committed_workflow_blobs["c" * 40] = {
            authority["workflow_path"]: authority["workflow_blob_sha"],
        }
        endpoint.committed_maintenance_bindings["c" * 40] = {
            "control_epoch": authority["control_epoch"],
            "writer_authority": "pipeline",
            "pipeline_mode": "assisted",
            "workflow_blob_sha": authority["workflow_blob_sha"],
            "policy_identity": "d" * 64,
        }
        endpoint.runtime.update({"master_sha": "d" * 40, "run_id": 105, "job_id": 106})
        binding["master_sha"] = "d" * 40
        recovered = knowledge_state.recover_maintenance_receipt_for_candidate(
            candidate, binding, endpoint, pipeline_authority(endpoint),
        )
        self.assertEqual(recovered["status"], "STALE_MASTER", recovered)

    def test_epoch2_historical_maintenance_receipt_is_authenticated_without_replay(self):
        candidate, observation, _store, endpoint = saved_pending_maintenance_fixture()
        old_master = move_maintenance_fixture_from_epoch2_to4(
            candidate, observation, endpoint,
        )
        current_context = copy.deepcopy(endpoint.snapshot["context"])

        recovered = knowledge_state.recover_maintenance_receipt_for_candidate(
            candidate, current_context, endpoint, pipeline_authority(endpoint),
        )

        self.assertEqual(recovered["status"], "STALE_MASTER", recovered)
        self.assertEqual(endpoint.post_count, 2)
        original_binding = copy.deepcopy(
            endpoint.committed_maintenance_bindings[old_master],
        )
        for field, value in (
            ("control_epoch", 3),
            ("writer_authority", "manual"),
            ("pipeline_mode", "stopped"),
            ("workflow_blob_sha", "e" * 40),
            ("policy_identity", "e" * 64),
        ):
            with self.subTest(field=field):
                endpoint.committed_maintenance_bindings[old_master] = {
                    **original_binding, field: value,
                }
                untrusted_history = (
                    knowledge_state.recover_maintenance_receipt_for_candidate(
                        candidate, current_context, endpoint,
                        pipeline_authority(endpoint),
                    )
                )
                self.assertEqual(
                    untrusted_history["status"], "UNAVAILABLE",
                    untrusted_history,
                )

    def test_changed_master_and_workflow_receipt_certified_stale_master(self):
        candidate, _observation, _store, endpoint = saved_pending_maintenance_fixture()
        recovered = stale_recovered_under_dual_change(candidate, endpoint)
        self.assertEqual(recovered["status"], "STALE_MASTER", recovered)

    def test_historical_maintenance_authentication_reuses_only_fresh_readback(self):
        candidate, _observation, _store, endpoint = saved_pending_maintenance_fixture()
        with (
            patch.object(endpoint, "get_comment", wraps=endpoint.get_comment) as comment,
            patch.object(endpoint, "get_issue", wraps=endpoint.get_issue) as issue,
            patch.object(endpoint, "get_run", wraps=endpoint.get_run) as run,
            patch.object(endpoint, "get_attempt_jobs", wraps=endpoint.get_attempt_jobs) as jobs,
            patch.object(endpoint, "get_step_log", wraps=endpoint.get_step_log) as log,
        ):
            recovered = stale_recovered_under_dual_change(candidate, endpoint)
            self.assertEqual(recovered["status"], "STALE_MASTER", recovered)
            # Previous graph: two comment/issue reads, one run/jobs/log read.
            self.assertEqual([comment.call_count, issue.call_count, run.call_count,
                              jobs.call_count, log.call_count], [1, 1, 1, 1, 1])
            recovered = stale_recovered_under_dual_change(candidate, endpoint)
            self.assertEqual(recovered["status"], "STALE_MASTER")
            self.assertEqual([comment.call_count, issue.call_count, run.call_count,
                              jobs.call_count, log.call_count], [2, 2, 2, 2, 2])
            target = next(key for key, row in endpoint.comments.items()
                          if candidate["candidate_id"] in row["body"])
            endpoint.comments[target]["updated_at"] = "2026-12-06T01:00:00Z"
            recovered = stale_recovered_under_dual_change(candidate, endpoint)
            self.assertNotIn(recovered["status"], {"AUTHENTICATED", "STALE_MASTER"})
            self.assertEqual(comment.call_count, 3)
            self.assertEqual(log.call_count, 2)

    def test_wrong_workflow_blob_in_old_receipt_is_not_certified_stale_master(self):
        candidate, observation, _store, endpoint = saved_pending_maintenance_fixture()
        authority = pipeline_authority(endpoint)
        binding = copy.deepcopy(
            endpoint.snapshot["context"]["candidate_contexts"][
                candidate["candidate_id"]
            ],
        )
        forged = knowledge_domains.maintenance_receipt(
            candidate, observation, binding, authority,
        )
        forged["workflow_blob_sha"] = "1" * 40
        target = next(
            key for key, comment in endpoint.comments.items()
            if candidate["candidate_id"] in comment["body"]
        )
        del endpoint.comments[target]
        knowledge_state.publish_receipt(
            forged, endpoint, {**authority, "workflow_blob_sha": "1" * 40},
        )
        endpoint.attest(forged)
        recovered = stale_recovered_under_dual_change(candidate, endpoint)
        self.assertNotEqual(recovered["status"], "STALE_MASTER", recovered)

    def test_workflow_blob_unavailable_does_not_certify_stale_master(self):
        candidate, _observation, _store, endpoint = saved_pending_maintenance_fixture()

        def unavailable(*_args):
            raise ValueError("workflow_blob_unavailable")

        endpoint.committed_maintenance_issuer_binding = unavailable
        recovered = stale_recovered_under_dual_change(candidate, endpoint)
        self.assertEqual(recovered["status"], "UNAVAILABLE", recovered)

    def test_stale_same_id_receipt_is_reissued_and_recovered(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        source_row = endpoint.snapshot["context"]["sources"][candidate["source_id"]]
        endpoint.snapshot["sources"] = [source_row]
        endpoint.control["commit_sha"] = "c" * 40
        endpoint.runtime.update({"master_sha": "c" * 40, "run_id": 103, "job_id": 104})
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        receipts = []

        def maintain(value, observation, context, _store, fenced, _clock, authority):
            receipt = knowledge_domains.maintenance_receipt(value, observation, context, authority)
            pointer = knowledge_state.publish_receipt(receipt, fenced, authority)
            receipts.append(receipt)
            return {"candidate": value, "pointer": pointer}

        with patch.object(knowledge_domains, "select_revalidation",
                          return_value=[{"source_id": candidate["source_id"]}]):
            staged = knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": lambda *_: {"status": "UNAVAILABLE", "error": "fixture_unavailable"},
                 "maintain": maintain},
                endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(staged.get("attestation_pending_candidate_ids"), [candidate["candidate_id"]])
        self.assertEqual(len(receipts), 1)
        endpoint.attest(receipts[0])
        with patch.object(knowledge_pipeline, "_prepare_and_publish"):
            recovered = knowledge_pipeline.run(
                "assisted", store, {}, endpoint, Clock(), stage="curate",
            )
        self.assertIn(candidate["candidate_id"], recovered["ready_candidate_ids"], recovered)

    def test_failed_maintenance_step_allows_new_observation_and_extraction(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        source_id = candidate["source_id"]
        row = endpoint.snapshot["context"]["sources"][source_id]
        endpoint.snapshot["sources"] = [row]
        for page in endpoint.jobs.values():
            for job in page["jobs"]:
                for step in job["steps"]:
                    step["conclusion"] = "failure"
        endpoint.control["commit_sha"] = "c" * 40
        endpoint.runtime.update({"master_sha": "c" * 40, "run_id": 103, "job_id": 104})
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        fetched, extracted = [], []
        content = "A new verified observation may proceed without accepting a failed receipt."

        def fetch(source_row, _):
            fetched.append(source_row["id"])
            return {
                "status": "VERIFIED_CHANGED", "complete": True,
                "normalized_content": content, "final_url": source_row["url"],
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }

        with patch.object(knowledge_domains, "select_revalidation",
                          return_value=[{"source_id": source_id}]), \
                patch.object(knowledge_domains, "observe_source", return_value=[]):
            result = knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": fetch,
                 "extract": lambda source_row, *_: extracted.append(source_row["id"]) or {
                     "status": "CONTINUE", "candidates": [],
                 }},
                endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(fetched, [source_id])
        self.assertEqual(extracted, [source_id])
        self.assertEqual(result["maintenance_recovery"], [{
            "source_id": source_id, "statuses": ["FAILED_STEP"],
        }])
        self.assertEqual(result["ready_candidate_ids"], [])
        self.assertEqual(store.load()[1]["candidates"][candidate["candidate_id"]]["state"],
                         "RECOVERABLE")

    def test_maintenance_recovery_outage_allows_read_only_observation(self):
        candidate, _observation, store, endpoint = saved_pending_maintenance_fixture()
        endpoint.snapshot["sources"] = [
            endpoint.snapshot["context"]["sources"][candidate["source_id"]],
        ]
        fetched = []
        with (
            patch.object(knowledge_domains, "select_revalidation",
                         return_value=[{"source_id": candidate["source_id"]}]),
            patch.object(endpoint, "find_comments", side_effect=OSError("unavailable")),
        ):
            result = knowledge_pipeline.run(
                "assisted", store,
                {"fetch_source": lambda source, today: fetched.append(source["id"])},
                endpoint, Clock(), stage="maintenance",
            )
        self.assertEqual(fetched, [candidate["source_id"]])
        self.assertIn(candidate["candidate_id"], result["held_candidate_ids"])
        self.assertEqual(
            result["maintenance_recovery"][0]["statuses"], ["UNAVAILABLE"],
        )

    def test_f002_t03_persisted_curated_candidate_survives_prebatch_interruption(self):
        candidates, _contexts, _shared, store, endpoint, provider = \
            saved_semantic_fixture()
        candidate_id = candidates[0]["candidate_id"]
        inference_calls = provider.calls
        with patch.object(
            knowledge_pipeline, "_prepare_and_publish",
            side_effect=RuntimeError("simulated interruption before batch"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                resume_saved_candidates(store, endpoint, provider)

        _, interrupted = store.load()
        self.assertEqual(interrupted["candidates"][candidate_id]["state"], "CURATED")
        self.assertEqual(interrupted["batches"], {})
        resumed = resume_saved_candidates(
            store, endpoint, provider, discover=lambda *_, **__: [],
        )
        self.assertEqual(resumed["status"], "BATCH_PREPARED", resumed)
        self.assertEqual(provider.calls, inference_calls)

    def test_compatible_historical_curator_receipt_prepares_batch_on_new_master(self):
        candidates, _contexts, _shared, store, endpoint, provider = saved_semantic_fixture()
        ident = candidates[0]["candidate_id"]
        old_master = endpoint.runtime["master_sha"]
        old_context = endpoint.snapshot["context"]
        new_master = "c" * 40
        policy_identity = old_context["policy_identity"]
        workflow_blob = old_context["workflow_blob_sha"]
        endpoint.committed_receipt_policy_binding = lambda master: {
            "workflow_blob_sha": workflow_blob, "policy_identity": policy_identity,
        } if master == old_master else self.fail("unexpected historical commit")
        endpoint.control["commit_sha"] = new_master
        endpoint.runtime.update({"master_sha": new_master, "run_id": 301, "job_id": 302})
        endpoint.current_master = new_master
        old_context["master_sha"] = new_master
        old_context["candidate_contexts"][ident]["master_sha"] = new_master
        old_context["today_utc"] = Clock()().date().isoformat()
        old_context["candidate_contexts"][ident]["today_utc"] = old_context["today_utc"]
        calls = provider.calls

        result = resume_saved_candidates(store, endpoint, provider)

        self.assertEqual(result["status"], "BATCH_PREPARED", result)
        self.assertEqual(provider.calls, calls)
        batch = store.load()[1]["batches"][result["batch_id"]]
        self.assertEqual(batch["base"], new_master)
        self.assertEqual(batch["items"][0]["receipt_master_sha"], old_master)
        self.assertEqual(batch["items"][0]["policy_identity"], policy_identity)
        self.assertEqual(store.load()[1]["candidates"][ident]["state"], "BATCHED")

        # The next split run starts without the previous run's scoped context.
        # Rebuild it through the real bounded maintenance and handoff path.
        import tempfile
        from pathlib import Path
        import knowledge_github
        context = endpoint.snapshot["context"]
        source_id = candidates[0]["source_id"]
        snapshot = copy.deepcopy(context["source_snapshots"][source_id])
        row = context["sources"][source_id]
        endpoint.snapshot["sources"] = [row]
        context["candidate_contexts"] = {}
        context["source_snapshots"] = {}
        context["receipts"] = {}
        endpoint.runtime.update({"run_id": 401, "job_id": 402})
        endpoint.pipeline_snapshot = lambda: endpoint.snapshot
        fetches = []
        def fetch(source_row, _today):
            fetches.append(source_row["id"])
            return copy.deepcopy(snapshot)
        with patch.object(knowledge_domains, "select_revalidation", return_value=[]), \
                patch.object(knowledge_domains, "observe_source", return_value=[]):
            maintenance_result = knowledge_pipeline.run(
                "assisted", store, {"fetch_source": fetch}, endpoint, Clock(),
                stage="maintenance",
            )
        self.assertEqual(fetches, [source_id])
        self.assertNotIn(ident, maintenance_result["held_candidate_ids"])
        binding = context["candidate_contexts"][ident]
        self.assertEqual(binding["master_sha"], new_master)
        self.assertTrue(knowledge_pipeline._staged_evidence_matches(
            candidates[0], binding, context,
        ))
        payload = {
            "schema_version": 1, "repository": REPOSITORY,
            "run_id": endpoint.runtime["run_id"], "run_attempt": endpoint.runtime["run_attempt"],
            **{field: context[field] for field in (
                "master_sha", "workflow_blob_sha", "control_epoch",
                "context_digest", "policy_identity",
            )},
            "candidate_contexts": {
                ident: knowledge_github._scope_handoff_binding(candidates[0], binding),
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "handoff.json"
            knowledge_github._write_candidate_handoff(
                path, knowledge_github._fit_handoff_payload(payload),
            )
            context["candidate_contexts"] = knowledge_github._read_candidate_handoff(
                path, context, endpoint.runtime,
            )
        context["source_snapshots"] = {}
        create_count = len(endpoint.created)
        with patch.object(endpoint, "create_batch", side_effect=AssertionError("duplicate batch")):
            resumed = knowledge_pipeline.run(
                "assisted", store, {
                    "curate": knowledge_curator.curate,
                    "curator_provider": provider,
                    "fetch_source": lambda *_: self.fail("curate must not fetch"),
                }, endpoint, Clock(), stage="curate",
            )
        self.assertEqual(resumed["status"], "BATCH_PREPARED", resumed)
        self.assertEqual(resumed["batch_id"], result["batch_id"])
        self.assertEqual(len(endpoint.created), create_count)
        self.assertEqual(provider.calls, calls)
        self.assertEqual(context["master_sha"], new_master)
        self.assertEqual(context["candidate_contexts"][ident]["master_sha"], old_master)

    def test_epoch2_historical_curator_receipt_authenticates_without_replay(self):
        endpoint = ReceiptEndpoint()
        candidate = receipt_candidate()
        candidate["candidate_id"] = (
            "e12441d86a6098d9c2dada7c9d941fde73ead0845881c8389777f4737161c655"
        )
        old_master = "289e91d47138888b5c6642fd72601e395e2cfac9"
        current_master = "c534cab79400a36f5d40043897629ad688ec7c83"
        old_workflow_blob = "13afc5685dbfd793c36f189bdd4ef55bdcfb7549"
        current_workflow_blob = "84d31b356e1dbf433bcfee1c57d31a56475fd146"
        old_policy_identity = "ac063fcd99bdb91f0241b4ffcc2e59a5aa793bd5a6c2658b84b1a99a70fadad8"
        current_policy_identity = "bbae2c1726f96a8e2d12705482fd0eb423a0869e87edaac2f6ab6b7751758b9e"
        old_reservation_id = (
            "54885dbfcfd2d2a66f6680cd8842e0a83cc0f3b61858e60968bf26a35edca358"
        )
        current_reservation_id = (
            "c89c2bc890f61c6c47da4f94a416b662e74bb8670bb3089c5575d4a54a56d156"
        )
        old_context_digest = "5d1bc3dd87e6706281732b930ae993135810cf4d840c4200dceb8cbb547ac7ed"
        current_context_digest = "616bc67d542f91a0f244199362bfbbce50e918362a240531ef02e2a89b1ae43f"
        base_authority = receipt_authority()
        old_authority = {
            **base_authority,
            "master_sha": old_master,
            "workflow_blob_sha": old_workflow_blob,
            "control_epoch": 2,
        }
        current_authority = {
            **base_authority,
            "master_sha": current_master,
            "workflow_blob_sha": current_workflow_blob,
            "control_epoch": 4,
        }
        current_context = {
            **receipt_context(candidate),
            "master_sha": current_master,
            "workflow_blob_sha": current_workflow_blob,
            "control_epoch": 4,
            "context_digest": current_context_digest,
            "policy_identity": current_policy_identity,
            "verified_evidence": copy.deepcopy(candidate["evidence"]),
        }
        endpoint.committed_maintenance_bindings[old_master] = {
            "control_epoch": 2,
            "writer_authority": "pipeline",
            "pipeline_mode": "assisted",
            "workflow_blob_sha": old_workflow_blob,
            "policy_identity": old_policy_identity,
        }
        receipts_and_authorities = (
            (
                old_reservation_id, old_authority, old_context_digest,
                old_workflow_blob, old_policy_identity, 48438480282, 148783534928,
            ),
            (
                current_reservation_id, current_authority, current_context_digest,
                current_workflow_blob, current_policy_identity, 50275690214, 155068909714,
            ),
        )
        reservations = {}
        for (
            reservation_id, issuer, context_digest, workflow, policy,
            run_id, job_id,
        ) in receipts_and_authorities:
            receipt = curator_decision_receipt(
                candidate,
                reservation_id=reservation_id,
                master_sha=issuer["master_sha"],
                workflow_blob_sha=workflow,
                control_epoch=issuer["control_epoch"],
                policy_identity=policy,
                context_digest=context_digest,
                run_id=run_id,
                job_id=job_id,
            )
            pointer = knowledge_state.publish_receipt(receipt, endpoint, issuer)
            endpoint.attest(receipt)
            reservations[reservation_id] = {
                "reservation_id": reservation_id,
                "candidate_id": candidate["candidate_id"],
                "kind": "curator",
                "provider": receipt["provider"],
                "model": receipt["model"],
                "status": "CONSUMED",
                "pointer": pointer,
            }

        before_recovery_posts = endpoint.post_count
        old_result = knowledge_state.recover_receipt_with_pointer(
            candidate,
            old_reservation_id,
            {**current_context, "reservation_id": old_reservation_id},
            endpoint,
            current_authority,
            reservation=reservations[old_reservation_id],
        )
        current_result = knowledge_state.recover_receipt_with_pointer(
            candidate,
            current_reservation_id,
            {**current_context, "reservation_id": current_reservation_id},
            endpoint,
            current_authority,
            reservation=reservations[current_reservation_id],
        )

        self.assertEqual(old_result["status"], "STALE_AUTHENTICATED", old_result)
        self.assertEqual(old_result["receipt"]["control_epoch"], 2)
        self.assertEqual(current_result["status"], "AUTHENTICATED", current_result)
        self.assertEqual(current_result["receipt"]["control_epoch"], 4)
        self.assertEqual(endpoint.post_count, before_recovery_posts)
        original_binding = copy.deepcopy(
            endpoint.committed_maintenance_bindings[old_master],
        )
        for field, value, expected_status in (
            ("control_epoch", 3, "UNAUTHENTICATED"),
            ("writer_authority", "manual", "UNAVAILABLE"),
            ("pipeline_mode", "stopped", "UNAVAILABLE"),
            ("workflow_blob_sha", "b" * 40, "UNAUTHENTICATED"),
            ("policy_identity", "b" * 64, "UNAUTHENTICATED"),
        ):
            with self.subTest(field=field):
                endpoint.committed_maintenance_bindings[old_master] = {
                    **original_binding,
                    field: value,
                }
                invalid_history = knowledge_state.recover_receipt_with_pointer(
                    candidate,
                    old_reservation_id,
                    {**current_context, "reservation_id": old_reservation_id},
                    endpoint,
                    current_authority,
                    reservation=reservations[old_reservation_id],
                )
                self.assertEqual(
                    invalid_history["status"], expected_status, invalid_history,
                )
        endpoint.committed_maintenance_bindings.pop(old_master)
        unavailable_history = knowledge_state.recover_receipt_with_pointer(
            candidate,
            old_reservation_id,
            {**current_context, "reservation_id": old_reservation_id},
            endpoint,
            current_authority,
            reservation=reservations[old_reservation_id],
        )
        self.assertEqual(unavailable_history["status"], "UNAVAILABLE")

        wrong_evidence_context = {**current_context, "verified_evidence": []}
        unauthenticated_evidence = knowledge_state.recover_receipt_with_pointer(
            candidate,
            old_reservation_id,
            {**wrong_evidence_context, "reservation_id": old_reservation_id},
            endpoint,
            current_authority,
            reservation=reservations[old_reservation_id],
        )
        self.assertEqual(
            unauthenticated_evidence["status"], "UNAUTHENTICATED",
        )

    def test_f002_t06_missing_receipt_holds_only_candidate_without_inference(self):
        candidates, _contexts, _shared, store, endpoint, provider = \
            saved_semantic_fixture(("c" * 64, "d" * 64))
        missing_id = candidates[0]["candidate_id"]
        missing_comment_id = next(
            comment_id for (issue, comment_id), comment in endpoint.comments.items()
            if issue == 77 and missing_id in comment["body"]
        )
        del endpoint.comments[(77, missing_comment_id)]
        inference_calls = provider.calls

        result = resume_saved_candidates(store, endpoint, provider)

        self.assertIn(missing_id, result["held_candidate_ids"])
        self.assertEqual(result["status"], "BATCH_PREPARED", result)
        _, state = store.load()
        self.assertEqual(state["candidates"][missing_id]["state"], "CURATED")
        self.assertEqual(provider.calls, inference_calls)
        batch_ids = {
            item["candidate_id"]
            for item in state["batches"][result["batch_id"]]["items"]
        }
        self.assertEqual(batch_ids, {candidates[1]["candidate_id"]})

    def test_f002_t07_changed_evidence_policy_or_revision_never_inherits_receipt(self):
        for changed_field in ("evidence", "policy", "revision"):
            with self.subTest(changed_field=changed_field):
                candidates, _contexts, _shared, store, endpoint, provider = \
                    saved_semantic_fixture()
                candidate_id = candidates[0]["candidate_id"]
                if changed_field == "revision":
                    head, state = store.load()
                    old = state["candidates"][candidate_id]
                    revised = copy.deepcopy(old)
                    revised["revision"] += 1
                    revised["proposed"]["en"] = "Changed revision must not inherit approval."
                    revised["provenance"]["parent_revision_digest"] = revision_digest(old)
                    state["candidates"][candidate_id] = revised
                    store.commit(head, state)
                else:
                    candidate_context = endpoint.snapshot["context"][
                        "candidate_contexts"
                    ][candidate_id]
                    if changed_field == "policy":
                        candidate_context["policy_identity"] = "0" * 64
                    else:
                        candidate_context["verified_evidence"] = []
                        candidate_context["evidence_digest"] = hashlib.sha256(
                            canonical([]),
                        ).hexdigest()
                inference_calls = provider.calls

                result = resume_saved_candidates(store, endpoint, provider)

                self.assertIn(candidate_id, result["held_candidate_ids"])
                _, state = store.load()
                self.assertEqual(state["candidates"][candidate_id]["state"], "CURATED")
                self.assertEqual(provider.calls, inference_calls)
                self.assertNotIn(candidate_id, {
                    item["candidate_id"]
                    for batch in state["batches"].values()
                    for item in batch.get("items", [])
                })

    def test_f002_t09_t10_terminal_candidates_are_not_re_evaluated(self):
        for state_value in ("MERGED", "PUBLISHED", "REJECTED", "EXHAUSTED"):
            with self.subTest(state=state_value):
                candidates, _contexts, _shared, store, endpoint, provider = \
                    saved_semantic_fixture()
                candidate_id = candidates[0]["candidate_id"]
                head, state = store.load()
                state["candidates"][candidate_id]["state"] = state_value
                store.commit(head, state)
                inference_calls = provider.calls
                curator_calls = []

                def should_not_curate(*args):
                    curator_calls.append(args[0]["candidate_id"])
                    return knowledge_curator.curate(*args)

                result = knowledge_pipeline.run(
                    "assisted",
                    store,
                    {
                        "discover_candidates": lambda *_, **__: [],
                        "curate": should_not_curate,
                        "curator_provider": provider,
                    },
                    endpoint,
                    Clock(),
                )

                self.assertNotIn(candidate_id, curator_calls)
                self.assertEqual(provider.calls, inference_calls)
                self.assertEqual(result["ready_candidate_ids"], [])
                _, final_state = store.load()
                self.assertEqual(final_state["candidates"][candidate_id]["state"], state_value)
                self.assertEqual(final_state["batches"], {})

    def test_f002_t11_quota_unknown_does_not_block_receipt_only_resume(self):
        candidates, _contexts, _shared, store, endpoint, provider = \
            saved_semantic_fixture()
        candidate_id = candidates[0]["candidate_id"]
        head, state = store.load()
        state["budgets"]["curator"]["reconciliation_required"] = True
        store.commit(head, state)
        inference_calls = provider.calls

        result = resume_saved_candidates(store, endpoint, provider)

        self.assertEqual(result["status"], "BATCH_PREPARED", result)
        self.assertIn(candidate_id, result["ready_candidate_ids"])
        self.assertEqual(provider.calls, inference_calls)

    def test_f002_t12_dependency_component_over_limit_is_kept_whole(self):
        candidates, _contexts, _shared, store, endpoint, provider = \
            saved_semantic_fixture(
                ("c" * 64, "d" * 64),
                dependencies={"c" * 64: ["d" * 64]},
            )
        inference_calls = provider.calls
        actual_plan = knowledge_batch.plan_batch

        with patch.object(
            knowledge_batch, "plan_batch",
            side_effect=lambda ready, context: actual_plan(ready, context, limit=1),
        ):
            result = resume_saved_candidates(store, endpoint, provider)

        self.assertEqual(result["status"], "NO_ELIGIBLE_COMPONENTS", result)
        self.assertNotIn("batch_id", result)
        self.assertEqual(
            set(result["held_candidate_ids"]),
            {candidate["candidate_id"] for candidate in candidates},
        )
        _, state = store.load()
        self.assertEqual(state["batches"], {})
        self.assertEqual(
            {ident for ident, value in state["candidates"].items()
             if value["state"] == "CURATED"},
            {candidate["candidate_id"] for candidate in candidates},
        )
        self.assertEqual(provider.calls, inference_calls)

    def test_f002_t13_materialization_recovery_replans_saved_candidate(self):
        candidates, _contexts, _shared, store, endpoint, provider = \
            saved_semantic_fixture()
        candidate_id = candidates[0]["candidate_id"]
        inference_calls = provider.calls
        with patch.object(
            knowledge_domains, "materialize_group",
            side_effect=ValueError("temporary materialization conflict"),
        ):
            first = resume_saved_candidates(store, endpoint, provider)
        self.assertEqual(first["status"], "NO_ELIGIBLE_COMPONENTS", first)
        _, first_state = store.load()
        self.assertEqual(first_state["candidates"][candidate_id]["state"], "CURATED")
        self.assertEqual(first_state["batches"], {})

        second = resume_saved_candidates(store, endpoint, provider)
        self.assertEqual(second["status"], "BATCH_PREPARED", second)
        self.assertEqual(provider.calls, inference_calls)
        _, final_state = store.load()
        self.assertEqual(final_state["candidates"][candidate_id]["state"], "BATCHED")

    def test_f002_t14_bad_receipt_does_not_block_unrelated_valid_candidate(self):
        candidates, _contexts, _shared, store, endpoint, provider = \
            saved_semantic_fixture(("c" * 64, "d" * 64))
        invalid_id = candidates[0]["candidate_id"]
        comment_id = next(
            comment_id for (issue, comment_id), comment in endpoint.comments.items()
            if issue == 77 and invalid_id in comment["body"]
        )
        comment = endpoint.comments[(77, comment_id)]
        receipt = knowledge_state._parse_comment_body(comment["body"])
        receipt["context_digest"] = "0" * 64
        comment["body"] = knowledge_state._comment_body(receipt)
        inference_calls = provider.calls

        result = resume_saved_candidates(store, endpoint, provider)

        self.assertIn(invalid_id, result["held_candidate_ids"])
        self.assertEqual(result["status"], "BATCH_PREPARED", result)
        _, state = store.load()
        self.assertEqual(state["candidates"][invalid_id]["state"], "CURATED")
        batch_ids = {
            item["candidate_id"]
            for item in state["batches"][result["batch_id"]]["items"]
        }
        self.assertEqual(batch_ids, {candidates[1]["candidate_id"]})
        self.assertEqual(provider.calls, inference_calls)

    def test_state_ref_update_is_fenced_after_commit_creation(self):
        endpoint = FencedGitEndpoint()
        backend = GitStateBackend(endpoint)
        head, state = backend.load()
        state["migration"]["source_cursors"]["fixture"] = {"cursor": 1}

        with self.assertRaisesRegex(ValueError, "live_control_changed_before_state_write"):
            knowledge_pipeline._FencedStore(
                backend,
                endpoint,
                7,
                endpoint.runtime_context(),
            ).commit(head, state)

        self.assertEqual(endpoint.ref_updates, [])
        self.assertEqual(endpoint.state_head, "a" * 40)

    def test_empty_discovery_still_revalidates_due_sources(self):
        endpoint = PipelineEndpoint(sources=[source("fixture-source")])
        store = CountingStore()
        calls = []

        def fetch_source(row, today):
            calls.append(("fetch", row["id"], today))
            return {
                "status": "UNAVAILABLE",
                "error": "network_or_io_error",
            }

        def maintain(candidate, observation, context, *args):
            calls.append(("maintain", candidate["operation_kind"]))
            return publish_maintenance(
                endpoint, candidate, observation, context, args[-1],
            )

        providers = {
            "discover_candidates": lambda *_, **__: [],
            "fetch_source": fetch_source,
            "maintain": maintain,
        }

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=lambda pointer, *_: endpoint.receipts[pointer["comment_id"]],
        ):
            result = knowledge_pipeline.run(
                "assisted", store, providers, endpoint, Clock(),
            )

        self.assertEqual(result["discovered"], 0)
        self.assertEqual(result["due_count"], 1)
        self.assertEqual(result["suppressed"], 1)
        self.assertEqual(calls[0], ("fetch", "fixture-source", "2026-12-05"))
        self.assertEqual(calls[1], ("maintain", "SUPPRESS"))

    def test_run_requeues_persisted_recoverable_candidate_without_discovery(self):
        candidate = make_candidate()
        candidate["state"] = "RECOVERABLE"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        store = CountingStore(state)
        endpoint = PipelineEndpoint()
        calls = []

        result = knowledge_pipeline.run(
            "assisted",
            store,
            {
                "discover_candidates": lambda *_, **__: [],
                "curate": lambda value, *_: calls.append(value["candidate_id"])
                    or {"state": "WAIT_QUOTA", "candidate": value},
            },
            endpoint,
            Clock(),
        )

        self.assertEqual(calls, [candidate["candidate_id"]])
        self.assertEqual(result["held_candidate_ids"], [candidate["candidate_id"]])

    def test_run_accepts_authenticated_receipt_from_prior_invocation(self):
        candidate = make_candidate()
        candidate["state"] = "RECOVERABLE"
        context = make_context(candidate)
        context["candidate_contexts"] = {
            candidate["candidate_id"]: copy.deepcopy(context),
        }
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        store = CountingStore(state)
        endpoint = PipelineEndpoint()
        endpoint.snapshot["context"] = copy.deepcopy(context)
        endpoint.runtime["run_id"] = 202
        prior_result = make_curator_result(candidate, context)
        authentication = []

        def authenticate_prior(pointer, bound_candidate, receipt_context, _endpoint, authority):
            authentication.append((receipt_context, authority))
            self.assertEqual(bound_candidate["candidate_id"], candidate["candidate_id"])
            self.assertEqual(pointer, prior_result["pointer"])
            return prior_result["decision"]

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_prior,
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [],
                    "curate": lambda *_: copy.deepcopy(prior_result),
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(result["ready_candidate_ids"], [candidate["candidate_id"]])
        self.assertEqual(authentication[0][0]["reservation_id"], "2" * 64)
        self.assertEqual(authentication[0][1]["run_id"], 101)
        self.assertEqual(authentication[0][1]["run_attempt"], 1)
        self.assertEqual(authentication[0][1]["job_id"], 102)

    def test_pipeline_receipt_check_uses_real_prior_run_authentication(self):
        candidate = receipt_candidate()
        candidate["state"] = "CURATED"
        context = receipt_context(candidate)
        authority = receipt_authority()
        decision = curator_decision_receipt(
            candidate, run_id=201, run_attempt=1, job_id=202,
        )
        endpoint = ReceiptEndpoint()
        pointer = knowledge_state.publish_receipt(decision, endpoint, authority)
        endpoint.attest(decision)
        result = {
            "authenticated": True,
            "state": "CURATED",
            "candidate": candidate,
            "decision": decision,
            "pointer": pointer,
        }

        self.assertTrue(knowledge_pipeline._candidate_result(
            candidate, result, context, {}, endpoint, authority,
        ))

        endpoint.runs[201]["run_attempt"] = 2
        self.assertFalse(knowledge_pipeline._candidate_result(
            candidate, result, context, {}, endpoint, authority,
        ))

    def test_authenticated_maintenance_receipt_is_summarized_and_batched(self):
        endpoint = PipelineEndpoint(sources=[source("fixture-source")])
        endpoint.snapshot["context"]["practices"] = {}
        store = CountingStore()
        batch_calls = []

        def maintain(candidate, observation, context, *args):
            return publish_maintenance(
                endpoint, candidate, observation, context, args[-1],
            )

        def capture_batch(ready, context):
            batch_calls.append((copy.deepcopy(ready), copy.deepcopy(context)))
            return {"status": "NO_ELIGIBLE_COMPONENTS"}

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=lambda pointer, *_: endpoint.receipts[pointer["comment_id"]],
        ), patch(
            "knowledge_batch.plan_batch",
            side_effect=capture_batch,
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [],
                    "fetch_source": lambda *_: {
                        "status": "UNAVAILABLE",
                        "error": "network_or_io_error",
                    },
                    "maintain": maintain,
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(len(batch_calls), 1, result)
        ready, context = batch_calls[0]
        candidate = ready[0]
        self.assertEqual(candidate["type"], "SOURCE_UPDATE")
        self.assertEqual(candidate["state"], "READY")
        wrapper = context["receipts"][candidate["candidate_id"]]
        self.assertTrue(wrapper["authenticated"])
        self.assertEqual(wrapper["decision"]["kind"], "MAINTENANCE")
        self.assertEqual(result["receipts"], [{
            "candidate_id": candidate["candidate_id"],
            "kind": "MAINTENANCE",
            "issue_number": wrapper["pointer"]["issue_number"],
            "comment_id": wrapper["pointer"]["comment_id"],
            "receipt_sha256": wrapper["pointer"]["receipt_sha256"],
        }])

    def test_quota_exhausted_semantic_work_does_not_block_suppression(self):
        endpoint = PipelineEndpoint(sources=[source("fixture-source")])
        store = CountingStore()
        semantic = make_candidate()
        semantic["state"] = "VALIDATED"
        maintenance_calls = []

        def maintain(candidate, observation, context, *args):
            maintenance_calls.append(candidate["operation_kind"])
            return publish_maintenance(
                endpoint, candidate, observation, context, args[-1],
            )

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=lambda pointer, *_: endpoint.receipts[pointer["comment_id"]],
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [semantic],
                    "fetch_source": lambda *_: {
                        "status": "UNAVAILABLE",
                        "error": "network_or_io_error",
                    },
                    "maintain": maintain,
                    "curate": lambda candidate, *_: {
                        "state": "RECOVERABLE",
                        "candidate": candidate,
                        "reason": "WAIT_QUOTA",
                        "wait_reason": "curator_daily_limit",
                    },
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(maintenance_calls, ["SUPPRESS"])
        self.assertEqual(result["suppressed"], 1)
        self.assertEqual(result["quota_holds"], 1)
        self.assertEqual(result["curator_holds"], [{
            "candidate_id": semantic["candidate_id"],
            "reason": "WAIT_QUOTA",
            "wait_reason": "curator_daily_limit",
        }])

    def test_recoverable_quota_reason_is_reported_without_publication(self):
        candidate = make_candidate()
        candidate["state"] = "RECOVERABLE"
        state = empty_state()
        state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        result = knowledge_pipeline.run(
            "assisted", CountingStore(state),
            {"curate": lambda value, *_: {
                "state": "RECOVERABLE", "candidate": value,
                "reason": "WAIT_QUOTA", "wait_reason": "curator_daily_limit",
            }},
            PipelineEndpoint(), Clock(),
        )
        self.assertEqual(result["status"], "WAIT_QUOTA")
        self.assertEqual(result["quota_holds"], 1)
        self.assertEqual(result["publication"], "NOT_ATTEMPTED")
        self.assertEqual(result["curator_holds"], [{
            "candidate_id": candidate["candidate_id"],
            "reason": "WAIT_QUOTA", "wait_reason": "curator_daily_limit",
        }])

    def test_curator_hold_reasons_are_distinguished_without_leaking_arbitrary_text(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        for reason, expected in (
            ("context_invalid", "context_invalid"),
            ("prompt_unavailable", "prompt_unavailable"),
            ("receipt_lookup_unavailable", "receipt_lookup_unavailable"),
            ("technical_recovery_exhausted", "technical_recovery_exhausted"),
            ("curator_route_unavailable", "curator_route_unavailable"),
            ("curator_routes_unavailable", "curator_routes_unavailable"),
            ("untrusted provider response with credentials", "curation_not_eligible"),
            ({"untrusted": "object"}, "curation_not_eligible"),
        ):
            with self.subTest(reason=reason):
                state = empty_state()
                state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
                result = knowledge_pipeline.run(
                    "assisted", CountingStore(state),
                    {"curate": lambda value, *_: {
                        "state": "RECOVERABLE", "candidate": value, "reason": reason,
                    }},
                    PipelineEndpoint(), Clock(),
                )
                self.assertEqual(result["quota_holds"], 0)
                self.assertEqual(result["curator_holds"], [{
                    "candidate_id": candidate["candidate_id"], "reason": expected,
                }])
                self.assertEqual(
                    result["held_candidate_ids"], [candidate["candidate_id"]],
                )
                self.assertEqual(result["quota_holds"], 0)
                self.assertEqual(result["publication"], "NOT_ATTEMPTED")

    def test_unknown_quota_wait_detail_is_redacted(self):
        result = {"quota_holds": 0, "curator_holds": [], "held_candidate_ids": []}
        knowledge_pipeline._curator_hold(result, "a" * 64, {
            "state": "RECOVERABLE", "reason": "WAIT_QUOTA",
            "wait_reason": "untrusted provider error",
        })
        self.assertEqual(result["quota_holds"], 1)
        self.assertEqual(result["curator_holds"][0]["wait_reason"], "quota_unavailable")

    def test_maintenance_authenticated_flag_without_receipt_is_not_suppression_proof(self):
        endpoint = PipelineEndpoint(sources=[source("fixture-source")])
        result = knowledge_pipeline.run(
            "assisted",
            CountingStore(),
            {
                "discover_candidates": lambda *_, **__: [],
                "fetch_source": lambda *_: {
                    "status": "UNAVAILABLE",
                    "error": "network_or_io_error",
                },
                "maintain": lambda candidate, *_: {
                    "authenticated": True,
                    "candidate": candidate,
                },
            },
            endpoint,
            Clock(),
        )
        self.assertEqual(result["suppressed"], 0)
        self.assertTrue(result["held_candidate_ids"])

    def test_maintenance_receipt_authenticates_with_candidate_observation_bindings(self):
        endpoint = ReceiptPipelineEndpoint(sources=[source("fixture-source")])
        store = CountingStore()

        def maintain(candidate, observation, context, _store, receipt_endpoint, _clock, authority):
            receipt = knowledge_domains.maintenance_receipt(
                candidate, observation, context, authority,
            )
            pointer = knowledge_state.publish_receipt(
                receipt, receipt_endpoint, authority,
            )
            endpoint.attest(receipt)
            return {"candidate": copy.deepcopy(candidate), "pointer": pointer}

        result = knowledge_pipeline.run(
            "assisted",
            store,
            {
                "discover_candidates": lambda *_, **__: [],
                "fetch_source": lambda *_: {
                    "status": "UNAVAILABLE",
                    "error": "network_or_io_error",
                },
                "maintain": maintain,
            },
            endpoint,
            Clock(),
        )

        self.assertEqual(result["suppressed"], 1)
        self.assertEqual(result["receipts"][0]["kind"], "MAINTENANCE")

    def test_due_source_limit_carries_unprocessed_sources(self):
        endpoint = PipelineEndpoint(sources=[source(f"source-{n:02d}") for n in range(12)])
        result = knowledge_pipeline.run(
            "offline", CountingStore(), {}, endpoint, Clock(),
        )
        self.assertEqual(len(result["due_source_ids"]), 10)
        selected = set(result["due_source_ids"])
        self.assertEqual(
            result["due_carry"],
            sorted({f"source-{n:02d}" for n in range(12)} - selected),
        )
        self.assertEqual(result["fetches"], 0)

    def test_attestation_step_identity_requires_exact_run_attempt_and_job(self):
        expected = {
            "repository": REPOSITORY,
            "master_sha": "e" * 40,
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "workflow_blob_sha": "f" * 40,
            "run_id": 101,
            "run_attempt": 2,
            "job_id": 102,
            "step_name": "Curate and attest decision",
            "step_conclusion": "success",
        }
        self.assertTrue(knowledge_pipeline.attestation_identity_matches(
            expected, expected,
        ))
        for field, wrong in (
            ("run_attempt", 1),
            ("job_id", 103),
            ("step_name", "Curate"),
            ("step_conclusion", "failure"),
            ("workflow_blob_sha", "0" * 40),
        ):
            with self.subTest(field=field):
                actual = dict(expected, **{field: wrong})
                self.assertFalse(knowledge_pipeline.attestation_identity_matches(
                    actual, expected,
                ))

    def test_missing_proof_holds_only_affected_candidate(self):
        endpoint = PipelineEndpoint(sources=[])
        store = CountingStore()
        accepted = make_candidate(candidate_id="a" * 64)
        held = make_candidate(candidate_id="b" * 64)
        accepted["state"] = held["state"] = "VALIDATED"
        contexts = {
            accepted["candidate_id"]: make_context(accepted),
            held["candidate_id"]: make_context(held),
        }
        endpoint.snapshot["context"]["candidate_contexts"] = contexts
        for field in (
            "sources", "targets", "practices", "generation", "audit",
            "selection_registry", "source_snapshots", "today_utc",
        ):
            endpoint.snapshot["context"][field] = copy.deepcopy(
                contexts[accepted["candidate_id"]][field],
            )

        def curate(candidate, *_):
            result = make_curator_result(candidate, contexts[candidate["candidate_id"]])
            if candidate["candidate_id"] == held["candidate_id"]:
                result["authenticated"] = False
                result["state"] = "RECOVERABLE"
                result.pop("decision", None)
            return result

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [accepted, held],
                    "curate": curate,
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(result["ready_candidate_ids"], ["a" * 64])
        self.assertEqual(result["held_candidate_ids"], ["b" * 64])

    def test_curator_authenticated_flag_without_matching_receipt_digest_is_held(self):
        endpoint = PipelineEndpoint(sources=[])
        store = CountingStore()
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        context = make_context(candidate)
        forged = make_curator_result(candidate, context)
        forged["decision"]["verdict"] = "REJECT"

        result = knowledge_pipeline.run(
            "assisted",
            store,
            {
                "discover_candidates": lambda *_, **__: [candidate],
                "curate": lambda *_: forged,
            },
            endpoint,
            Clock(),
        )

        self.assertEqual(result["ready_candidate_ids"], [])
        self.assertEqual(result["held_candidate_ids"], [candidate["candidate_id"]])

    def test_receipt_api_rejection_blocks_assisted_batch_preparation(self):
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        context = make_context(candidate)
        context["candidate_contexts"] = {
            candidate["candidate_id"]: copy.deepcopy(context),
        }
        context["receipts"] = {}
        store = CountingStore()
        endpoint = BatchPipelineEndpoint(context, store)
        endpoint.control = control_snapshot(mode="assisted")
        endpoint.runtime["pipeline_mode"] = "assisted"
        curated = make_curator_result(candidate, context)
        curated["candidate"]["state"] = "CURATED"

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=ValueError("receipt_proof_rejected"),
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [candidate],
                    "curate": lambda *_: copy.deepcopy(curated),
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(result["ready_candidate_ids"], [])
        self.assertEqual(result["held_candidate_ids"], [candidate["candidate_id"]])
        self.assertIsNone(endpoint.plan)

    def test_authenticated_reject_is_not_reported_as_a_ready_candidate(self):
        accepted = make_candidate(candidate_id="a" * 64)
        rejected = make_candidate(
            candidate_id="b" * 64,
            en="Do not adopt this unsupported claim.",
            ja="この裏付けのない主張を採択しない。",
            scope="Independent rejected candidate.",
        )
        accepted["state"] = rejected["state"] = "VALIDATED"
        contexts = {
            item["candidate_id"]: make_context(item)
            for item in (accepted, rejected)
        }
        context = copy.deepcopy(contexts[accepted["candidate_id"]])
        context["candidate_contexts"] = contexts
        context["receipts"] = {}
        store = CountingStore()
        endpoint = BatchPipelineEndpoint(context, store)
        endpoint.control = control_snapshot(mode="assisted")
        endpoint.runtime["pipeline_mode"] = "assisted"
        curated = {
            accepted["candidate_id"]: make_curator_result(
                accepted, contexts[accepted["candidate_id"]],
            ),
            rejected["candidate_id"]: make_curator_result(
                rejected, contexts[rejected["candidate_id"]], verdict="REJECT",
            ),
        }
        curated[accepted["candidate_id"]]["candidate"]["state"] = "CURATED"
        curated[rejected["candidate_id"]]["state"] = "REJECTED"
        curated[rejected["candidate_id"]]["candidate"]["state"] = "REJECTED"

        def authenticate(pointer, candidate, *_):
            result = curated[candidate["candidate_id"]]
            if pointer != result["pointer"]:
                raise ValueError("fixture_receipt_pointer")
            return result["decision"]

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate,
        ):
            result = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [accepted, rejected],
                    "curate": lambda candidate, *_: curated[candidate["candidate_id"]],
                },
                endpoint,
                Clock(),
            )

        self.assertEqual(
            result["ready_candidate_ids"], [accepted["candidate_id"]], result,
        )
        self.assertEqual(result["held_candidate_ids"], [rejected["candidate_id"]])

    def test_empty_eligible_set_has_truthful_nonpublication_summary(self):
        endpoint = PipelineEndpoint(sources=[])
        result = knowledge_pipeline.run(
            "assisted",
            CountingStore(),
            {"discover_candidates": lambda *_, **__: []},
            endpoint,
            Clock(),
        )
        self.assertEqual(result["status"], "NO_ELIGIBLE_CANDIDATES")
        self.assertNotEqual(result["status"], "PUBLISHED")
        self.assertEqual(result["publication"], "NOT_ATTEMPTED")

    def test_autonomous_ready_candidate_requires_exact_validation_merge_and_publication(self):
        result, store, endpoint = self._run_autonomous_flow()

        self.assertEqual(result["status"], "PUBLISHED", result)
        self.assertEqual(result["publication"], "PUBLISHED")
        self.assertEqual(result["manifest_sha256"], endpoint.verified_manifest)
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)
        self.assertEqual(
            store.load()[1]["batches"][endpoint.plan["batch_id"]]["status"],
            "PUBLISHED",
        )
        state = store.load()[1]
        resumed = knowledge_pipeline.resume(
            state["batches"][endpoint.plan["batch_id"]], endpoint, store,
        )
        self.assertEqual(resumed["status"], "PUBLISHED")
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)

    def test_verified_run_identity_is_preserved_when_publication_is_recorded(self):
        def setup(endpoint):
            endpoint.publication_results = [
                {"status": "NOT_FOUND"},
                {"manifest_sha256": endpoint.verified_manifest, "run_id": 909, "run_attempt": 2},
            ]

        result, store, endpoint = self._run_autonomous_flow(endpoint_setup=setup)
        self.assertEqual(result["status"], "PUBLISHED")
        row = store.load()[1]["batches"][endpoint.plan["batch_id"]]
        self.assertEqual((row["published_run_id"], row["published_run_attempt"]), (909, 2))

    def test_autonomous_publication_rebases_fence_to_verified_merge_commit(self):
        def advance_master_on_merge(endpoint):
            original_merge = endpoint.merge_batch

            def merge_and_advance(*args, **kwargs):
                result = original_merge(*args, **kwargs)
                endpoint.control["commit_sha"] = "c" * 40
                return result

            endpoint.merge_batch = merge_and_advance
            endpoint.reconcile_effect = lambda operation: (
                {"status": "RECONCILED"} if operation == "merge" else None
            )

        result, _, endpoint = self._run_autonomous_flow(
            endpoint_setup=advance_master_on_merge,
        )

        self.assertEqual(result["status"], "PUBLISHED")
        self.assertEqual(endpoint.dispatch_calls, 1)

    def test_assisted_prepares_batch_without_merge_or_publication(self):
        result, store, endpoint = self._run_autonomous_flow(mode="assisted")

        self.assertEqual(result["status"], "BATCH_PREPARED")
        self.assertEqual(result["publication"], "NOT_ATTEMPTED")
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)
        batch = store.load()[1]["batches"][endpoint.plan["batch_id"]]
        self.assertEqual(batch["status"], "PREPARED")

    def _assisted_merged_fixture(self):
        result, store, endpoint = self._run_autonomous_flow(mode="assisted")
        self.assertEqual(result["status"], "BATCH_PREPARED")
        batch_id = result["batch_id"]
        batch = store.load()[1]["batches"][batch_id]
        # Model the Owner's external merge, not a pipeline merge request.
        endpoint.canonical_merge_result = {
            "status": "MERGED", "ancestor": True, "base": batch["base"],
            "batch_id": batch_id, "tree_digest": batch["expected_tree"],
            "receipt_digest": batch["file_digests"][batch["receipt_path"]],
            "record_digests": batch["record_digests"], "merge_sha": "c" * 40,
        }
        # The corrective code merge has already advanced master past adoption.
        endpoint.control["commit_sha"] = endpoint.current_master = "d" * 40
        endpoint.runtime["master_sha"] = "d" * 40
        endpoint.snapshot["context"]["master_sha"] = "d" * 40
        endpoint.snapshot["sources"] = []
        endpoint.verify_assisted_publication = Mock(return_value={
            "manifest_sha256": "8" * 64, "build_date": "2026-12-05",
            "run_id": 901, "run_attempt": 1,
        })
        return batch_id, store, endpoint

    def test_assisted_settles_historical_owner_merge_and_replay_is_idempotent(self):
        batch_id, store, endpoint = self._assisted_merged_fixture()
        providers = {
            "curate": lambda *_: self.fail("settled candidate invoked inference"),
            "fetch_source": lambda *_: self.fail("unexpected source fetch"),
            "discover_candidates": lambda *_, **__: [],
        }
        result = knowledge_pipeline.run(
            "assisted", store, providers, endpoint, Clock(), stage="curate",
        )
        self.assertEqual(result["assisted_reconciliations"][0]["status"], "PUBLISHED", result)
        state = store.load()[1]
        batch = state["batches"][batch_id]
        self.assertEqual(batch["status"], "PUBLISHED")
        self.assertEqual(batch["merge_sha"], "c" * 40)
        self.assertEqual(batch["published_run_id"], 901)
        self.assertEqual(batch["publication_manifest_sha256"], "8" * 64)
        self.assertTrue(all(state["candidates"][item["candidate_id"]]["state"] == "MERGED"
                            for item in batch["items"]))
        before = store.load()
        endpoint.verify_assisted_publication.reset_mock()
        again = knowledge_pipeline.run(
            "assisted", store, providers, endpoint, Clock(), stage="curate",
        )
        self.assertNotIn("assisted_reconciliations", again)
        self.assertEqual(store.load(), before)
        endpoint.verify_assisted_publication.assert_not_called()
        self.assertEqual(len(endpoint.created), 1)
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_assisted_unverified_publication_holds_then_retries_without_dispatch(self):
        batch_id, store, endpoint = self._assisted_merged_fixture()
        success = endpoint.verify_assisted_publication.return_value
        endpoint.verify_assisted_publication.return_value = {"status": "PUBLICATION_PENDING"}
        result = knowledge_pipeline.run("assisted", store, {}, endpoint, Clock(), stage="curate")
        self.assertEqual(result["status"], "ASSISTED_RECONCILIATION_HOLD")
        self.assertEqual(store.load()[1]["batches"][batch_id]["status"], "MERGED")
        self.assertNotIn("publication_manifest_sha256", store.load()[1]["batches"][batch_id])
        endpoint.verify_assisted_publication.return_value = success
        result = knowledge_pipeline.run("assisted", store, {}, endpoint, Clock(), stage="curate")
        self.assertEqual(result["assisted_reconciliations"][0]["status"], "PUBLISHED", result)
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_assisted_unknown_merge_never_settles_or_dispatches(self):
        batch_id, store, endpoint = self._assisted_merged_fixture()
        endpoint.canonical_merge_result = {"status": "RACE"}
        before = store.load()
        result = knowledge_pipeline.run("assisted", store, {}, endpoint, Clock(), stage="curate")
        self.assertEqual(result["status"], "ASSISTED_RECONCILIATION_HOLD")
        self.assertEqual(store.load(), before)
        self.assertEqual(store.load()[1]["batches"][batch_id]["status"], "PREPARED")
        endpoint.verify_assisted_publication.assert_not_called()
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_lost_merge_response_reconciles_without_repeating_merge(self):
        result, _store, endpoint = self._run_autonomous_flow(
            endpoint_setup=lambda value: setattr(value, "lose_merge_response", True),
        )

        self.assertEqual(result["status"], "PUBLISHED")
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)

    def test_lost_pages_dispatch_response_resumes_without_duplicate_dispatch(self):
        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=lambda value: setattr(value, "lose_dispatch_response", True),
        )

        self.assertEqual(result["status"], "PUBLICATION_PENDING")
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)
        batch = store.load()[1]["batches"][endpoint.plan["batch_id"]]
        resumed = knowledge_pipeline.resume(batch, endpoint, store)
        self.assertEqual(resumed["status"], "PUBLISHED")
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)

    def test_autonomous_stale_prepared_batch_without_merge_is_held(self):
        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=lambda value: setattr(value, "validation_authority", Mock(return_value=None)),
        )
        self.assertEqual(result["status"], "VALIDATION_HELD", result)
        batch_id = result["batch_id"]
        before = copy.deepcopy(store.load()[1]["batches"][batch_id])
        endpoint.control["commit_sha"] = endpoint.current_master = "d" * 40
        endpoint.runtime["master_sha"] = "d" * 40
        endpoint.snapshot["context"]["master_sha"] = "d" * 40
        outcome = knowledge_pipeline.run("autonomous", store, {}, endpoint, Clock(), stage="curate")
        self.assertEqual(outcome["status"], "STALE_BATCH_HOLD", outcome)
        self.assertEqual(store.load()[1]["batches"][batch_id], before)
        self.assertEqual(len(endpoint.created), 1)
        self.assertEqual(endpoint.merge_calls, 0)

    def test_autonomous_lost_merge_settles_prepared_before_new_work(self):
        batch_id, store, endpoint = self._assisted_merged_fixture()
        endpoint.control = control_snapshot(mode="autonomous")
        endpoint.control["commit_sha"] = endpoint.current_master = "d" * 40
        endpoint.runtime.update({"pipeline_mode": "autonomous", "master_sha": "d" * 40})
        providers = {"curate": lambda *_: self.fail("unexpected inference"),
                     "fetch_source": lambda *_: self.fail("unexpected fetch")}
        result = knowledge_pipeline.run("autonomous", store, providers, endpoint, Clock(), stage="curate")
        self.assertEqual(result["publication_reconciliations"][0]["status"], "PUBLISHED", result)
        self.assertEqual(store.load()[1]["batches"][batch_id]["status"], "PUBLISHED")
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_maintenance_quota_reconciliation_status(self):
        for budget in (None, "curator", "extractor"):
            with self.subTest(budget=budget):
                state = empty_state()
                if budget is not None:
                    state["budgets"][budget]["reconciliation_required"] = True
                store = CountingStore(state)
                calls = []
                result = knowledge_pipeline.run(
                    "assisted", store,
                    {"discover_candidates": lambda *_, **__: calls.append("discover") or []},
                    PipelineEndpoint(sources=[]), Clock(), stage="maintenance",
                )
                self.assertEqual(result["quota_reconciliation_required"], budget is not None)
                self.assertEqual(
                    result["status"],
                    "QUOTA_RECONCILIATION_REQUIRED" if budget else "MAINTENANCE_COMPLETE",
                )
                self.assertEqual(calls, [] if budget else ["discover"])

    def test_operational_classification_and_typed_advice_never_grant_authority(self):
        cases = (
            ({"status": "PUBLISHED"}, "NORMAL", "NO_ACTION"),
            ({"status": "MAINTENANCE_COMPLETE", "quota_reconciliation_required": False},
             "NORMAL", "NO_ACTION"),
            ({"status": "MAINTENANCE_STAGED", "quota_reconciliation_required": False},
             "ATTESTATION_PENDING", "WAIT_NEXT_SCHEDULE"),
            ({"status": "HELD", "quota_reconciliation_required": False},
             "CANDIDATE_HELD", "HOLD"),
            ({"status": "MAINTENANCE_COMPLETE", "quota_reconciliation_required": True},
             "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"),
            ({"status": "MAINTENANCE_STAGED", "quota_reconciliation_required": True},
             "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"),
            ({"status": "HELD", "quota_reconciliation_required": True},
             "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"),
            ({"status": "QUOTA_RECONCILIATION_REQUIRED"},
             "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"),
            ({"status": "WAIT_QUOTA"}, "PROVIDER_QUOTA", "WAIT_NEXT_SCHEDULE"),
            ({"status": "DENIED"}, "AUTHORITY_UNPROVEN", "OWNER_REQUIRED"),
            ({"status": "VALIDATION_HELD", "validation_reason": "CI_APPROVAL_REQUIRED"},
             "CI_APPROVAL_REQUIRED", "OWNER_REQUIRED"),
            ({"status": "VALIDATION_HELD", "validation_reason": "CI_FAILURE"},
             "CI_NON_SUCCESS", "OWNER_REQUIRED"),
            ({"status": "STALE_BATCH_HOLD"}, "STALE_BATCH", "OWNER_REQUIRED"),
            ({"status": "MANIFEST_MISMATCH"}, "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"),
            ({"status": "ADAPTER_UNAVAILABLE", "http_status": 503}, "TRANSIENT_API_EVIDENCE", "HOLD"),
            ({"status": "arbitrary-secret"}, "UNKNOWN", "HOLD"),
        )
        for summary, classification, action in cases:
            observation = knowledge_pipeline.operation_status({**summary, "body": "secret"})
            self.assertEqual((observation["classification"], observation["action"]),
                             (classification, action))
            self.assertNotIn("secret", json.dumps(observation))
            self.assertFalse(observation["effect_authorized"])
            proposal = {"schema_version": 1, "classification": classification, "action": action}
            self.assertFalse(knowledge_pipeline.validate_operation_advice(observation, proposal)["effect_authorized"])
            for forbidden in ({**proposal, "action": "MERGE"}, {**proposal, "command": "secret"},
                              {**proposal, "classification": "NORMAL"} if classification != "NORMAL"
                              else {**proposal, "schema_version": True}):
                with self.assertRaises(ValueError):
                    knowledge_pipeline.validate_operation_advice(observation, forbidden)
        rate = knowledge_pipeline.operation_status(
            {"status": "ADAPTER_UNAVAILABLE"}, {"rate_limit": {"kind": "PRIMARY"}},
        )
        self.assertEqual(rate["action"], "WAIT_NEXT_SCHEDULE")
        rate_with_quota_hold = knowledge_pipeline.operation_status(
            {"status": "MAINTENANCE_COMPLETE", "quota_reconciliation_required": True},
            {"rate_limit": {"kind": "PRIMARY"}},
        )
        self.assertEqual(rate_with_quota_hold["classification"], "API_RATE_LIMIT")
        self.assertEqual(rate_with_quota_hold["action"], "WAIT_NEXT_SCHEDULE")

    def test_run_reconciles_existing_merged_publication_without_new_merge(self):
        _result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=lambda value: setattr(value, "lose_dispatch_response", True),
        )
        batch_id = endpoint.plan["batch_id"]
        self.assertEqual(store.load()[1]["batches"][batch_id]["status"], "MERGED")
        endpoint.runtime["master_sha"] = "c" * 40
        endpoint.snapshot["context"]["master_sha"] = "c" * 40
        result = knowledge_pipeline.run("autonomous", store, {}, endpoint, Clock(), stage="curate")
        self.assertEqual(store.load()[1]["batches"][batch_id]["status"], "PUBLISHED", result)
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)

    def test_repeated_pages_not_found_does_not_dispatch_again(self):
        def keep_run_invisible(endpoint):
            endpoint.publication_results = [
                {"status": "NOT_FOUND"},
                {"status": "NOT_FOUND"},
                {"status": "NOT_FOUND"},
                {"manifest_sha256": endpoint.verified_manifest},
            ]

        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=keep_run_invisible,
        )

        self.assertEqual(result["status"], "PUBLICATION_PENDING", result)
        batch_id = endpoint.plan["batch_id"]
        pending = store.load()[1]["batches"][batch_id]
        intent = pending.get("publication_dispatch")
        self.assertEqual(intent, {
            "merge_sha": "c" * 40,
            "manifest_sha256": endpoint.verified_manifest,
            "build_date": endpoint.publication_date,
            "attempt": 1,
            "run_id": None,
        })
        self.assertEqual(endpoint.dispatch_calls, 1)
        self.assertEqual(endpoint.dispatch_observed_intents, [intent])

        repeated = knowledge_pipeline.resume(pending, endpoint, store)
        self.assertEqual(repeated["status"], "PUBLICATION_PENDING", repeated)
        self.assertEqual(endpoint.dispatch_calls, 1)

        visible = knowledge_pipeline.resume(
            store.load()[1]["batches"][batch_id],
            endpoint,
            store,
        )
        self.assertEqual(visible["status"], "PUBLISHED", visible)
        self.assertEqual(endpoint.dispatch_calls, 1)
        published = store.load()[1]["batches"][batch_id]
        self.assertEqual(published["published_build_date"], endpoint.publication_date)
        self.assertNotIn("publication_dispatch", published)

    def test_dispatch_response_run_id_is_persisted_and_reconciled_directly(self):
        def return_run_id_after_dispatch(endpoint):
            endpoint.dispatch_result = {"workflow_run_id": 909}
            endpoint.publication_results = [
                {"status": "NOT_FOUND"},
                {"status": "IN_PROGRESS"},
            ]

        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=return_run_id_after_dispatch,
        )

        self.assertEqual(result["status"], "PUBLICATION_PENDING", result)
        batch_id = endpoint.plan["batch_id"]
        pending = store.load()[1]["batches"][batch_id]
        self.assertEqual(
            pending["publication_dispatch"]["run_id"],
            909,
        )
        self.assertEqual(endpoint.dispatch_calls, 1)
        self.assertEqual(endpoint.verified_run_ids, [None, 909])

        endpoint.publication_results = [{"status": "NOT_FOUND"}]
        resumed = knowledge_pipeline.resume(pending, endpoint, store)

        self.assertEqual(resumed["status"], "PUBLICATION_PENDING", resumed)
        self.assertEqual(endpoint.dispatch_calls, 1)
        self.assertEqual(endpoint.verified_run_ids[-1], 909)

    def test_visible_terminal_pages_failure_allows_one_new_attempt(self):
        def make_terminal_after_visibility(endpoint):
            endpoint.publication_results = [
                {"status": "NOT_FOUND"},
                {"status": "IN_PROGRESS"},
                {"status": "IN_PROGRESS"},
                {"status": "FAILED"},
                {"status": "NOT_FOUND"},
            ]

        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=make_terminal_after_visibility,
        )
        batch_id = endpoint.plan["batch_id"]
        self.assertEqual(result["status"], "PUBLICATION_PENDING", result)
        self.assertEqual(endpoint.dispatch_calls, 1)
        self.assertEqual(
            endpoint.publication_attempt_calls,
            [(batch_id, "c" * 40)],
        )
        self.assertEqual(
            store.load()[1]["batches"][batch_id]["publication_dispatch"]["attempt"],
            1,
        )

        still_running = knowledge_pipeline.resume(
            store.load()[1]["batches"][batch_id],
            endpoint,
            store,
        )
        self.assertEqual(still_running["status"], "PUBLICATION_PENDING")
        self.assertEqual(endpoint.dispatch_calls, 1)

        retried = knowledge_pipeline.resume(
            store.load()[1]["batches"][batch_id],
            endpoint,
            store,
        )
        self.assertEqual(retried["status"], "PUBLICATION_PENDING", retried)
        self.assertEqual(endpoint.dispatch_calls, 2)
        self.assertEqual(
            endpoint.publication_attempt_calls,
            [(batch_id, "c" * 40), (batch_id, "c" * 40)],
        )
        self.assertEqual(
            store.load()[1]["batches"][batch_id]["publication_dispatch"]["attempt"],
            2,
        )
        endpoint.publication_results = [{"status": "NOT_FOUND"}] * 2
        for _ in range(2):
            delayed = knowledge_pipeline.resume(
                store.load()[1]["batches"][batch_id], endpoint, store,
            )
            self.assertEqual(delayed["status"], "PUBLICATION_PENDING")
            self.assertEqual(endpoint.dispatch_calls, 2)
        endpoint.publication_results = [{"status": "FAILED"}]
        before = store.load()
        capped = knowledge_pipeline.resume(before[1]["batches"][batch_id], endpoint, store)
        self.assertEqual(capped["status"], "HOLD")
        self.assertEqual(capped["reason"], "publication_attempt_limit")
        self.assertEqual(endpoint.dispatch_calls, 2)
        self.assertEqual(store.load(), before)

    def test_extra_dispatch_requires_manual_reconciliation_without_new_post(self):
        def setup(endpoint):
            endpoint.publication_results = [{"status": "NOT_FOUND"}, {"status": "IN_PROGRESS"}]

        _result, store, endpoint = self._run_autonomous_flow(endpoint_setup=setup)
        batch_id = endpoint.plan["batch_id"]
        before = copy.deepcopy(store.load()[1]["batches"][batch_id]["publication_dispatch"])
        endpoint.publication_results = [{"status": "FAILED"}]
        endpoint.publication_dispatch_attempt = lambda *_: before["attempt"] + 2
        result = knowledge_pipeline.resume(store.load()[1]["batches"][batch_id], endpoint, store)
        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(endpoint.dispatch_calls, 1)
        self.assertEqual(store.load()[1]["batches"][batch_id]["publication_dispatch"], before)

    def test_terminal_old_publication_intent_retries_using_current_build_date(self):
        def setup(endpoint):
            endpoint.publication_results = [
                {"status": "NOT_FOUND"}, {"status": "IN_PROGRESS"}, {"status": "FAILED"},
            ]
            endpoint.next_publication_build_date = lambda: "2026-12-06"

        _result, store, endpoint = self._run_autonomous_flow(endpoint_setup=setup)
        batch_id = endpoint.plan["batch_id"]
        result = knowledge_pipeline.resume(store.load()[1]["batches"][batch_id], endpoint, store)
        self.assertEqual(endpoint.dispatch_calls, 2)
        self.assertEqual(endpoint.dispatch_observed_intents[-1]["build_date"], "2026-12-06")
        self.assertIn(result["status"], {"PUBLICATION_PENDING", "PUBLISHED"})

    def test_resume_publishes_pending_publication_with_explicit_runtime(self):
        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=lambda value: setattr(value, "lose_dispatch_response", True),
        )
        self.assertEqual(result["status"], "PUBLICATION_PENDING")
        batch_id = endpoint.plan["batch_id"]
        batch = store.load()[1]["batches"][batch_id]
        # The runtime propagated into resume is the one run() derived and
        # authorized against the control it acted on.
        authorized = knowledge_pipeline._runtime(endpoint, {}, "autonomous")
        # A later unrelated run replaces the ambient runtime context with an
        # untrusted minimal one; only the propagated runtime may finish the work.
        endpoint.runtime = {"repository": REPOSITORY, "run_id": 9001}

        ambient = knowledge_pipeline.resume(batch, endpoint, store)

        self.assertEqual(ambient["status"], "HOLD", ambient)
        self.assertEqual(ambient["reason"], "pipeline_not_authorized")
        self.assertEqual(endpoint.dispatch_calls, 1)

        propagated = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )

        self.assertEqual(propagated["status"], "PUBLISHED", propagated)
        self.assertEqual(propagated["manifest_sha256"], endpoint.verified_manifest)
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)

    def test_published_batch_reconciles_read_only_after_master_advances(self):
        result, store, endpoint = self._run_autonomous_flow()
        self.assertEqual(result["status"], "PUBLISHED")
        batch_id = endpoint.plan["batch_id"]
        batch = store.load()[1]["batches"][batch_id]
        authorized = knowledge_pipeline._runtime(endpoint, {}, "autonomous")
        # Master advances beyond the verified merge commit of this batch.
        endpoint.current_master = "d" * 40
        endpoint.control["commit_sha"] = "d" * 40
        verified_merge = endpoint.canonical_merge_result
        endpoint.merge_calls = 0
        endpoint.dispatch_calls = 0

        reconciled = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )

        self.assertEqual(reconciled["status"], "PUBLISHED", reconciled)
        self.assertIs(reconciled.get("read_only"), True)
        self.assertEqual(reconciled["manifest_sha256"], endpoint.verified_manifest)
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)
        row = store.load()[1]["batches"][batch_id]
        self.assertEqual(row["status"], "PUBLISHED")
        self.assertEqual(row["publication_manifest_sha256"], endpoint.verified_manifest)

        endpoint.observed_manifest = "0" * 64
        pending = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )
        self.assertEqual(pending["status"], "PUBLICATION_PENDING", pending)
        self.assertEqual(endpoint.dispatch_calls, 0)

        endpoint.canonical_merge_result = {"status": "RACE"}
        alert = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )
        self.assertEqual(alert["status"], "ALERT", alert)
        self.assertEqual(alert["reason"], "master_advanced_race")
        self.assertEqual(endpoint.dispatch_calls, 0)

        # A recorded marker that disagrees with the expected manifest of the
        # verified merge is pending even when the live observation matches.
        endpoint.canonical_merge_result = verified_merge
        endpoint.observed_manifest = endpoint.verified_manifest
        head, state = store.load()
        state["batches"][batch_id]["publication_manifest_sha256"] = "a" * 64
        store.commit(head, state)
        stale_marker = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )
        self.assertEqual(stale_marker["status"], "PUBLICATION_PENDING", stale_marker)
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_resume_settles_owner_manual_historical_publication_on_current_runtime(self):
        batch_id, store, endpoint = self._assisted_merged_fixture()
        batch = knowledge_batch.reconcile_merge(
            store.load()[1]["batches"][batch_id], endpoint, store,
        )
        evidence = {
            "kind": "OWNER_MANUAL_PAGES",
            "manifest_sha256": "8" * 64,
            "build_date": "2026-12-13",
            "run_id": 901,
            "run_attempt": 1,
            "health_run_id": 902,
            "health_run_attempt": 1,
            "artifact_id": 903,
            "artifact_sha256": "7" * 64,
            "pages_workflow_id": 904,
            "health_workflow_id": 905,
        }
        endpoint.control = control_snapshot(
            authority="pipeline", mode="autonomous",
            epoch=batch["control_epoch"],
        )
        endpoint.control["commit_sha"] = "d" * 40
        endpoint.current_master = "d" * 40
        endpoint.runtime.update({
            "master_sha": "d" * 40,
            "mode": "autonomous",
            "pipeline_mode": "autonomous",
            "control_epoch": batch["control_epoch"],
        })
        endpoint.verify_historical_publication = Mock(return_value=evidence)
        runtime = knowledge_pipeline._runtime(endpoint, {}, "autonomous")
        before = copy.deepcopy(store.load()[1])

        result = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=runtime,
        )

        self.assertEqual(result["status"], "PUBLISHED", result)
        self.assertEqual(result["manifest_sha256"], evidence["manifest_sha256"])
        endpoint.verify_historical_publication.assert_called_once_with(
            batch_id, batch["merge_sha"],
        )
        self.assertEqual(endpoint.dispatch_calls, 0)
        after = store.load()[1]
        settled = after["batches"][batch_id]
        self.assertEqual(settled["status"], "PUBLISHED")
        self.assertEqual(settled["merge_sha"], batch["merge_sha"])
        self.assertEqual(settled["items"], before["batches"][batch_id]["items"])
        self.assertEqual(settled["publication_evidence"], evidence)
        self.assertEqual(
            after["candidates"][settled["items"][0]["candidate_id"]]["state"],
            "MERGED",
        )
        replay = knowledge_pipeline.resume(
            settled, endpoint, store, runtime=runtime,
        )
        self.assertEqual(replay["status"], "PUBLISHED", replay)
        self.assertEqual(store.load()[1], after)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_resume_returns_saved_scheduled_publication_without_state_write(self):
        _result, store, endpoint = self._run_autonomous_flow()
        batch_id = endpoint.plan["batch_id"]
        head, state = store.load()
        row = state["batches"][batch_id]
        intent = {
            "merge_sha": row["merge_sha"],
            "manifest_sha256": row["publication_manifest_sha256"],
            "build_date": row["published_build_date"],
            "attempt": 1,
            "run_id": None,
        }
        row["publication_dispatch_history"] = {
            **intent,
            "run_id": None,
        }
        model_variables = self._publication_model_variables()
        identity_sha = self._publication_batch_identity(row)
        payload = {
            "schema_version": 1,
            "repository": REPOSITORY,
            "operation": "reconcile-publication",
            "batch_id": batch_id,
            "batch_identity_sha256": identity_sha,
            "merge_sha": row["merge_sha"],
            "state_head": row["base"],
            "master_sha": endpoint.runtime["master_sha"],
            "control_epoch": row["control_epoch"],
            "dispatch_attempt": intent["attempt"],
            "expected_manifest_sha256": intent["manifest_sha256"],
            "pages_workflow_id": 431989275,
            "pages_run_id": 701,
            "pages_run_attempt": 1,
            "health_workflow_id": 432380094,
            "health_run_id": 702,
            "health_run_attempt": 1,
            "artifact_id": 703,
            "artifact_archive_sha256": "4" * 64,
            "manifest_sha256": endpoint.verified_manifest,
            "build_date": intent["build_date"],
            "model_variables": model_variables,
        }
        evidence = self._scheduled_publication_evidence(payload)
        approval_digest = knowledge_state.publication_approval_digest(payload)
        row.update({
            "publication_manifest_sha256": intent["manifest_sha256"],
            "published_manifest_sha256": evidence["manifest_sha256"],
            "published_build_date": evidence["build_date"],
            "published_run_id": evidence["run_id"],
            "published_run_attempt": evidence["run_attempt"],
            "publication_evidence": {
                **evidence,
                "approval": {
                    "digest": approval_digest,
                    "payload": payload,
                    "owner_id": 5344985,
                    "run_id": 99,
                    "run_attempt": 1,
                    "workflow_id": 100,
                },
            },
        })
        store.commit(head, state)
        before = store.load()
        endpoint.dispatch_calls = 0
        endpoint.runtime.update({
            "master_sha": endpoint.control["commit_sha"],
            "control_epoch": row["control_epoch"],
        })
        runtime = knowledge_pipeline._runtime(endpoint, {}, "autonomous")

        result = knowledge_pipeline.resume(
            row, endpoint, store, runtime=runtime,
        )

        self.assertEqual(result["status"], "PUBLISHED", result)
        self.assertEqual(result["manifest_sha256"], evidence["manifest_sha256"])
        self.assertEqual(store.load(), before)
        self.assertEqual(endpoint.dispatch_calls, 0)
        for field, mutate in (
            ("kind", lambda value: value.update(kind="OWNER_MANUAL_PAGES")),
            ("fields", lambda value: value.update(unexpected=True)),
            (
                "approval_digest",
                lambda value: value["approval"].update(digest="0" * 64),
            ),
        ):
            with self.subTest(field=field):
                tampered_store = InMemoryStore(before[1])
                tampered_row = tampered_store._state["batches"][batch_id]
                mutate(tampered_row["publication_evidence"])
                rejected = knowledge_pipeline.resume(
                    tampered_row, endpoint, tampered_store, runtime=runtime,
                )
                self.assertEqual(rejected["status"], "HOLD", rejected)
                self.assertEqual(endpoint.dispatch_calls, 0)

    def test_autonomous_curate_settles_historical_owner_dispatch_before_new_work(self):
        batch_id, store, endpoint = self._assisted_merged_fixture()
        batch = knowledge_batch.reconcile_merge(
            store.load()[1]["batches"][batch_id], endpoint, store,
        )
        endpoint.control = control_snapshot(
            authority="pipeline", mode="autonomous",
            epoch=batch["control_epoch"],
        )
        endpoint.control["commit_sha"] = "d" * 40
        endpoint.current_master = "d" * 40
        endpoint.runtime.update({
            "master_sha": "d" * 40,
            "mode": "autonomous",
            "pipeline_mode": "autonomous",
            "control_epoch": batch["control_epoch"],
        })
        endpoint.verify_historical_publication = Mock(return_value={
            "kind": "OWNER_MANUAL_PAGES",
            "manifest_sha256": "8" * 64,
            "build_date": "2026-12-13",
            "run_id": 901,
            "run_attempt": 1,
            "health_run_id": 902,
            "health_run_attempt": 1,
            "artifact_id": 903,
            "artifact_sha256": "7" * 64,
            "pages_workflow_id": 904,
            "health_workflow_id": 905,
        })

        result = knowledge_pipeline.run(
            "autonomous", store, {
                "curate": lambda *_: self.fail("settlement must precede inference"),
                "discover_candidates": lambda *_, **__: [],
                "fetch_source": lambda *_: self.fail("settlement must not fetch"),
            }, endpoint, Clock(), stage="curate",
        )

        self.assertEqual(
            result["publication_reconciliations"][0]["status"], "PUBLISHED",
            result,
        )
        self.assertEqual(store.load()[1]["batches"][batch_id]["status"], "PUBLISHED")
        endpoint.verify_historical_publication.assert_called_once_with(
            batch_id, batch["merge_sha"],
        )
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_pr74_historical_evidence_settles_exact_batch_without_external_writes(self):
        fixture_path = (
            Path(__file__).parent / "fixtures" / "knowledge-publication"
            / "pr74-historical.json"
        )
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        batch = fixture["batch"]
        state = empty_state()
        state["batches"][batch["batch_id"]] = copy.deepcopy(batch)
        for candidate in fixture["candidates"]:
            state["candidates"][candidate["candidate_id"]] = copy.deepcopy(candidate)
        store = InMemoryStore(state)
        endpoint = PipelineEndpoint(authority="pipeline", mode="autonomous")
        endpoint.control = control_snapshot(
            authority="pipeline", mode="autonomous", epoch=4,
        )
        endpoint.control["commit_sha"] = "f" * 40
        endpoint.current_master = "f" * 40
        endpoint.runtime.update({
            "master_sha": "f" * 40,
            "control_epoch": 4,
            "event": "schedule",
            "mode": "autonomous",
            "pipeline_mode": "autonomous",
        })
        receipt_path = f"adoptions/{batch['batch_id']}.json"
        endpoint.canonical_merge = Mock(return_value={
            "status": "MERGED",
            "ancestor": True,
            "base": batch["base"],
            "batch_id": batch["batch_id"],
            "tree_digest": batch["expected_tree"],
            "receipt_digest": batch["file_digests"][receipt_path],
            "record_digests": copy.deepcopy(batch["record_digests"]),
            "merge_sha": batch["merge_sha"],
        })
        endpoint.verify_historical_publication = Mock(
            return_value=fixture["publication_evidence"],
        )
        endpoint.dispatch_calls = 0
        original_receipts = copy.deepcopy(batch["items"])
        original_candidates = {
            ident: copy.deepcopy(state["candidates"][ident])
            for ident in state["candidates"]
        }
        runtime = knowledge_pipeline._runtime(endpoint, {}, "autonomous")

        tampered = copy.deepcopy(batch)
        tampered["pr_number"] += 1
        rejected_identity = knowledge_pipeline.resume(
            tampered, endpoint, store, runtime=runtime,
        )
        self.assertEqual(rejected_identity["reason"], "PUBLICATION_STATE_CONFLICT")
        endpoint.verify_historical_publication.assert_not_called()

        epoch_store = InMemoryStore(state)
        endpoint.control = control_snapshot(
            authority="pipeline", mode="autonomous", epoch=5,
        )
        endpoint.control["commit_sha"] = "f" * 40
        endpoint.runtime["control_epoch"] = 5
        epoch_runtime = knowledge_pipeline._runtime(
            endpoint, {}, "autonomous",
        )
        epoch_conflict = knowledge_pipeline.resume(
            batch, endpoint, epoch_store, runtime=epoch_runtime,
        )
        self.assertEqual(
            epoch_conflict["reason"], "PUBLICATION_AUTHORIZATION_DENIED",
        )
        endpoint.control = control_snapshot(
            authority="pipeline", mode="autonomous", epoch=4,
        )
        endpoint.control["commit_sha"] = "f" * 40
        endpoint.runtime["control_epoch"] = 4

        competing_store = InMemoryStore(state)

        def evidence_after_competing_state_write(*_args):
            current_head, competing = competing_store.load()
            competing["migration"]["report"]["adopted_identities"] += 1
            competing_store.commit(current_head, competing)
            return fixture["publication_evidence"]

        endpoint.verify_historical_publication.side_effect = (
            evidence_after_competing_state_write
        )
        race = knowledge_pipeline.resume(
            batch, endpoint, competing_store, runtime=runtime,
        )
        self.assertEqual(race["reason"], "PUBLICATION_STATE_CONFLICT")
        self.assertEqual(
            competing_store.load()[1]["batches"][batch["batch_id"]]["status"],
            "MERGED",
        )
        endpoint.verify_historical_publication.reset_mock(side_effect=True)
        endpoint.verify_historical_publication.return_value = (
            fixture["publication_evidence"]
        )

        commit = store.commit

        def commit_then_lose_response(expected_head, updated_state):
            commit(expected_head, updated_state)
            raise RuntimeError("simulated lost commit response")

        with patch.object(store, "commit", side_effect=commit_then_lose_response):
            result = knowledge_pipeline.resume(
                batch, endpoint, store, runtime=runtime,
            )

        self.assertEqual(result["status"], "PUBLISHED", result)
        self.assertEqual(result["manifest_sha256"],
                         fixture["publication_evidence"]["manifest_sha256"])
        settled_state = store.load()[1]
        settled = settled_state["batches"][batch["batch_id"]]
        self.assertEqual(settled["status"], "PUBLISHED")
        self.assertEqual(settled["merge_sha"], batch["merge_sha"])
        self.assertEqual(settled["items"], original_receipts)
        self.assertEqual(
            settled["publication_evidence"], fixture["publication_evidence"],
        )
        for candidate_id, candidate in original_candidates.items():
            self.assertEqual(
                settled_state["candidates"][candidate_id], candidate,
            )
        self.assertEqual(endpoint.dispatch_calls, 0)
        dispatch_conflict_store = InMemoryStore(state)
        conflict_head, conflict_state = dispatch_conflict_store.load()
        conflict_state["batches"][batch["batch_id"]]["publication_dispatch"] = {
            "merge_sha": batch["merge_sha"],
            "manifest_sha256": "a" * 64,
            "build_date": "2026-12-13",
            "attempt": 1,
            "run_id": None,
        }
        dispatch_conflict_store.commit(conflict_head, conflict_state)
        conflicted_batch = dispatch_conflict_store.load()[1]["batches"][
            batch["batch_id"]
        ]
        dispatch_conflict = knowledge_pipeline.resume(
            conflicted_batch, endpoint, dispatch_conflict_store,
            runtime=runtime,
        )
        self.assertEqual(
            dispatch_conflict["reason"], "PUBLICATION_STATE_CONFLICT",
        )
        self.assertEqual(
            dispatch_conflict_store.load()[1]["batches"][batch["batch_id"]][
                "status"
            ],
            "MERGED",
        )
        self.assertEqual(endpoint.dispatch_calls, 0)
        endpoint.verify_historical_publication.assert_called_once_with(
            batch["batch_id"], batch["merge_sha"],
        )
        replay = knowledge_pipeline.resume(
            settled, endpoint, store, runtime=runtime,
        )
        self.assertTrue(replay.get("idempotent"))
        endpoint.verify_historical_publication.assert_called_once()
        self.assertEqual(endpoint.dispatch_calls, 0)
        corrupted = copy.deepcopy(settled_state)
        corrupted["batches"][batch["batch_id"]]["publication_evidence"][
            "artifact_sha256"
        ] = "not-a-digest"
        with self.assertRaisesRegex(
            ValueError, "batch_publication_evidence_digest",
        ):
            knowledge_state.validate_state(corrupted)

    def test_published_row_without_manifest_backfills_after_verification(self):
        result, store, endpoint = self._run_autonomous_flow()
        self.assertEqual(result["status"], "PUBLISHED")
        batch_id = endpoint.plan["batch_id"]
        head, state = store.load()
        row = state["batches"][batch_id]
        row.pop("publication_manifest_sha256")
        row.pop("published_build_date")
        store.commit(head, state)
        endpoint.dispatch_calls = 0
        result = knowledge_pipeline.resume(
            row, endpoint, store,
            runtime=knowledge_pipeline._runtime(endpoint, {}, "autonomous"),
        )
        self.assertEqual(result["status"], "PUBLISHED", result)
        self.assertEqual(
            store.load()[1]["batches"][batch_id]["publication_manifest_sha256"],
            endpoint.verified_manifest,
        )
        self.assertEqual(endpoint.dispatch_calls, 0)
        head, state = store.load()
        row = state["batches"][batch_id]
        row.pop("publication_manifest_sha256")
        row.pop("published_build_date")
        store.commit(head, state)
        endpoint.publication_results = [{"status": "NOT_FOUND"}]
        pending = knowledge_pipeline.resume(
            row, endpoint, store,
            runtime=knowledge_pipeline._runtime(endpoint, {}, "autonomous"),
        )
        self.assertEqual(pending["status"], "PUBLICATION_PENDING")
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_unmarked_published_manifest_reconciles_read_only_after_master_advances(self):
        result, store, endpoint = self._run_autonomous_flow()
        self.assertEqual(result["status"], "PUBLISHED")
        batch_id = endpoint.plan["batch_id"]
        head, state = store.load()
        batch = state["batches"][batch_id]
        batch["status"] = "MERGED"
        batch.pop("publication_manifest_sha256", None)
        batch.pop("published_build_date", None)
        store.commit(head, state)
        authorized = knowledge_pipeline._runtime(endpoint, {}, "autonomous")
        endpoint.current_master = "d" * 40
        endpoint.control["commit_sha"] = "d" * 40
        endpoint.merge_calls = 0
        endpoint.dispatch_calls = 0

        reconciled = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )

        self.assertEqual(reconciled["status"], "PUBLISHED", reconciled)
        self.assertIs(reconciled.get("read_only"), True)
        self.assertEqual(reconciled["manifest_sha256"], endpoint.verified_manifest)
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)
        persisted = store.load()[1]["batches"][batch_id]
        self.assertEqual(persisted["status"], "MERGED")
        self.assertNotIn("publication_manifest_sha256", persisted)

        endpoint.observed_manifest = "0" * 64
        pending = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )
        self.assertEqual(pending["status"], "PUBLICATION_PENDING", pending)
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

        endpoint.canonical_merge_result = {"status": "RACE"}
        alert = knowledge_pipeline.resume(
            batch, endpoint, store, runtime=authorized,
        )
        self.assertEqual(alert["status"], "ALERT", alert)
        self.assertEqual(alert["reason"], "master_advanced_race")
        self.assertEqual(endpoint.merge_calls, 0)
        self.assertEqual(endpoint.dispatch_calls, 0)

    def test_exact_manifest_mismatch_never_marks_batch_published(self):
        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=lambda value: setattr(value, "observed_manifest", "0" * 64),
        )

        self.assertEqual(result["status"], "MANIFEST_MISMATCH")
        self.assertEqual(endpoint.merge_calls, 1)
        self.assertEqual(endpoint.dispatch_calls, 1)
        batch = store.load()[1]["batches"][endpoint.plan["batch_id"]]
        self.assertEqual(batch["status"], "MERGED")

    def test_dispatch_waits_for_pages_run_to_become_visible(self):
        def delay_first_post_dispatch_read(endpoint):
            verify = endpoint.verify_publication
            reads = 0

            def eventually_visible(batch_id, build_date=None):
                nonlocal reads
                reads += 1
                if reads == 2:
                    return {"status": "NOT_FOUND"}
                return verify(batch_id, build_date=build_date)

            endpoint.verify_publication = eventually_visible

        result, store, endpoint = self._run_autonomous_flow(
            endpoint_setup=delay_first_post_dispatch_read,
        )

        self.assertEqual(result["status"], "PUBLICATION_PENDING", result)
        self.assertEqual(endpoint.dispatch_calls, 1)

        batch = store.load()[1]["batches"][endpoint.plan["batch_id"]]
        resumed = knowledge_pipeline.resume(batch, endpoint, store)

        self.assertEqual(resumed["status"], "PUBLISHED", resumed)
        self.assertEqual(endpoint.dispatch_calls, 1)

    def test_unknown_quota_reconciliation_is_a_safe_hold(self):
        state = empty_state()
        state["budgets"]["curator"]["reconciliation_required"] = True
        endpoint = PipelineEndpoint(sources=[])
        store = CountingStore(state)
        calls = []
        result = knowledge_pipeline.run(
            "assisted",
            store,
            {"discover_candidates": lambda *_, **__: calls.append("discover") or [],
             "curate": lambda *_: calls.append("curate")},
            endpoint,
            Clock(),
        )
        self.assertEqual(result["status"], "QUOTA_RECONCILIATION_REQUIRED")
        self.assertEqual(calls, [])
        self.assertTrue(store.load()[1]["budgets"]["curator"]["reconciliation_required"])

    def test_unauthorized_trigger_stops_before_candidate_provider(self):
        endpoint = PipelineEndpoint(sources=[])
        endpoint.runtime.update({
            "event": "workflow_dispatch",
            "actor": "untrusted-user",
            "triggering_actor": "untrusted-user",
        })
        calls = []
        result = knowledge_pipeline.run(
            "assisted",
            CountingStore(),
            {"discover_candidates": lambda *_, **__: calls.append("discover") or []},
            endpoint,
            Clock(),
        )
        self.assertEqual(result["status"], "DENIED")
        self.assertEqual(calls, [])

    def test_stale_master_context_stops_before_curation_or_writes(self):
        endpoint = PipelineEndpoint(sources=[])
        endpoint.snapshot["context"]["master_sha"] = "0" * 40
        store = CountingStore()
        calls = []
        result = knowledge_pipeline.run(
            "assisted",
            store,
            {
                "discover_candidates": lambda *_, **__: calls.append("discover") or [],
                "curate": lambda *_: calls.append("curate"),
            },
            endpoint,
            Clock(),
        )
        self.assertEqual(result["status"], "CONTEXT_STALE")
        self.assertEqual(calls, [])
        self.assertEqual(store.commit_calls, 0)

    def test_changed_policy_holds_candidate_without_writing(self):
        endpoint = PipelineEndpoint(sources=[])
        store = CountingStore()
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        context = make_context(candidate)
        result = make_curator_result(candidate, context)
        result["decision"]["policy_identity"] = "0" * 64
        providers = {
            "discover_candidates": lambda *_, **__: [candidate],
            "curate": lambda *_: result,
        }

        output = knowledge_pipeline.run(
            "assisted", store, providers, endpoint, Clock(),
        )

        self.assertEqual(output["ready_candidate_ids"], [])
        self.assertEqual(output["held_candidate_ids"], [candidate["candidate_id"]])
        self.assertEqual(store.load()[1]["batches"], {})

    def test_receipt_digest_mismatch_alone_holds_the_candidate(self):
        endpoint = PipelineEndpoint(sources=[])
        store = CountingStore()
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        context = make_context(candidate)
        patch_shared_snapshot_context(endpoint, candidate, context)

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            ready = knowledge_pipeline.run(
                "assisted",
                CountingStore(),
                {
                    "discover_candidates": lambda *_, **__: [candidate],
                    "curate": lambda *_: make_curator_result(candidate, context),
                },
                endpoint,
                Clock(),
            )
        self.assertEqual(ready["ready_candidate_ids"], [candidate["candidate_id"]])
        self.assertEqual(ready["held_candidate_ids"], [])

        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        mismatch = make_curator_result(candidate, context)
        mismatch["pointer"]["receipt_sha256"] = "f" * 64
        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            output = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [candidate],
                    "curate": lambda *_: mismatch,
                },
                endpoint,
                Clock(),
            )
        self.assertEqual(output["ready_candidate_ids"], [])
        self.assertEqual(output["held_candidate_ids"], [candidate["candidate_id"]])
        self.assertEqual(store.load()[1]["batches"], {})

    def test_policy_identity_mismatch_holds_even_with_self_consistent_pointer(self):
        endpoint = PipelineEndpoint(sources=[])
        store = CountingStore()
        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        context = make_context(candidate)
        patch_shared_snapshot_context(endpoint, candidate, context)

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            control = knowledge_pipeline.run(
                "assisted",
                CountingStore(),
                {
                    "discover_candidates": lambda *_, **__: [candidate],
                    "curate": lambda *_: make_curator_result(candidate, context),
                },
                endpoint,
                Clock(),
            )
        self.assertEqual(control["ready_candidate_ids"], [candidate["candidate_id"]])
        self.assertEqual(control["held_candidate_ids"], [])

        candidate = make_candidate()
        candidate["state"] = "VALIDATED"
        mutated = make_curator_result(candidate, context)
        mutated["decision"]["policy_identity"] = "0" * 64
        mutated["pointer"]["receipt_sha256"] = (
            hashlib.sha256(canonical(mutated["decision"])).hexdigest()
        )
        self.assertNotEqual(
            mutated["decision"]["policy_identity"], context["policy_identity"],
        )
        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            output = knowledge_pipeline.run(
                "assisted",
                store,
                {
                    "discover_candidates": lambda *_, **__: [candidate],
                    "curate": lambda *_: mutated,
                },
                endpoint,
                Clock(),
            )
        self.assertEqual(output["ready_candidate_ids"], [])
        self.assertEqual(output["held_candidate_ids"], [candidate["candidate_id"]])
        self.assertEqual(store.load()[1]["batches"], {})

    def test_provider_exception_does_not_block_independent_candidate(self):
        endpoint = PipelineEndpoint(sources=[])
        candidates, contexts = two_validated_candidates(endpoint)

        def curate(candidate, *_):
            if candidate["candidate_id"] == "c" * 64:
                raise OSError("secret provider payload must stay private")
            return make_curator_result(candidate, contexts[candidate["candidate_id"]])

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            result = knowledge_pipeline.run(
                "assisted", CountingStore(),
                {"discover_candidates": lambda *_, **__: candidates, "curate": curate},
                endpoint, Clock(),
            )
        serialized = json.dumps(result, sort_keys=True)
        self.assertEqual(result["ready_candidate_ids"], ["d" * 64])
        self.assertEqual(result["held_candidate_ids"], ["c" * 64])
        self.assertNotIn("secret provider payload", serialized)

    def test_state_read_failure_is_candidate_local(self):
        endpoint = PipelineEndpoint(sources=[])
        candidates, contexts = two_validated_candidates(endpoint)

        class FlakyStore(CountingStore):
            completed_commit = False
            failed_once = False

            def commit(self, expected_head, state):
                result = super().commit(expected_head, state)
                self.completed_commit = True
                return result

            def load(self):
                if not self.failed_once and self.completed_commit:
                    self.failed_once = True
                    raise OSError("simulated state read failure")
                return super().load()

        store = FlakyStore()

        def curate(candidate, *_):
            return make_curator_result(
                candidate, contexts[candidate["candidate_id"]],
            )

        with patch(
            "knowledge_state.authenticate_receipt",
            side_effect=authenticate_pipeline_fixture,
        ):
            try:
                result = knowledge_pipeline.run(
                    "assisted", store,
                    {"discover_candidates": lambda *_, **__: candidates, "curate": curate},
                    endpoint, Clock(),
                )
            except OSError:
                self.fail("an isolated state-read failure must hold only that candidate")

        self.assertEqual(result["ready_candidate_ids"], ["c" * 64])
        self.assertEqual(result["held_candidate_ids"], ["d" * 64])
        self.assertEqual(store.failed_once, True)

    def test_lost_effect_response_rechecks_control_before_reconciliation(self):
        endpoint = PipelineEndpoint(sources=[])
        control_reads = []
        original_control = endpoint.read_master_control
        endpoint.read_master_control = lambda: (
            control_reads.append(1) or original_control()
        )
        reconciled = []

        def reconciler(operation):
            reconciled.append(operation)
            return {"status": "RECONCILED"}

        endpoint.reconcile_effect = reconciler

        def applied_but_lost():
            raise OSError("simulated lost response after the external write")

        result = knowledge_pipeline.execute_fenced_effect(
            endpoint,
            expected_epoch=7,
            operation="state_write",
            runtime=endpoint.runtime_context(),
            effect=applied_but_lost,
        )

        self.assertEqual(result["status"], "RECONCILED")
        self.assertIsNone(result.get("value"))
        self.assertEqual(reconciled, ["state_write"])
        self.assertEqual(len(control_reads), 2)

    def test_lost_effect_with_changed_control_cannot_be_reported_reconciled(self):
        endpoint = PipelineEndpoint(sources=[])
        endpoint.reconcile_effect = lambda _operation: {"status": "RECONCILED"}

        def applied_then_control_changed():
            endpoint.control["commit_sha"] = "a" * 40
            raise OSError("lost response")

        result = knowledge_pipeline.execute_fenced_effect(
            endpoint,
            expected_epoch=7,
            operation="state_write",
            runtime=endpoint.runtime_context(),
            effect=applied_then_control_changed,
        )

        self.assertEqual(result["status"], "RECONCILE_REQUIRED")

    def test_receipt_endpoint_b_writes_receipts_while_control_reads_endpoint_a(self):
        control_reads = []
        control_snapshot_a = control_snapshot(epoch=7)

        class ControlEndpointA:
            def read_master_control(self):
                control_reads.append(1)
                return copy.deepcopy(control_snapshot_a)

        control_a = ControlEndpointA()
        receipt_endpoint_b = ReceiptEndpoint()
        value = receipt_candidate()
        authority = receipt_authority()
        context = receipt_context(value)
        receipt = curator_decision_receipt(value)
        runtime = PipelineEndpoint(sources=[]).runtime

        # The fence reads live control from control endpoint A; the receipt
        # write and every receipt readback happen on receipt endpoint B.
        fenced = knowledge_pipeline._FencedEndpoint(
            receipt_endpoint_b, 7, runtime, control_endpoint=control_a,
        )
        pointer = knowledge_state.publish_receipt(receipt, fenced, authority)
        receipt_endpoint_b.attest(receipt)

        self.assertEqual(len(control_reads), 2)
        self.assertEqual(pointer["issue_number"], authority["issue_number"])
        self.assertEqual(
            pointer["receipt_sha256"],
            hashlib.sha256(canonical(receipt)).hexdigest(),
        )

        recovered = knowledge_state.recover_receipt_with_pointer(
            value, context["reservation_id"], context, receipt_endpoint_b, authority,
        )

        self.assertEqual(recovered["status"], "AUTHENTICATED")
        self.assertEqual(
            recovered["receipt"]["reservation_id"], context["reservation_id"],
        )
        self.assertEqual(recovered["pointer"], pointer)


if __name__ == "__main__":
    unittest.main()
