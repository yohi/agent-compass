import copy
from datetime import datetime, timedelta, timezone
import hashlib
import unittest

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
    def setUp(self):
        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        self.state = empty_state()
        self.state["candidates"][candidate()["candidate_id"]] = candidate()

    @staticmethod
    def add_candidate(state):
        state["candidates"][candidate()["candidate_id"]] = candidate()
        return state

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


if __name__ == "__main__":
    unittest.main()
