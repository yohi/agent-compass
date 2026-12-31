import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import unittest

import knowledge_state
from knowledge_types import canonical
from knowledge_state import (
    GitStateBackend,
    InMemoryStore,
    empty_state,
    reconcile_legacy,
    reserve,
    validate_state,
)
from knowledge_pipeline_fixtures import typed_candidate


def candidate():
    return typed_candidate()


class FakeGitEndpoint:
    def __init__(self, head=None, files=None):
        self.ref = "refs/heads/knowledge-state/v1"
        self.head = head
        self.refs = {} if head is None else {self.ref: head}
        self.trees = {} if head is None else {head: copy.deepcopy(files or {})}
        self.commits = []

    def get_ref(self, ref):
        return self.refs.get(ref)

    def get_tree(self, commit):
        return copy.deepcopy(self.trees[commit])

    def create_commit(self, parent, files):
        sha = hashlib.sha1(f"{parent}:{len(self.commits)}".encode()).hexdigest()
        self.commits.append((parent, copy.deepcopy(files), sha))
        self.trees[sha] = copy.deepcopy(files)
        return sha

    def update_ref(self, ref, expected_sha, new_sha, *, force=False):
        if force or self.refs.get(ref) != expected_sha:
            return False
        self.refs[ref] = new_sha
        return True


class KnowledgeStateTests(unittest.TestCase):
    def test_publication_approval_digest_is_domain_separated_and_exact(self):
        payload = {
            "schema_version": 1,
            "repository": "yohi/agent-compass",
            "operation": "reconcile-publication",
            "batch_id": "a" * 64,
            "batch_identity_sha256": "b" * 64,
            "merge_sha": "c" * 40,
            "state_head": "d" * 40,
            "master_sha": "e" * 40,
            "control_epoch": 4,
            "dispatch_attempt": 2,
            "expected_manifest_sha256": "f" * 64,
            "pages_workflow_id": 431989275,
            "pages_run_id": 52734520691,
            "pages_run_attempt": 1,
            "health_workflow_id": 432380094,
            "health_run_id": 52734798721,
            "health_run_attempt": 1,
            "artifact_id": 18233832384,
            "artifact_archive_sha256": "1" * 64,
            "manifest_sha256": "2" * 64,
            "build_date": "2026-12-30",
            "model_variables": {
                "expected_sha256": "3" * 64,
                "published_sha256": "4" * 64,
                "difference_paths": ["api/v1/model-variables.json"],
                "values_sha256": "5" * 64,
            },
        }

        digest = knowledge_state.publication_approval_digest(payload)

        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(
            digest,
            knowledge_state.publication_approval_digest(dict(reversed(
                list(payload.items()),
            ))),
        )
        changed = copy.deepcopy(payload)
        changed["artifact_id"] += 1
        self.assertNotEqual(
            digest, knowledge_state.publication_approval_digest(changed),
        )
        missing = copy.deepcopy(payload)
        del missing["health_run_attempt"]
        with self.assertRaisesRegex(ValueError, "publication_approval_shape"):
            knowledge_state.publication_approval_digest(missing)

    def test_scheduled_publication_state_preserves_intent_and_actual_manifest(self):
        batch_id = "a" * 64
        row = {
            "batch_id": batch_id,
            "status": "PUBLISHED",
            "merge_sha": "b" * 40,
            "control_epoch": 4,
            "publication_manifest_sha256": "c" * 64,
            "published_manifest_sha256": "d" * 64,
            "published_build_date": "2026-12-30",
            "published_run_id": 52734520691,
            "published_run_attempt": 1,
            "publication_dispatch_history": {
                "merge_sha": "b" * 40,
                "manifest_sha256": "c" * 64,
                "build_date": "2026-12-30",
                "attempt": 2,
                "run_id": None,
            },
        }
        identity_sha = hashlib.sha256(canonical({
            field: row.get(field)
            for field in (
                "batch_id", "base", "head", "pr_number", "items",
                "record_digests", "file_digests", "expected_tree",
                "policy_identity", "control_epoch", "merge_sha",
            )
        })).hexdigest()
        variables = {
            "expected_sha256": "1" * 64,
            "published_sha256": "2" * 64,
            "difference_paths": ["api/v1/model-variables.json"],
            "values_sha256": "3" * 64,
        }
        payload = {
            "schema_version": 1,
            "repository": "yohi/agent-compass",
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
            "pages_run_id": 52734520691,
            "pages_run_attempt": 1,
            "health_workflow_id": 432380094,
            "health_run_id": 52734798721,
            "health_run_attempt": 1,
            "artifact_id": 18233832384,
            "artifact_archive_sha256": "4" * 64,
            "manifest_sha256": "d" * 64,
            "build_date": "2026-12-30",
            "model_variables": variables,
        }
        row["publication_evidence"] = {
            "kind": "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION",
            "manifest_sha256": "d" * 64,
            "expected_manifest_sha256": "c" * 64,
            "build_date": "2026-12-30",
            "run_id": 52734520691,
            "run_attempt": 1,
            "health_run_id": 52734798721,
            "health_run_attempt": 1,
            "artifact_id": 18233832384,
            "artifact_sha256": "4" * 64,
            "pages_workflow_id": 431989275,
            "health_workflow_id": 432380094,
            "model_variables": variables,
            "approval": {
                "digest": knowledge_state.publication_approval_digest(payload),
                "payload": payload,
                "owner_id": 5344985,
                "run_id": 99,
                "run_attempt": 1,
                "workflow_id": 431989275,
            },
        }
        state = empty_state()
        state["batches"][batch_id] = row

        validate_state(state)

        invalid = copy.deepcopy(state)
        invalid["batches"][batch_id]["publication_evidence"][
            "manifest_sha256"
        ] = "c" * 64
        with self.assertRaisesRegex(
            ValueError, "batch_publication_evidence_shape",
        ):
            validate_state(invalid)

        mutations = (
            ("publication_dispatch_history", None),
            ("publication_dispatch_history.manifest_sha256", "e" * 64),
            ("publication_dispatch_history.build_date", "2026-12-29"),
            ("published_manifest_sha256", None),
            ("publication_evidence", None),
        )
        for field, replacement in mutations:
            with self.subTest(field=field):
                corrupted = copy.deepcopy(state)
                target = corrupted["batches"][batch_id]
                if "." in field:
                    outer, inner = field.split(".")
                    target[outer][inner] = replacement
                elif replacement is None:
                    target.pop(field)
                else:
                    target[field] = replacement
                with self.assertRaises(ValueError):
                    validate_state(corrupted)

        mixed_manual = copy.deepcopy(state)
        mixed_evidence = mixed_manual["batches"][batch_id]["publication_evidence"]
        mixed_evidence["kind"] = "OWNER_MANUAL_PAGES"
        for field in ("expected_manifest_sha256", "model_variables", "approval"):
            mixed_evidence.pop(field)
        with self.assertRaises(ValueError):
            validate_state(mixed_manual)

    def setUp(self):
        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        self.state = empty_state()
        self.state["candidates"][candidate()["candidate_id"]] = candidate()

    @staticmethod
    def add_candidate(state):
        state["candidates"][candidate()["candidate_id"]] = candidate()
        return state

    def _completed_extraction_state(self):
        state = empty_state()
        progress = knowledge_state.begin_extraction(state, "agents-md", "a" * 64)
        work = knowledge_state.register_extraction_work(
            state, "agents-md", "a" * 64, 0, 1, "classify",
        )
        attempt = reserve(state, work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": "gemini-3.5-flash-lite",
        }, self.now)
        reservation_id = attempt["reservation_id"]
        state["attempts"][reservation_id]["status"] = "FINISHED"
        state["extraction_work"][work].update(
            disposition="NO_PROPOSAL",
            completed_reservation=reservation_id,
        )
        progress.update(
            cursor=1,
            stage="done",
            status="COMPLETE",
            completed={
                "work_id": work,
                "reservation_id": reservation_id,
                "disposition": "NO_PROPOSAL",
                "chunk_end": 1,
            },
        )
        return state, progress

    def test_semantic_retirement_rejects_malformed_items_and_candidate_ids(self):
        def retired_state(items):
            state = copy.deepcopy(self.state)
            candidate_id = next(iter(state["candidates"]))
            attempt = reserve(state, candidate_id, {
                "kind": "curator",
                "provider": "groq",
                "model": "openai/gpt-oss-120b",
                "purpose": "initial",
            }, self.now)
            reservation_id = attempt["reservation_id"]
            state["attempts"][reservation_id]["status"] = "CONSUMED"

            batch_id = "d" * 64
            master_sha = "c" * 40
            batch = {
                "batch_id": batch_id,
                "status": "RETIRED",
                "base": "a" * 40,
                "head": "b" * 40,
                "pr_number": 78,
                "control_epoch": 4,
                "items": items,
            }
            approval = knowledge_state.semantic_recovery_approval_text(batch, master_sha)
            batch["retirement"] = {
                "master_sha": master_sha,
                "pr_number": 78,
                "head": batch["head"],
                "reason": "owner_comment_closed_unmerged_semantic_branch_deleted",
                "approval_comment_id": 29,
                "approval_sha256": hashlib.sha256(approval.encode()).hexdigest(),
                "retired_reservations": {candidate_id: [reservation_id]},
            }
            state["batches"][batch_id] = batch
            return state

        malformed_values = (
            (None, "batch_semantic_retirement_items"),
            (7, "batch_semantic_retirement_items"),
            (True, "batch_semantic_retirement_items"),
            ([{"candidate_id": [], "decision_kind": "CURATOR"}],
             "batch_semantic_retirement_candidate_id"),
            ([{"candidate_id": {}, "decision_kind": "CURATOR"}],
             "batch_semantic_retirement_candidate_id"),
        )
        for items, error_code in malformed_values:
            with self.subTest(items=items):
                decoded = json.loads(json.dumps(retired_state(items)))
                with self.assertRaisesRegex(ValueError, f"^{error_code}$"):
                    validate_state(decoded)

    def test_extraction_work_reservation_survives_git_roundtrip_without_candidate(self):
        state = empty_state()
        work_id = knowledge_state.register_extraction_work(
            state, "agents-md", "b" * 64, 0, 100, "classify",
        )
        reservation = reserve(
            state, work_id,
            {"kind": "extractor", "provider": "google-ai-studio-free-tier",
             "role": "classify", "model": "gemini-3.5-flash-lite",
             "reservation_id": "f" * 64},
            self.now,
        )
        self.assertEqual(reservation["status"], "RESERVED")
        self.assertEqual(state["candidates"], {})
        restored = GitStateBackend._state_from_tree(GitStateBackend.files_for(state))
        self.assertEqual(restored, state)
        self.assertEqual(restored["extraction_work"][work_id]["attempts"], 1)
        self.assertEqual(restored["attempts"]["f" * 64]["work_id"], work_id)
        with self.assertRaises(ValueError):
            reserve(restored, work_id,
                    {"kind": "extractor", "provider": "google-ai-studio-free-tier",
                     "role": "classify", "model": "gemini-3.5-flash-lite",
                     "reservation_id": "f" * 64},
                    self.now + timedelta(seconds=15))

    def test_extraction_work_identity_and_quota_are_bound_to_stage_and_snapshot(self):
        state = empty_state()
        classify = knowledge_state.register_extraction_work(
            state, "agents-md", "a" * 64, 0, 32, "classify",
        )
        self.assertEqual(classify, knowledge_state.register_extraction_work(
            state, "agents-md", "a" * 64, 0, 32, "classify",
        ))
        self.assertNotEqual(classify, knowledge_state.register_extraction_work(
            state, "agents-md", "b" * 64, 0, 32, "classify",
        ))
        route = {"kind": "extractor", "provider": "google-ai-studio-free-tier",
                 "role": "analyze", "model": "gemini-3.8-flash"}
        with self.assertRaisesRegex(ValueError, "reservation_work_stage"):
            reserve(state, classify, route, self.now)
        self.assertEqual(state["budgets"]["extractor"]["usage"], {})

    def test_work_attempt_count_cannot_be_reset_while_reservations_exist(self):
        state = empty_state()
        work = knowledge_state.register_extraction_work(
            state, "agents-md", "a" * 64, 0, 32, "classify",
        )
        reserve(state, work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": "gemini-3.5-flash-lite",
        }, self.now)
        state["extraction_work"][work]["attempts"] = 0
        with self.assertRaises(ValueError):
            validate_state(state)

    def test_unhashable_attempt_work_reference_raises_value_error(self):
        state = empty_state()
        work = knowledge_state.register_extraction_work(
            state, "agents-md", "a" * 64, 0, 32, "classify",
        )
        attempt = reserve(state, work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": "gemini-3.5-flash-lite",
        }, self.now)
        state["attempts"][attempt["reservation_id"]]["work_id"] = []

        with self.assertRaises(ValueError):
            validate_state(state)

    def test_unhashable_extraction_completion_reference_raises_value_error(self):
        state = empty_state()
        work = knowledge_state.register_extraction_work(
            state, "agents-md", "a" * 64, 0, 32, "classify",
        )
        state["extraction_work"][work].update(
            disposition="NO_PROPOSAL",
            completed_reservation=[],
        )

        with self.assertRaises(ValueError):
            validate_state(state)

    def test_unhashable_progress_completion_references_raise_value_error(self):
        for field in ("work_id", "reservation_id"):
            with self.subTest(field=field):
                state, progress = self._completed_extraction_state()
                state["extraction_progress"]["agents-md"]["completed"][field] = []

                with self.assertRaises(ValueError):
                    validate_state(state)

    def test_progress_completed_chunk_end_rejects_boolean(self):
        state, progress = self._completed_extraction_state()
        progress["completed"]["chunk_end"] = True

        with self.assertRaises(ValueError):
            validate_state(state)

    def test_extraction_progress_roundtrips_and_legacy_ready_is_not_overwritten(self):
        state = empty_state()
        legacy = {"fingerprint": "a" * 64, "cursor": 20, "stage": "ready",
                  "next_cursor": 30, "document_end": False}
        state["migration"]["source_cursors"]["agents-md"] = copy.deepcopy(legacy)
        self.assertIsNone(knowledge_state.begin_extraction(
            state, "agents-md", "a" * 64,
        ))
        self.assertEqual(state["migration"]["source_cursors"]["agents-md"], legacy)
        started = knowledge_state.begin_extraction(state, "agents-md", "b" * 64)
        self.assertIsNone(started)
        self.assertEqual(state["migration"]["source_cursors"]["agents-md"], legacy)

        state["migration"]["source_cursors"]["agents-md"]["stage"] = "done"
        started = knowledge_state.begin_extraction(state, "agents-md", "b" * 64)
        self.assertEqual(started["cursor"], 0)
        self.assertEqual(started["stage"], "classify")
        restored = GitStateBackend._state_from_tree(GitStateBackend.files_for(state))
        self.assertEqual(restored, state)

    def test_extraction_snapshot_eligibility_matches_start_without_mutation(self):
        state = empty_state()
        state["migration"]["source_cursors"] = {
            "done": {"fingerprint": "a" * 64, "cursor": 20, "stage": "done"},
            "ready": {"fingerprint": "a" * 64, "cursor": 20, "stage": "ready"},
            "pending": {"fingerprint": "a" * 64, "cursor": 20, "stage": "analyze"},
        }
        original = copy.deepcopy(state)
        for source_id, digest, expected in (
            ("done", "a" * 64, False), ("done", "b" * 64, True),
            ("ready", "a" * 64, False), ("ready", "b" * 64, False),
            ("pending", "a" * 64, True), ("pending", "b" * 64, True),
            ("new", "a" * 64, True),
        ):
            with self.subTest(source=source_id, digest=digest):
                self.assertEqual(knowledge_state.extraction_snapshot_eligible(
                    state, source_id, digest,
                ), expected)
                preview = copy.deepcopy(state)
                row = knowledge_state.begin_extraction(preview, source_id, digest)
                self.assertEqual(row is not None and row["status"] == "PENDING", expected)
        self.assertEqual(state, original)

    def test_malformed_migrated_stage_is_ineligible_without_mutation(self):
        for stage in ([], ["analyze"], {}, {"stage": "analyze"}, None, 1, True):
            for digest in ("a" * 64, "b" * 64):
                with self.subTest(stage=stage, digest=digest):
                    state = empty_state()
                    state["migration"]["source_cursors"]["agents-md"] = {
                        "fingerprint": "a" * 64, "cursor": 20, "stage": stage,
                    }
                    validate_state(state)
                    before = copy.deepcopy(state)
                    self.assertFalse(knowledge_state.extraction_snapshot_eligible(
                        state, "agents-md", digest,
                    ))
                    self.assertIsNone(knowledge_state.begin_extraction(
                        state, "agents-md", digest,
                    ))
                    self.assertEqual(state, before)

    def test_migrated_cursor_only_resumes_exact_known_snapshot(self):
        state = empty_state()
        state["migration"]["source_cursors"]["agents-md"] = {
            "fingerprint": "a" * 64, "cursor": 20, "stage": "analyze",
        }
        started = knowledge_state.begin_extraction(state, "agents-md", "a" * 64)
        self.assertEqual((started["cursor"], started["stage"]), (20, "analyze"))

    def test_changed_legacy_pending_snapshot_is_preserved_not_called_complete(self):
        state = empty_state()
        legacy = {"fingerprint": "a" * 64, "cursor": 20, "stage": "analyze"}
        state["migration"]["source_cursors"]["agents-md"] = copy.deepcopy(legacy)
        started = knowledge_state.begin_extraction(state, "agents-md", "b" * 64)
        self.assertEqual((started["source_sha256"], started["cursor"], started["stage"]),
                         ("b" * 64, 0, "classify"))
        self.assertEqual(state["migration"]["source_cursors"]["agents-md"], legacy)

    def test_completed_migrated_snapshot_does_not_block_later_snapshot(self):
        state = empty_state()
        state["migration"]["source_cursors"]["agents-md"] = {
            "fingerprint": "a" * 64, "cursor": 20, "stage": "analyze",
        }
        progress = knowledge_state.begin_extraction(state, "agents-md", "a" * 64)
        work = knowledge_state.register_extraction_work(state, "agents-md", "a" * 64, 20, 30, "analyze")
        attempt = reserve(state, work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "analyze", "model": "gemini-3.8-flash",
        }, self.now)
        state["attempts"][attempt["reservation_id"]]["status"] = "FINISHED"
        progress.update(status="COMPLETE", stage="done", cursor=30, completed={
            "work_id": work, "reservation_id": attempt["reservation_id"],
            "chunk_end": 30, "disposition": "NO_PROPOSAL",
        })
        next_progress = knowledge_state.begin_extraction(state, "agents-md", "b" * 64)
        self.assertEqual((next_progress["cursor"], next_progress["stage"]), (0, "classify"))
        self.assertEqual(state["migration"]["source_cursors"]["agents-md"]["stage"], "analyze")

    def test_complete_extraction_requires_durable_disposition(self):
        state = empty_state()
        progress = knowledge_state.begin_extraction(state, "agents-md", "a" * 64)
        progress.update(status="COMPLETE", stage="done", cursor=1)
        with self.assertRaises(ValueError):
            validate_state(state)

    def test_changed_snapshot_supersedes_inflight_cursor_without_destroying_it(self):
        state = empty_state()
        previous = knowledge_state.begin_extraction(state, "agents-md", "a" * 64)
        previous["cursor"] = 42
        current = knowledge_state.begin_extraction(state, "agents-md", "b" * 64)
        self.assertEqual((current["source_sha256"], current["cursor"]), ("b" * 64, 0))
        self.assertEqual(current["history"][0]["source_sha256"], "a" * 64)
        self.assertEqual(current["history"][0]["cursor"], 42)
        self.assertEqual(current["history"][0]["status"], "PENDING")

    def test_extraction_work_respects_configured_role_and_interval_limits(self):
        state = empty_state()
        work = knowledge_state.register_extraction_work(state, "agents-md", "a" * 64, 0, 32, "classify")
        route = {"kind": "extractor", "provider": "google-ai-studio-free-tier",
                 "role": "classify", "model": "gemini-3.5-flash-lite",
                 "role_limit": 2, "min_interval_seconds": 30}
        self.assertEqual(reserve(state, work, route, self.now)["status"], "RESERVED")
        self.assertEqual(reserve(state, work, route, self.now + timedelta(seconds=15))["status"], "WAIT_QUOTA")
        self.assertEqual(reserve(state, work, route, self.now + timedelta(seconds=30))["status"], "RESERVED")
        self.assertEqual(reserve(state, work, route, self.now + timedelta(seconds=60))["status"], "WAIT_QUOTA")

    def test_extraction_interval_does_not_truncate_fractional_request_time(self):
        state = empty_state()
        work = knowledge_state.register_extraction_work(state, "agents-md", "a" * 64, 0, 32, "classify")
        route = {"kind": "extractor", "provider": "google-ai-studio-free-tier",
                 "role": "classify", "model": "gemini-3.5-flash-lite"}
        instant = self.now.replace(microsecond=900000)
        self.assertEqual(reserve(state, work, route, instant)["status"], "RESERVED")
        self.assertEqual(reserve(state, work, route, instant + timedelta(seconds=14.2))["status"], "WAIT_QUOTA")
        self.assertEqual(reserve(state, work, route, instant + timedelta(seconds=15))["status"], "RESERVED")

    def test_unattributed_migrated_usage_cannot_bypass_role_limit(self):
        state = empty_state()
        state["budgets"]["extractor"].update(
            day_pacific="2026-12-04", usage={"gemini-3.5-flash-lite": 10},
        )
        work = knowledge_state.register_extraction_work(state, "agents-md", "a" * 64, 0, 32, "analyze")
        result = reserve(state, work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "analyze", "model": "gemini-3.8-flash",
        }, self.now)
        self.assertEqual((result["status"], result["reason"]), ("WAIT_QUOTA", "extractor_role_limit"))
        self.assertEqual(state["budgets"]["extractor"]["usage"], {"gemini-3.5-flash-lite": 10})

    def test_progress_cannot_bind_a_reservation_to_a_different_chunk(self):
        state = empty_state()
        progress = knowledge_state.begin_extraction(state, "agents-md", "a" * 64)
        work = knowledge_state.register_extraction_work(state, "agents-md", "a" * 64, 0, 32, "classify")
        attempt = reserve(state, work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": "gemini-3.5-flash-lite",
        }, self.now)
        progress.update(cursor=1, work_id=work, reservation_id=attempt["reservation_id"],
                        next_cursor=32)
        with self.assertRaises(ValueError):
            validate_state(state)

    def test_empty_optional_extraction_work_roundtrips(self):
        state = empty_state()
        state["extraction_work"] = {}
        self.assertEqual(GitStateBackend._state_from_tree(GitStateBackend.files_for(state)), state)

    def test_work_quota_rolls_at_pacific_midnight_without_resetting_history(self):
        state = empty_state()
        work = knowledge_state.register_extraction_work(state, "agents-md", "a" * 64, 0, 32, "classify")
        route = {"kind": "extractor", "provider": "google-ai-studio-free-tier",
                 "role": "classify", "model": "gemini-3.5-flash-lite", "role_limit": 1}
        before = datetime(2026, 12, 4, 7, 59, tzinfo=timezone.utc)
        first = reserve(state, work, route, before)
        state["attempts"][first["reservation_id"]]["status"] = "FINISHED"
        self.assertEqual(reserve(state, work, route, before + timedelta(seconds=30))["status"], "WAIT_QUOTA")
        after = datetime(2026, 12, 4, 8, 1, tzinfo=timezone.utc)
        second = reserve(state, work, route, after)
        self.assertEqual(second["status"], "RESERVED")
        self.assertEqual(state["budgets"]["extractor"]["day_pacific"], "2026-12-04")
        self.assertEqual(len(state["attempts"]), 2)

    def test_competing_commits_from_same_head_reject_second_without_force(self):
        store = InMemoryStore()
        base, left = store.load()
        _, right = store.load()
        left["migration"]["source_cursors"]["a"] = {"cursor": 1}
        first_head = store.commit(base, left)
        right["migration"]["source_cursors"]["b"] = {"cursor": 2}
        with self.assertRaises(ValueError):
            store.commit(base, right)
        current_head, current = store.load()
        self.assertEqual(current_head, first_head)
        self.assertEqual(set(current["migration"]["source_cursors"]), {"a"})

    def test_in_memory_head_tokens_use_sha256(self):
        store = InMemoryStore()
        head, state = store.load()
        self.assertRegex(head, r"^[0-9a-f]{64}$")

        committed_head = store.commit(head, state)
        self.assertRegex(committed_head, r"^[0-9a-f]{64}$")

    def test_state_rejects_invalid_schema_path_and_oversize_records(self):
        invalid_schema = empty_state()
        invalid_schema["schema_version"] = 2
        with self.assertRaises(ValueError):
            validate_state(invalid_schema)
        endpoint = FakeGitEndpoint(
            "a" * 40,
            {
                "state/meta.json": b'{"schema_version":1}',
                "registry/practices.json": b'{}',
            },
        )
        with self.assertRaises(ValueError):
            GitStateBackend(endpoint).load()
        oversized = empty_state()
        oversized["batches"] = {
            f"{index:064x}": {"notes": ["x" * 15000] * 4}
            for index in range(70)
        }
        with self.assertRaises(ValueError):
            validate_state(oversized)

    def test_state_maps_use_state_item_limit_without_weakening_record_limit(self):
        state = empty_state()
        state["migration"]["source_cursors"] = {
            f"source-{index}": {"cursor": index} for index in range(1025)
        }
        validate_state(state)
        store = InMemoryStore(state)
        _, stored = store.load()
        self.assertEqual(len(stored["migration"]["source_cursors"]), 1025)
        files = GitStateBackend.files_for(state)
        backend = GitStateBackend(FakeGitEndpoint("a" * 40, files))
        _, restored = backend.load()
        self.assertEqual(len(restored["migration"]["source_cursors"]), 1025)

        too_many = empty_state()
        too_many["migration"]["source_cursors"] = {
            f"source-{index}": {"cursor": index} for index in range(5001)
        }
        with self.assertRaises(ValueError):
            validate_state(too_many)

        oversized_record = empty_state()
        oversized_record["batches"]["a" * 64] = {"notes": ["x" * 15000] * 5}
        with self.assertRaisesRegex(ValueError, "batch_record_size"):
            validate_state(oversized_record)

    def test_merged_batch_publication_intent_is_exact_and_merge_bound(self):
        batch_id = "b" * 64
        state = empty_state()
        state["batches"][batch_id] = {
            "batch_id": batch_id,
            "status": "MERGED",
            "merge_sha": "a" * 40,
            "publication_dispatch": {
                "merge_sha": "a" * 40,
                "manifest_sha256": "c" * 64,
                "build_date": "2026-12-06",
                "attempt": 1,
                "run_id": None,
            },
        }
        validate_state(state)

        invalid_markers = []
        for field, value in (
            ("merge_sha", "d" * 40),
            ("manifest_sha256", "not-a-digest"),
            ("build_date", "2027-02-30"),
            ("attempt", 0),
            ("attempt", True),
            ("run_id", 0),
            ("run_id", False),
        ):
            invalid = copy.deepcopy(state)
            invalid["batches"][batch_id]["publication_dispatch"][field] = value
            invalid_markers.append((field, value, invalid))
        unknown = copy.deepcopy(state)
        unknown["batches"][batch_id]["publication_dispatch"]["extra"] = "unexpected"
        invalid_markers.append(("unknown", "extra", unknown))
        missing = copy.deepcopy(state)
        del missing["batches"][batch_id]["publication_dispatch"]["attempt"]
        invalid_markers.append(("missing", "attempt", missing))

        for label, value, invalid in invalid_markers:
            with self.subTest(field=label, value=value), self.assertRaises(ValueError):
                validate_state(invalid)

    def test_published_build_date_is_validated_and_legacy_rows_remain_readable(self):
        batch_id = "b" * 64
        state = empty_state()
        state["batches"][batch_id] = {
            "batch_id": batch_id,
            "status": "PUBLISHED",
            "merge_sha": "a" * 40,
            "publication_manifest_sha256": "c" * 64,
            "published_build_date": "2026-12-06",
        }
        validate_state(state)

        invalid = copy.deepcopy(state)
        invalid["batches"][batch_id]["published_build_date"] = "2026-02-30"
        with self.assertRaises(ValueError):
            validate_state(invalid)

        legacy = empty_state()
        legacy["batches"][batch_id] = {
            "batch_id": batch_id,
            "status": "PUBLISHED",
        }
        validate_state(legacy)

    def test_git_backend_is_read_only_when_branch_is_absent(self):
        endpoint = FakeGitEndpoint()
        with self.assertRaises(FileNotFoundError):
            GitStateBackend(endpoint).load()
        self.assertEqual(endpoint.commits, [])
        self.assertEqual(endpoint.refs, {})

    def test_git_backend_commits_expected_parent_and_reads_back_exact_tree(self):
        initial = empty_state()
        initial_files = GitStateBackend.files_for(initial)
        endpoint = FakeGitEndpoint("a" * 40, initial_files)
        backend = GitStateBackend(endpoint)
        head, state = backend.load()
        state["migration"]["source_cursors"]["agents-md"] = {"cursor": 9}
        new_head = backend.commit(head, state)
        self.assertEqual(endpoint.commits[0][0], head)
        self.assertEqual(endpoint.refs[endpoint.ref], new_head)
        self.assertFalse(endpoint.commits and endpoint.commits[0][1] == {})
        with self.assertRaises(ValueError):
            backend.commit(head, state)

    def test_reservation_is_durable_and_survives_crash_without_refund(self):
        store = InMemoryStore(self.state)
        head, pending = store.load()
        reservation = reserve(
            pending,
            candidate()["candidate_id"],
            {
                "kind": "curator",
                "provider": "groq",
                "model": "openai/gpt-oss-120b",
                "purpose": "initial",
                "reservation_id": "f" * 64,
            },
            self.now,
        )
        self.assertEqual(reservation["status"], "RESERVED")
        store.commit(head, pending)
        _, recovered = store.load()
        self.assertEqual(recovered["candidates"]["a" * 64]["attempts"]["curation"], 1)
        self.assertIn("f" * 64, recovered["attempts"])
        self.assertEqual(recovered["budgets"]["curator"]["daily"], 1)

    def test_duplicate_reservation_id_cannot_consume_or_reuse_an_attempt(self):
        route = {
            "kind": "curator",
            "provider": "groq",
            "model": "openai/gpt-oss-120b",
            "purpose": "initial",
            "reservation_id": "f" * 64,
        }
        reserve(self.state, "a" * 64, route, self.now)
        before = copy.deepcopy(self.state)
        with self.assertRaises(ValueError):
            reserve(self.state, "a" * 64, route, self.now + timedelta(seconds=15))
        self.assertEqual(self.state, before)

    def test_curator_runtime_quota_strict_configuration(self):
        parse = knowledge_state.curator_quota_from_environment
        daily, monthly = "KNOWLEDGE_CURATOR_DAILY_LIMIT", "KNOWLEDGE_CURATOR_MONTHLY_LIMIT"
        self.assertEqual(parse({}), (10, 300))
        self.assertEqual(parse({daily: "", monthly: ""}), (10, 300))
        self.assertEqual(parse({daily: "30"}), (30, 300))
        self.assertEqual(parse({daily: "5", monthly: "20"}), (5, 20))
        for env in (
            {daily: "0"}, {daily: "31"}, {daily: "030"}, {daily: " 10"},
            {daily: "10.0"}, {daily: "+10"}, {daily: True}, {daily: None},
            {daily: "９"}, {monthly: "301"}, {monthly: "9"}, {monthly: "1" * 100},
        ):
            with self.subTest(env=env), self.assertRaisesRegex(ValueError, "^curator_quota$"):
                parse(env)

    def test_curator_runtime_increase_and_decrease_preserve_charged_state(self):
        state = self.state
        budget = state["budgets"]["curator"]
        budget.update(day_utc="2026-12-04", month_utc="2026-12", daily=10, monthly=51)
        route = {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"}
        before = copy.deepcopy(state)
        self.assertEqual(reserve(state, "a" * 64, route, self.now)["reason"],
                         "curator_daily_limit")
        self.assertEqual(state, before)
        charged = reserve(state, "a" * 64, route, self.now, curator_quota=(30, 300))
        self.assertEqual(charged["status"], "RESERVED")
        self.assertEqual((budget["daily"], budget["monthly"]), (11, 52))
        validate_state(state)
        before = copy.deepcopy(state)
        # A lower operating limit must not invalidate durable counters or refund.
        self.assertEqual(reserve(state, "a" * 64, route, self.now + timedelta(seconds=15),
                                 curator_quota=(10, 300))["reason"], "curator_daily_limit")
        self.assertEqual(state, before)
        self.assertEqual(reserve(state, "a" * 64, route, self.now + timedelta(seconds=15),
                                 curator_quota=(30, 40))["reason"], "curator_monthly_limit")
        self.assertEqual(state, before)
        self.assertEqual(state["attempts"][charged["reservation_id"]]["status"], "RESERVED")

    def test_curator_runtime_limits_share_budget_across_routes_and_keep_spacing(self):
        state = self.state
        budget = state["budgets"]["curator"]
        budget.update(day_utc="2026-12-04", month_utc="2026-12", daily=28, monthly=298)
        route = {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"}
        self.assertEqual(reserve(state, "a" * 64, route, self.now,
                                 curator_quota=(30, 300))["status"], "RESERVED")
        other = {"kind": "curator", "provider": "openrouter",
                 "model": "nvidia/nemotron-3-ultra-550b-a55b:free", "purpose": "technical"}
        self.assertEqual(reserve(state, "a" * 64, other, self.now + timedelta(seconds=14),
                                 curator_quota=(30, 300))["reason"], "curator_minimum_interval")
        self.assertEqual(reserve(state, "a" * 64, other, self.now + timedelta(seconds=15),
                                 curator_quota=(30, 300))["status"], "RESERVED")
        self.assertEqual((budget["daily"], budget["monthly"]), (30, 300))
        self.assertEqual(reserve(state, "a" * 64, route, self.now + timedelta(seconds=30),
                                 curator_quota=(30, 300))["reason"], "curator_daily_limit")
        next_day = self.now + timedelta(days=1)
        self.assertEqual(reserve(state, "a" * 64, route, next_day,
                                 curator_quota=(30, 300))["reason"], "curator_monthly_limit")
        next_month = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(reserve(state, "a" * 64, route, next_month,
                                 curator_quota=(30, 300))["status"], "RESERVED")
        self.assertEqual((budget["daily"], budget["monthly"]), (1, 1))
        self.assertEqual(len(state["attempts"]), 3)

    def test_curator_runtime_quota_rejects_invalid_and_structural_overflow(self):
        route = {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"}
        before = copy.deepcopy(self.state)
        for limits in ((31, 300), (10, 301), (20, 10), (True, 300), [10, 300]):
            with self.subTest(limits=limits), self.assertRaisesRegex(ValueError, "^curator_quota$"):
                reserve(self.state, "a" * 64, route, self.now, curator_quota=limits)
            self.assertEqual(self.state, before)
        for daily, monthly in ((31, 51), (1, 301)):
            state = copy.deepcopy(before)
            state["budgets"]["curator"].update(day_utc="2026-12-04",
                                              month_utc="2026-12", daily=daily, monthly=monthly)
            with self.assertRaisesRegex(ValueError, "^curator_counters$"):
                validate_state(state)

    def test_curator_candidate_reservation_limit_is_global_across_purposes(self):
        route = {
            "kind": "curator",
            "provider": "groq",
            "model": "openai/gpt-oss-120b",
            "purpose": "initial",
        }
        current = self.now
        for index in range(4):
            route["purpose"] = ("initial", "technical", "evidence", "revision")[index]
            route["reservation_id"] = f"{index + 1:064x}"
            self.assertEqual(reserve(self.state, "a" * 64, route, current)["status"], "RESERVED")
            current += timedelta(seconds=15)
        route["purpose"] = "confirmation"
        route["reservation_id"] = "5" * 64
        self.assertEqual(reserve(self.state, "a" * 64, route, current)["status"], "WAIT_QUOTA")
        self.assertEqual(self.state["candidates"]["a" * 64]["attempts"]["curation"], 4)

    def test_imported_gemini_daily_cap_denies_the_next_reservation(self):
        usage = {
            "gemini-3.5-flash-lite": 50,
            "gemini-3.8-flash": 10,
            "gemini-4-hydrogen": 5,
            "gemini-3.6-flash": 5,
        }
        state = reconcile_legacy(
            {},
            {"practice_ids": []},
            {
                "maintenance": {
                    "day": "2026-12-04",
                    "usage": usage,
                    "last_request": 0,
                    "sources": {},
                    "blocked": [],
                },
                "advisory": {"day": "2026-12-04", "month": "2026-12", "daily": 0,
                             "monthly": 0, "attempted": [], "blocked": [], "last_request": 0},
            },
        )
        self.add_candidate(state)
        result = reserve(
            state, "a" * 64,
            {"kind": "extractor", "provider": "google-ai-studio-free-tier",
             "role": "classify", "model": "gemini-3.5-flash-lite"},
            self.now,
        )
        self.assertEqual(result["status"], "WAIT_QUOTA")
        self.assertEqual(sum(state["budgets"]["extractor"]["usage"].values()), 70)

    def test_imported_curator_daily_and_monthly_caps_deny_without_reset(self):
        for advisory_ledger, reason in (
            ({"day": "2026-12-04", "month": "2026-12", "daily": 10, "monthly": 10,
              "attempted": [], "blocked": [], "last_request": 0}, "curator_daily_limit"),
            ({"day": "2026-12-04", "month": "2026-12", "daily": 1, "monthly": 300,
              "attempted": [], "blocked": [], "last_request": 0}, "curator_monthly_limit"),
        ):
            state = reconcile_legacy(
                {}, {"practice_ids": []},
                {"maintenance": {"day": "2026-12-04", "usage": {}, "last_request": 0,
                                 "sources": {}, "blocked": []}, "advisory": advisory_ledger},
            )
            self.add_candidate(state)
            result = reserve(
                state, "a" * 64,
                {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"},
                self.now,
            )
            with self.subTest(reason=reason):
                self.assertEqual((result["status"], result["reason"]), ("WAIT_QUOTA", reason))

    def test_imported_blocked_curator_model_stays_blocked(self):
        state = reconcile_legacy(
            {},
            {"practice_ids": []},
            {
                "maintenance": {
                    "day": "2026-12-04", "usage": {}, "last_request": 0,
                    "sources": {}, "blocked": [],
                },
                "advisory": {
                    "day": "2026-12-04", "month": "2026-12", "daily": 0,
                    "monthly": 0, "attempted": [],
                    "blocked": ["openai/gpt-oss-120b"], "last_request": 0,
                },
            },
        )
        self.add_candidate(state)
        result = reserve(
            state, "a" * 64,
            {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"},
            self.now,
        )
        self.assertEqual((result["status"], result["reason"]),
                         ("WAIT_QUOTA", "curator_provider_blocked"))

    def test_legacy_curator_provider_block_expires_on_utc_day_rollover(self):
        state = reconcile_legacy(
            {}, {"practice_ids": []},
            {
                "maintenance": {
                    "day": "2026-12-04", "usage": {}, "last_request": 0,
                    "sources": {}, "blocked": [],
                },
                "advisory": {
                    "day": "2026-12-04", "month": "2026-12", "daily": 1,
                    "monthly": 9, "attempted": [], "blocked": ["groq"], "last_request": 0,
                },
            },
        )
        self.add_candidate(state)
        route = {
            "kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b",
        }
        blocked = reserve(state, "a" * 64, route, self.now)
        self.assertEqual((blocked["status"], blocked["reason"]),
                         ("WAIT_QUOTA", "curator_provider_blocked"))

        next_day = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        resumed = reserve(state, "a" * 64, route, next_day)
        self.assertEqual(resumed["status"], "RESERVED")
        self.assertEqual(state["budgets"]["curator"]["blocked"], [])
        self.assertEqual(state["budgets"]["curator"]["daily"], 1)
        self.assertEqual(state["budgets"]["curator"]["monthly"], 10)

    def test_unknown_legacy_quota_is_not_reset_or_spent(self):
        state = reconcile_legacy(
            {}, {"practice_ids": []},
            {"maintenance": {"day": "2026-12-04", "usage": {}, "last_request": 0,
                             "sources": {}, "blocked": []}},
        )
        self.add_candidate(state)
        result = reserve(
            state, "a" * 64,
            {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"},
            self.now,
        )
        self.assertEqual((result["status"], result["reason"]),
                         ("WAIT_QUOTA", "reconciliation_required"))
        self.assertEqual(state["budgets"]["curator"]["daily"], 0)

    def test_legacy_counts_without_a_day_require_reconciliation(self):
        state = reconcile_legacy(
            {},
            {"practice_ids": []},
            {
                "maintenance": {
                    "day": "", "usage": {"gemini-3.5-flash-lite": 3},
                    "last_request": 0, "sources": {}, "blocked": [],
                },
                "advisory": {
                    "day": "", "month": "", "daily": 1, "monthly": 3,
                    "attempted": [], "blocked": [], "last_request": 0,
                },
            },
        )
        self.add_candidate(state)
        curator = reserve(
            state, "a" * 64,
            {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"},
            self.now,
        )
        extractor = reserve(
            state, "a" * 64,
            {"kind": "extractor", "provider": "google-ai-studio-free-tier",
             "role": "classify", "model": "gemini-3.5-flash-lite"},
            self.now,
        )
        self.assertEqual(curator["reason"], "reconciliation_required")
        self.assertEqual(extractor["reason"], "reconciliation_required")
        self.assertEqual(state["budgets"]["curator"]["daily"], 1)
        self.assertEqual(state["budgets"]["extractor"]["usage"]["gemini-3.5-flash-lite"], 3)

    def test_utc_and_pacific_clock_regressions_fail_closed(self):
        for budget_name, day_field, route in (
            ("curator", "day_utc", {"kind": "curator", "provider": "groq",
                                    "model": "openai/gpt-oss-120b"}),
            ("extractor", "day_pacific", {"kind": "extractor",
                                          "provider": "google-ai-studio-free-tier",
                                          "role": "classify", "model": "gemini-3.5-flash-lite"}),
        ):
            state = copy.deepcopy(self.state)
            state["budgets"][budget_name][day_field] = "2026-12-05"
            with self.subTest(budget=budget_name), self.assertRaises(ValueError):
                reserve(state, "a" * 64, route, self.now)

    def test_utc_rollback_with_consistent_month_reports_clock_regression(self):
        state = copy.deepcopy(self.state)
        state["budgets"]["curator"].update(
            day_utc="2026-12-05", month_utc="2026-12", daily=1, monthly=1,
        )
        with self.assertRaisesRegex(ValueError, "^curator_clock_moved_backwards$"):
            reserve(
                state, "a" * 64,
                {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"},
                self.now,
            )

    def test_pacific_and_utc_windows_roll_at_their_own_boundaries(self):
        extractor_state = copy.deepcopy(self.state)
        extractor = extractor_state["budgets"]["extractor"]
        extractor.update(day_pacific="2026-12-03", usage={"gemini-3.5-flash-lite": 50})
        pacific_now = datetime(2026, 12, 4, 8, 30, tzinfo=timezone.utc)
        result = reserve(
            extractor_state, "a" * 64,
            {"kind": "extractor", "provider": "google-ai-studio-free-tier",
             "role": "classify", "model": "gemini-3.5-flash-lite"},
            pacific_now,
        )
        self.assertEqual(result["status"], "RESERVED")
        self.assertEqual(extractor_state["budgets"]["extractor"]["day_pacific"], "2026-12-04")
        # 08:30 UTC is 00:30 on the new Pacific day.
        curator_state = copy.deepcopy(self.state)
        curator_state["budgets"]["curator"].update(day_utc="2026-12-03", month_utc="2026-12",
                                                   daily=10, monthly=20)
        utc_now = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
        result = reserve(
            curator_state, "a" * 64,
            {"kind": "curator", "provider": "groq", "model": "openai/gpt-oss-120b"},
            utc_now,
        )
        self.assertEqual(result["status"], "RESERVED")
        self.assertEqual(curator_state["budgets"]["curator"]["daily"], 1)
        self.assertEqual(curator_state["budgets"]["curator"]["monthly"], 21)

    def test_legacy_adoption_mapping_uses_curation_identity_not_closed_candidate_pr(self):
        adopted = [
            {"identity": f"proposal-{index}", "candidate_pr": 7 + index % 10, "candidate_state": "closed",
             "curation_pr": 17, "curation_state": "merged", "practice_id": f"BP-{54 + index:03d}"}
            for index in range(1, 23)
        ]
        closed_unadopted = {
            "identity": "closed-only-identity", "candidate_pr": 99, "candidate_state": "closed",
        }
        ids = {f"BP-{index:03d}" for index in range(55, 77)}
        result = reconcile_legacy(
            {"legacy_candidates": adopted + [closed_unadopted]},
            {"practice_ids": sorted(ids)},
            {
                "maintenance": {"day": "2026-12-04", "usage": {}, "last_request": 0,
                                "sources": {}, "blocked": []},
                "advisory": {"day": "2026-12-04", "month": "2026-12", "daily": 0,
                             "monthly": 0, "attempted": [], "blocked": [], "last_request": 0},
            },
        )
        mapping = result["migration"]["identity_map"]
        self.assertEqual(len(mapping), 22)
        self.assertEqual(mapping["proposal-1"], "BP-055")
        self.assertNotIn("closed-only-identity", mapping)
        self.assertIn("closed-only-identity", result["migration"]["closed_unadopted"])
        dispositions = result["migration"]["legacy_dispositions"]
        self.assertEqual(dispositions["proposal-1"]["disposition"], "LEGACY_ADOPTED")
        self.assertEqual(dispositions["closed-only-identity"]["disposition"], "CLOSED_UNADOPTED")
        self.assertNotIn("verdict", dispositions["proposal-1"])
        self.assertNotIn("receipt", dispositions["proposal-1"])

    def test_source_cursor_is_preserved_in_read_only_migration(self):
        cursors = {"agents-md": {"cursor": 4321, "next_cursor": 8765, "document_end": False}}
        result = reconcile_legacy(
            {"maintenance": {"sources": cursors}},
            {"practice_ids": []},
            {
                "maintenance": {"day": "2026-12-04", "usage": {}, "last_request": 0,
                                "sources": {}, "blocked": []},
                "advisory": {"day": "2026-12-04", "month": "2026-12", "daily": 0,
                             "monthly": 0, "attempted": [], "blocked": [], "last_request": 0},
            },
        )
        self.assertEqual(result["migration"]["source_cursors"], cursors)

    def test_semantic_recovery_approval_binds_exact_batch_identity(self):
        batch = {
            "batch_id": "d" * 64,
            "base": "a" * 40,
            "head": "b" * 40,
            "pr_number": 78,
            "control_epoch": 4,
        }
        master = "c" * 40
        expected = (
            "KNOWLEDGE_SEMANTIC_RECOVERY_APPROVAL "
            '{"base":"' + "a" * 40
            + '","batch_id":"' + "d" * 64
            + '","control_epoch":4,"head":"' + "b" * 40
            + '","kind":"RETIRE_STALE_SEMANTIC_BATCH","master_sha":"' + "c" * 40
            + '","pr_number":78,"schema_version":1}'
        )

        actual = knowledge_state.semantic_recovery_approval_text(batch, master)
        self.assertEqual(actual, expected)
        self.assertNotEqual(actual, knowledge_state.retirement_approval_text(batch, master))

        for invalid_batch, invalid_master in (
            ({**batch, "batch_id": "bad"}, master),
            ({**batch, "pr_number": True}, master),
            ({**batch, "control_epoch": 0}, master),
            (batch, "bad"),
            (batch, batch["base"]),
        ):
            with self.subTest(batch=invalid_batch, master=invalid_master):
                with self.assertRaises(ValueError):
                    knowledge_state.semantic_recovery_approval_text(
                        invalid_batch, invalid_master,
                    )


if __name__ == "__main__":
    unittest.main()
