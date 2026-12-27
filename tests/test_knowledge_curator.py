import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import threading
import unittest
from unittest.mock import patch

import knowledge_curator
import knowledge_runtime_budget
import knowledge_state
from knowledge_curator import (
    CuratorProvider,
    advance_state,
    build_curator_prompt,
    curate,
    curator_payload_for,
    parse_decisions,
)
from knowledge_state import (
    InMemoryStore,
    empty_state,
    recover_receipt_with_pointer,
    reserve,
)
from knowledge_types import canonical, revision_digest, validate_candidate
from knowledge_pipeline_fixtures import typed_candidate


def candidate():
    return typed_candidate(extraction=1, scope="Synthetic fixture only.")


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
    def test_retired_semantic_receipt_history_allows_fresh_current_inference(self):
        candidate_value = copy.deepcopy(self.candidate)
        candidate_id = candidate_value["candidate_id"]
        retired_reservation = "f" * 64
        batch_id = "d" * 64
        state = empty_state()
        candidate_value["state"] = "RECOVERABLE"
        candidate_value["attempts"]["curation"] = 1
        state["candidates"][candidate_id] = candidate_value
        old_attempt = reserve(state, candidate_id, {
            "kind": "curator",
            "provider": "groq",
            "model": "openai/gpt-oss-120b",
            "purpose": "initial",
        }, TestClock()())
        retired_reservation = old_attempt["reservation_id"]
        state["attempts"][retired_reservation]["status"] = "CONSUMED"
        self.clock.instant += timedelta(hours=1)
        row = {
            "batch_id": batch_id,
            "status": "RETIRED",
            "base": "a" * 40,
            "head": "b" * 40,
            "pr_number": 78,
            "control_epoch": 4,
            "items": [{"candidate_id": candidate_id, "decision_kind": "CURATOR"}],
        }
        current_master = "c" * 40
        approval = knowledge_state.semantic_recovery_approval_text(row, current_master)
        row["retirement"] = {
            "master_sha": current_master,
            "pr_number": 78,
            "head": "b" * 40,
            "reason": "owner_comment_closed_unmerged_semantic_branch_deleted",
            "approval_comment_id": 29,
            "approval_sha256": hashlib.sha256(approval.encode()).hexdigest(),
            "retired_reservations": {candidate_id: [retired_reservation]},
        }
        state["batches"][batch_id] = row
        self.store = InMemoryStore(state)
        self.provider.responses = [raw_envelope(decision_for(candidate_value))]

        inferred = self.run_curate(candidate_value)

        self.assertEqual(self.provider.calls, 1, inferred)
        self.assertEqual(inferred["reason"], "attestation_pending")
        _, after_inference = self.store.load()
        self.assertEqual(after_inference["attempts"][retired_reservation]["status"], "CONSUMED")
        new_attempts = [
            row for key, row in after_inference["attempts"].items()
            if key != retired_reservation
        ]
        self.assertEqual(len(new_attempts), 1)
        self.assertEqual(new_attempts[0]["purpose"], "initial")
        self.assertEqual(after_inference["budgets"]["curator"]["monthly"], 2)

        self.attest(inferred)
        resumed = self.run_curate(inferred["candidate"], run_id=901)
        self.assertEqual(resumed["candidate"]["state"], "CURATED")
        self.assertEqual(self.provider.calls, 1)

    def test_time_budget_defers_every_inference_purpose_before_reservation(self):
        for purpose in ("initial", "technical", "evidence", "confirmation"):
            with self.subTest(purpose=purpose):
                candidate_value = candidate()
                state = empty_state()
                state["candidates"][candidate_value["candidate_id"]] = copy.deepcopy(
                    candidate_value,
                )
                store = InMemoryStore(state)
                endpoint = ReceiptEndpoint()
                provider = MockProvider(endpoint)
                provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
                    5400.0, monotonic=lambda: 5400.0,
                )

                result = knowledge_curator._infer_one(
                    candidate_value, context_for(candidate_value), purpose, store,
                    provider, TestClock(), trusted_authority(),
                )

                _, saved = store.load()
                self.assertEqual(result["reason"], "time_budget_deferred")
                self.assertEqual(saved["attempts"], {})
                self.assertEqual(provider.calls, 0)

    def test_fallback_does_not_reserve_after_started_request_uses_budget(self):
        now = [3000.0]
        self.provider.routes.append({
            "provider": "nvidia", "model": "fixture/fallback", "max_tokens": 1024,
        })
        self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            10000.0, monotonic=lambda: now[0],
        )
        self.provider.responses = [ValueError("synthetic transport failure")]
        self.provider.on_answer = lambda: now.__setitem__(0, 9400.0)

        result = self.run_curate()

        _, state = self.store.load()
        reservations = [
            row for row in state["attempts"].values()
            if row["candidate_id"] == self.candidate["candidate_id"]
        ]
        self.assertEqual(result["reason"], "time_budget_deferred")
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0]["status"], "RESERVED")

    def test_budget_expiry_after_reservation_releases_confirmed_unsent_request(self):
        ticks = self._fake_monotonic
        self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            3000.0, monotonic=lambda: ticks[0],
        )

        class SlowStore(InMemoryStore):
            def commit(inner_self, *args):
                ticks[0] += 1000.0
                return super().commit(*args)

        self.store = SlowStore(self.store.load()[1])

        result = self.run_curate()

        _, state = self.store.load()
        reservations = [
            row for row in state["attempts"].values()
            if row["candidate_id"] == self.candidate["candidate_id"]
        ]
        self.assertEqual(result["reason"], "time_budget_deferred")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(reservations, [])
        self.assertEqual(state["budgets"]["curator"]["daily"], 0)
        self.assertEqual(state["budgets"]["curator"]["monthly"], 0)

    def test_failed_unsent_reservation_release_is_unresolved_not_transport(self):
        for decisions in ((True, False, False), (True, True, False)):
            with self.subTest(decisions=decisions):
                self._fake_monotonic[0] = 1000.0
                base_state = empty_state()
                base_state["candidates"][self.candidate["candidate_id"]] = copy.deepcopy(
                    self.candidate,
                )
                self.store = InMemoryStore(base_state)
                budget_decisions = iter(decisions)
                self.provider.calls = 0
                self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
                    5000.0, monotonic=lambda: self._fake_monotonic[0],
                )
                self.provider.runtime_budget.can_start_before_soft = (
                    lambda *_: next(budget_decisions)
                )

                class FailingRestoreStore(InMemoryStore):
                    def __init__(inner_self, state):
                        super().__init__(state)
                        inner_self.commits = 0

                    def commit(inner_self, *args):
                        inner_self.commits += 1
                        if inner_self.commits == 2:
                            raise OSError("state restore unavailable")
                        return super().commit(*args)

                self.store = FailingRestoreStore(self.store.load()[1])
                result = self.run_curate(run_id=910)

                _, state = self.store.load()
                self.assertEqual(result["reason"], "inference_reservation_unresolved")
                self.assertEqual(self.provider.calls, 0)
                self.assertEqual(self.store.commits, 2)
                self.assertEqual(len(state["attempts"]), 1)
                self.assertEqual(state["budgets"]["curator"]["daily"], 1)
                self.assertEqual(state["budgets"]["curator"]["monthly"], 1)

    def test_unsent_release_with_concurrent_state_change_stays_unresolved(self):
        class ConcurrentStore(InMemoryStore):
            def __init__(inner_self, state):
                super().__init__(state)
                inner_self.commits = 0
                inner_self.raced = False

            def commit(inner_self, *args):
                result = super().commit(*args)
                inner_self.commits += 1
                return result

            def load(inner_self):
                head, state = super().load()
                if inner_self.commits == 1 and not inner_self.raced:
                    state["candidates"][self.candidate["candidate_id"]]["state"] = (
                        "RECOVERABLE"
                    )
                    inner_self.raced = True
                    super().commit(head, state)
                    return super().load()
                return head, state

        base_state = empty_state()
        base_state["candidates"][self.candidate["candidate_id"]] = copy.deepcopy(
            self.candidate,
        )
        self.store = ConcurrentStore(base_state)
        self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            5000.0, monotonic=lambda: self._fake_monotonic[0],
        )
        budget_decisions = iter((True, False))
        self.provider.runtime_budget.can_start_before_soft = (
            lambda *_: next(budget_decisions)
        )

        result = self.run_curate(run_id=911)

        _, state = self.store.load()
        self.assertEqual(result["reason"], "inference_reservation_unresolved")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["state"],
                         "RECOVERABLE")
        self.assertEqual(len(state["attempts"]), 1)

    def test_budget_expiry_during_spacing_leaves_candidate_unreserved_and_retryable(self):
        ticks = self._fake_monotonic
        ticks[0] = 4485.0
        class FixedClock:
            instant = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

            def __call__(self):
                return self.instant

        self.clock = FixedClock()
        self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            6000.0, monotonic=lambda: ticks[0],
        )
        self._sleep_patch.stop()
        self._sleep_patch = patch(
            "knowledge_curator.time.sleep",
            side_effect=lambda seconds: ticks.__setitem__(
                0, ticks[0] + seconds + 1,
            ),
        )
        self._sleep_patch.start()

        deferred = self.run_curate()

        _, state = self.store.load()
        self.assertEqual(deferred["reason"], "time_budget_deferred")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(state["attempts"], {})
        self.assertEqual(state["budgets"]["curator"]["daily"], 0)
        self.assertEqual(state["budgets"]["curator"]["monthly"], 0)

        self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            10000.0, monotonic=lambda: ticks[0],
        )
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        resumed = self.run_curate(deferred["candidate"], run_id=902)

        self.assertEqual(resumed["reason"], "attestation_pending")
        self.assertEqual(self.provider.calls, 1)

    def test_unreserved_time_budget_deferral_resumes_on_next_run(self):
        now = [5400.0]
        self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            5400.0, monotonic=lambda: now[0],
        )

        deferred = self.run_curate()

        self.assertEqual(deferred["reason"], "time_budget_deferred")
        self.assertEqual(self.provider.calls, 0)
        self.provider.runtime_budget = knowledge_runtime_budget.RuntimeBudget(
            11000.0, monotonic=lambda: now[0],
        )
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]

        resumed = self.run_curate(
            deferred["candidate"], run_id=901,
        )

        self.assertEqual(resumed["reason"], "attestation_pending")
        self.assertEqual(self.provider.calls, 1)

    def test_extractor_revision_cannot_launder_provenance(self):
        original = typed_candidate()
        original["provenance"]["origin"] = "gemini-extractor"
        revision = copy.deepcopy(original)
        revision["revision"] += 1
        revision["provenance"]["parent_revision_digest"] = revision_digest(original)
        revision["provenance"]["origin"] = "synthetic"
        with self.assertRaises(ValueError):
            knowledge_curator._validate_revision(revision, original)

    def test_non_extractor_revision_cannot_claim_extractor_provenance(self):
        original = typed_candidate()
        original["provenance"]["origin"] = "synthetic"
        revision = copy.deepcopy(original)
        revision["revision"] += 1
        revision["provenance"]["parent_revision_digest"] = revision_digest(original)
        revision["provenance"]["origin"] = "gemini-extractor"

        with self.assertRaises(ValueError):
            knowledge_curator._validate_revision(revision, original)

    def setUp(self):
        with knowledge_curator._provider_request_lock:
            knowledge_curator._last_provider_request_at = None
        self._fake_monotonic = [1000.0]
        self._monotonic_patch = patch(
            "knowledge_curator.time.monotonic",
            side_effect=lambda: self._fake_monotonic[0],
        )
        self._sleep_patch = patch(
            "knowledge_curator.time.sleep",
            side_effect=lambda seconds: self._fake_monotonic.__setitem__(
                0, self._fake_monotonic[0] + seconds,
            ),
        )
        self._monotonic_patch.start()
        self._sleep_patch.start()
        self.candidate = candidate()
        self.endpoint = ReceiptEndpoint()
        self.provider = MockProvider(self.endpoint)
        state = empty_state()
        state["candidates"][self.candidate["candidate_id"]] = copy.deepcopy(self.candidate)
        self.store = InMemoryStore(state)
        self.clock = TestClock()
        self.authority = trusted_authority()
        self.context = context_for(self.candidate)
        self.fetch_calls = []

    def tearDown(self):
        self._sleep_patch.stop()
        self._monotonic_patch.stop()

    def run_curate(self, value=None, context=None, fetch=None, run_id=900):
        return curate(
            self.candidate if value is None else value,
            self.context if context is None else context,
            self.store,
            self.provider,
            self.fetch_evidence if fetch is None else fetch,
            self.clock,
            {**self.authority, "run_id": run_id, "run_attempt": 1, "job_id": run_id + 1},
        )

    def test_slow_reservation_commit_waits_before_provider_send(self):
        ticks = [100.0]
        sends = []
        class FixedClock:
            instant = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

            def __call__(inner_self):
                return inner_self.instant

        fixed_clock = FixedClock()
        self.clock = fixed_clock
        original_answer = self.provider.answer_items

        def answer(route, prompt):
            sends.append(ticks[0])
            return original_answer(route, prompt)

        self.provider.answer_items = answer

        class SlowStore(InMemoryStore):
            def commit(inner_self, *args):
                ticks[0] += 10
                fixed_clock.instant += timedelta(seconds=10)
                return super().commit(*args)

        self.store = SlowStore(self.store.load()[1])
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        with patch(
            "knowledge_curator.time.sleep",
            side_effect=lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
        ):
            self.run_curate()

        self.assertEqual(len(sends), 1)
        self.assertGreaterEqual(sends[0], 115.0)

    def test_concurrent_curator_requests_are_spaced_from_actual_send(self):
        fake_time = [0.0]
        send_times = []
        active = [0]
        max_active = [0]
        guard = threading.Lock()
        failures = []

        def answer(route, prompt):
            with guard:
                active[0] += 1
                max_active[0] = max(max_active[0], active[0])
                send_times.append(fake_time[0])
            threading.Event().wait(0.05)
            with guard:
                active[0] -= 1
            return raw_envelope(decision_for(self.candidate))

        self.provider.answer_items = answer
        stores = [
            InMemoryStore({
                **empty_state(),
                "candidates": {self.candidate["candidate_id"]: copy.deepcopy(self.candidate)},
            })
            for _ in range(2)
        ]

        def run(store, run_id):
            try:
                curate(
                    self.candidate,
                    self.context,
                    store,
                    self.provider,
                    self.fetch_evidence,
                    TestClock(),
                    {
                        **self.authority,
                        "run_id": run_id,
                        "run_attempt": 1,
                        "job_id": run_id + 1,
                    },
                )
            except Exception as exc:
                failures.append(exc)

        threads = [
            threading.Thread(target=run, args=(stores[0], 1100)),
            threading.Thread(target=run, args=(stores[1], 1200)),
        ]
        with patch(
            "knowledge_curator.time.monotonic", side_effect=lambda: fake_time[0],
        ), patch(
            "knowledge_curator.time.sleep",
            side_effect=lambda seconds: fake_time.__setitem__(
                0, fake_time[0] + seconds,
            ),
        ):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=2)

        self.assertEqual(failures, [])
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(send_times), 2)
        self.assertEqual(max_active[0], 1)
        self.assertGreaterEqual(send_times[1] - send_times[0], 15.0)

    def test_batched_candidate_without_receipt_is_held_without_inference(self):
        batched = copy.deepcopy(self.candidate)
        batched["state"] = "BATCHED"
        state = empty_state()
        state["candidates"][batched["candidate_id"]] = batched
        self.store = InMemoryStore(state)

        result = self.run_curate(batched)

        self.assertEqual(result["state"], "BATCHED")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(
            self.store.load()[1]["candidates"][batched["candidate_id"]]["state"],
            "BATCHED",
        )

    def fetch_evidence(self, value, requests):
        self.fetch_calls.append((copy.deepcopy(value), list(requests)))
        return {
            "evidence": copy.deepcopy(value["evidence"]),
            "context": context_for(value),
            "source_context": [{"text": "Verified fixture evidence."}],
        }

    def attest(self, result):
        self.endpoint.attest(result["receipt"], result["pointer"])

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
        self.assertEqual(parse_decisions(raw_envelope(valid), [self.candidate])[0]["candidate_id"],
                         self.candidate["candidate_id"])
        valid_json = raw_envelope(valid)
        encoded_id = json.dumps(self.candidate["candidate_id"])
        duplicate_key = valid_json.replace(
            '"candidate_id":' + encoded_id,
            '"candidate_id":' + encoded_id + ',"candidate_id":' + encoded_id,
            1,
        )
        with self.assertRaises(ValueError):
            parse_decisions(duplicate_key, [self.candidate])

    def test_curation_progress_defaults_is_mutable_and_does_not_change_revision_identity(self):
        legacy = validate_candidate(self.candidate)
        self.assertEqual(legacy["curation_progress"], {
            "pending_operation": None,
            "next_purpose": None,
            "receipt_reservation_id": None,
        })
        progressed = copy.deepcopy(legacy)
        progressed["curation_progress"] = {
            "pending_operation": "REVISE",
            "next_purpose": "confirmation",
            "receipt_reservation_id": "b" * 64,
        }
        validated = validate_candidate(progressed)
        self.assertEqual(revision_digest(validated), revision_digest(legacy))
        invalid = copy.deepcopy(progressed)
        invalid["curation_progress"]["next_purpose"] = "technical"
        with self.assertRaisesRegex(ValueError, "candidate_curation_progress"):
            validate_candidate(invalid)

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
        request = json.loads(prompt.split("\n", 1)[1])
        self.assertEqual(request["decision_bindings"], [{
            "candidate_id": self.candidate["candidate_id"],
            "revision_digest": revision_digest(self.candidate),
        }])
        for value in ("ADOPT", "REJECT", "OWNER_REQUIRED", "REVISE",
                      "NEED_EVIDENCE", "LOW", "MODERATE", "HIGH", "INVALID"):
            self.assertIn(value, payload["messages"][0]["content"])
        response = {**decision_for(self.candidate), **request["decision_bindings"][0]}
        self.assertEqual(parse_decisions(raw_envelope(response), [self.candidate])[0],
                         response)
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
        openrouter = curator_payload_for(
            {"provider": "openrouter", "model": "vendor/model:free", "max_tokens": 1234},
            "fixture",
        )
        self.assertEqual(groq["response_format"], {"type": "json_object"})
        self.assertNotIn("response_format", nvidia)
        self.assertEqual(groq["messages"][0]["role"], "system")
        self.assertFalse(openrouter["provider"]["allow_fallbacks"])
        self.assertTrue(all(value == 0 for value in openrouter["provider"]["max_price"].values()))

    def test_openrouter_route_requires_live_free_catalog_confirmation(self):
        route = {"provider": "openrouter", "model": "vendor/model:free", "max_tokens": 1024}
        unconfirmed = CuratorProvider(
            [route], {"openrouter": "fixture-key"}, self.endpoint,
            catalog_check=lambda model, key: False,
        )
        confirmed = CuratorProvider(
            [route], {"openrouter": "fixture-key"}, self.endpoint,
            catalog_check=lambda model, key: model.endswith(":free") and key == "fixture-key",
        )
        self.assertEqual(unconfirmed.routes, [])
        self.assertEqual(confirmed.routes, [route])

    def test_attested_resume_zero_calls(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        pending = self.run_curate()
        self.assertEqual(pending["state"], "RECOVERABLE")
        self.assertEqual(pending["reason"], "attestation_pending")
        self.assertNotEqual(pending["state"], "CURATED")
        self.attest(pending)

        resumed = self.run_curate(pending["candidate"], run_id=910)
        self.assertEqual(resumed["state"], "CURATED")
        self.assertEqual(resumed["receipt"]["verdict"], "ADOPT")
        self.assertEqual(resumed["pointer"], pending["pointer"])
        self.assertEqual(self.provider.calls, 1)

    def test_recovery_authenticates_prior_run_bindings_and_consumes_durable_reservation(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        pending = self.run_curate()
        self.assertEqual(pending["reason"], "attestation_pending")
        reservation_id = pending["receipt"]["reservation_id"]
        attempt_context = {**self.context, "reservation_id": reservation_id}

        _, state = self.store.load()
        self.assertEqual(
            state["attempts"][reservation_id]["status"], "RESERVED",
        )
        self.assertEqual(
            state["candidates"][self.candidate["candidate_id"]]
            ["attempts"]["curation"],
            1,
        )
        self.attest(pending)

        recovered = recover_receipt_with_pointer(
            pending["candidate"], reservation_id, attempt_context,
            self.endpoint, self.authority,
        )
        self.assertEqual(recovered["status"], "AUTHENTICATED")
        self.assertEqual(recovered["receipt"]["run_id"], 900)
        self.assertEqual(recovered["receipt"]["run_attempt"], 1)
        self.assertEqual(recovered["receipt"]["job_id"], 901)
        self.assertEqual(recovered["receipt"]["reservation_id"], reservation_id)
        self.assertEqual(
            recovered["receipt"]["policy_identity"], self.context["policy_identity"],
        )

        self.endpoint.runs[900]["run_attempt"] = 2
        self.assertEqual(
            recover_receipt_with_pointer(
                pending["candidate"], reservation_id, attempt_context,
                self.endpoint, self.authority,
            )["status"],
            "UNAUTHENTICATED",
        )
        self.endpoint.runs[900]["run_attempt"] = 1
        self.endpoint.jobs[(900, 1)]["jobs"][0]["id"] = 902
        self.assertEqual(
            recover_receipt_with_pointer(
                pending["candidate"], reservation_id, attempt_context,
                self.endpoint, self.authority,
            )["status"],
            "UNAUTHENTICATED",
        )
        self.endpoint.jobs[(900, 1)]["jobs"][0]["id"] = 901
        self.assertEqual(
            recover_receipt_with_pointer(
                pending["candidate"], "f" * 64, attempt_context,
                self.endpoint, self.authority,
            )["status"],
            "MISSING",
        )
        changed_policy = {**attempt_context, "policy_identity": "0" * 64}
        self.assertEqual(
            recover_receipt_with_pointer(
                pending["candidate"], reservation_id, changed_policy,
                self.endpoint, self.authority,
            )["status"],
            "UNAUTHENTICATED",
        )

        resumed = self.run_curate(pending["candidate"], run_id=910)
        self.assertEqual(resumed["state"], "CURATED")
        self.assertEqual(resumed["receipt"]["reservation_id"], reservation_id)
        self.assertEqual(self.provider.calls, 1)
        _, state = self.store.load()
        self.assertEqual(state["attempts"][reservation_id]["status"], "CONSUMED")
        self.assertEqual(
            state["candidates"][self.candidate["candidate_id"]]
            ["attempts"]["curation"],
            1,
        )

    def test_unattested_adopt_not_curated_or_automatically_retried(self):
        self.provider.responses = [
            raw_envelope(decision_for(self.candidate)),
            raw_envelope(decision_for(self.candidate)),
        ]
        first = self.run_curate()
        self.assertEqual(first["state"], "RECOVERABLE")
        self.assertIsNone(first.get("authenticated"))
        self.assertNotEqual(first["state"], "READY")
        self.endpoint.attest(first["receipt"], first["pointer"], step_success=False, marker=False)
        second = self.run_curate(first["candidate"], run_id=910)
        self.assertEqual(second["state"], "RECOVERABLE")
        self.assertNotEqual(second["state"], "CURATED")
        self.assertEqual(second["reason"], "inference_reservation_unresolved")
        self.assertEqual(self.provider.calls, 1)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["recovery"], 0)
        self.assertEqual(len(state["attempts"]), 1)
        self.assertEqual(next(iter(state["attempts"].values()))["status"], "RESERVED")

    def test_api_visibility_delay_defers_without_new_inference(self):
        self.provider.responses = [
            raw_envelope(decision_for(self.candidate)),
            raw_envelope(decision_for(self.candidate)),
        ]
        first = self.run_curate()
        self.endpoint.fail_find_comments = True
        deferred = self.run_curate(first["candidate"], run_id=915)
        self.assertEqual(deferred["state"], "RECOVERABLE")
        self.assertEqual(deferred["reason"], "receipt_lookup_unavailable")
        self.assertEqual(self.provider.calls, 1)

    def test_exact_risk_in_receipt(self):
        risk_reason = "権限境界に影響するため、所有者による確認が必要です。"
        self.provider.responses = [raw_envelope(decision_for(
            self.candidate, semantic_risk="HIGH", risk_reason=risk_reason,
        ))]
        pending = self.run_curate()
        self.assertEqual(pending["receipt"]["semantic_risk"], "HIGH")
        self.assertEqual(pending["receipt"]["risk_reason"], risk_reason)
        self.assertEqual(pending["state"], "RECOVERABLE")
        self.assertEqual(advance_state(self.candidate, pending)["state"], "RECOVERABLE")

    def test_high_invalid_not_technical_retry(self):
        cases = (
            ("HIGH", "OWNER_REQUIRED"),
            ("INVALID", "REJECTED"),
        )
        for index, (risk, expected_state) in enumerate(cases):
            with self.subTest(risk=risk):
                self.setUp()
                self.provider.responses = [raw_envelope(decision_for(
                    self.candidate, semantic_risk=risk, risk_reason=f"Fixture risk is {risk}.",
                ))]
                pending = self.run_curate(run_id=920 + index * 10)
                self.assertEqual(self.provider.calls, 1)
                self.assertEqual(pending["receipt"]["semantic_risk"], risk)
                self.attest(pending)
                completed = self.run_curate(pending["candidate"], run_id=921 + index * 10)
                self.assertEqual(completed["state"], expected_state)
                self.assertEqual(self.provider.calls, 1)

    def test_independent_candidate_continues(self):
        other = copy.deepcopy(self.candidate)
        other["candidate_id"] = "f" * 64
        state_head, state = self.store.load()
        state["candidates"][other["candidate_id"]] = copy.deepcopy(other)
        self.store.commit(state_head, state)
        self.provider.responses = [
            ValueError("offline fixture failure"),
            ValueError("offline fixture failure"),
            raw_envelope(decision_for(other)),
        ]
        failed = self.run_curate()
        self.assertEqual(failed["state"], "EXHAUSTED")
        self.assertEqual(self.provider.calls, 2)
        independent = self.run_curate(other, context_for(other), run_id=940)
        self.assertEqual(independent["state"], "RECOVERABLE")
        self.assertEqual(self.provider.calls, 3)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][other["candidate_id"]]["attempts"]["curation"], 1)

    def test_http_404_route_is_not_retried_and_reservation_is_preserved(self):
        from urllib.error import HTTPError

        self.provider.responses = [
            HTTPError("https://private.invalid/secret", 404, "secret", None, None),
            raw_envelope(decision_for(self.candidate)),
        ]
        other = copy.deepcopy(self.candidate)
        other["candidate_id"] = "f" * 64
        head, state = self.store.load()
        state["candidates"][other["candidate_id"]] = copy.deepcopy(other)
        self.store.commit(head, state)

        with patch("builtins.print") as output:
            result = self.run_curate()
            independent = self.run_curate(other, context_for(other), run_id=940)

        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(independent["state"], "RECOVERABLE")
        self.assertEqual(independent["reason"], "curator_routes_unavailable")
        messages = " ".join(str(call.args[0]) for call in output.call_args_list)
        self.assertIn("code=http_404", messages)
        self.assertNotIn("private", messages)
        self.assertNotIn("secret", messages)
        _, state = self.store.load()
        self.assertEqual(len(state["attempts"]), 1)
        reservation = next(iter(state["attempts"].values()))
        self.assertEqual(reservation["status"], "RESERVED")
        self.assertEqual(reservation["provider"], "groq")
        self.assertEqual(reservation["model"], "openai/gpt-oss-120b")

    def test_http_404_route_suppression_keeps_alternative_for_independent_candidates(self):
        from urllib.error import HTTPError

        first_route = self.provider.routes[0]
        other_route = {
            "provider": "groq", "model": "meta-llama/llama-4-scout-17b-16e-instruct",
            "max_tokens": 1024,
        }
        self.provider.routes.append(other_route)
        self.provider.route_calls = []
        original_answer = self.provider.answer_items

        def answer(route, prompt):
            self.provider.route_calls.append(route["model"])
            return original_answer(route, prompt)

        self.provider.answer_items = answer
        other = copy.deepcopy(self.candidate)
        other["candidate_id"] = "f" * 64
        head, state = self.store.load()
        state["candidates"][other["candidate_id"]] = copy.deepcopy(other)
        self.store.commit(head, state)
        self.provider.responses = [
            HTTPError("https://private.invalid/secret", 404, "secret", None, None),
            raw_envelope(decision_for(other)),
        ]

        failed = self.run_curate()
        independent = self.run_curate(other, context_for(other), run_id=940)

        self.assertEqual(failed["state"], "RECOVERABLE")
        self.assertEqual(independent["state"], "RECOVERABLE")
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self.provider.route_calls, [
            first_route["model"], other_route["model"],
        ])
        _, state = self.store.load()
        self.assertEqual(len(state["attempts"]), 2)
        failed_reservation = next(
            row for row in state["attempts"].values()
            if row["candidate_id"] == self.candidate["candidate_id"]
        )
        self.assertEqual(failed_reservation["status"], "RESERVED")

    def test_curator_failure_diagnostic_redacts_response_and_credentials(self):
        from urllib.error import HTTPError
        self.provider.responses = [
            HTTPError("https://private.invalid/secret", 429, "secret", None, None),
            ValueError("private credential"),
        ]
        with patch("builtins.print") as output:
            result = self.run_curate()
        self.assertEqual(result["reason"], "technical_recovery_exhausted")
        self.assertEqual(self.provider.calls, 2)
        messages = " ".join(str(call.args[0]) for call in output.call_args_list)
        self.assertIn("code=http_429", messages)
        self.assertIn("code=validation_error", messages)
        self.assertNotIn("private", messages)
        self.assertNotIn("secret", messages)

    def test_decision_failure_reports_exact_safe_contract_code(self):
        wrong = {**decision_for(self.candidate), "revision_digest": "e" * 64}
        self.provider.responses = [raw_envelope(wrong), "secret-not-json"]
        with patch("builtins.print") as output:
            result = self.run_curate()
        self.assertEqual(result["reason"], "technical_recovery_exhausted")
        self.assertEqual(self.provider.calls, 2)
        messages = " ".join(str(call.args[0]) for call in output.call_args_list)
        self.assertIn("stage=decision code=answer_revision_digest", messages)
        self.assertIn("stage=decision code=decision_response_json", messages)
        self.assertNotIn("secret-not-json", messages)
        self.assertEqual(knowledge_curator._decision_diagnostic(ValueError("secret")),
                         "validation_error")

    def test_deterministic_pipeline_refusals_are_held_without_retry(self):
        reasons = (
            "pipeline_control_required",
            "pipeline_route_unavailable",
            "live_control_changed_before_inference",
            "inference_reconcile_required",
        )
        for index, reason in enumerate(reasons):
            with self.subTest(reason=reason):
                state = empty_state()
                state["candidates"][self.candidate["candidate_id"]] = copy.deepcopy(
                    self.candidate,
                )
                self.store = InMemoryStore(state)
                self.provider.calls = 0
                self.provider.responses = [ValueError(reason)]

                result = self.run_curate(run_id=960 + index * 2)

                self.assertEqual(result["state"], "RECOVERABLE")
                self.assertEqual(result["reason"], reason)
                self.assertEqual(self.provider.calls, 1)
                _, state = self.store.load()
                self.assertEqual(len(state["attempts"]), 1)
                self.assertEqual(
                    state["candidates"][self.candidate["candidate_id"]]["state"],
                    "RECOVERABLE",
                )
                self.assertEqual(
                    state["candidates"][self.candidate["candidate_id"]]["attempts"]["recovery"],
                    0,
                )
                self.assertEqual(
                    next(iter(state["attempts"].values()))["status"],
                    "RESERVED",
                )

    def test_invalid_response_gets_one_durable_technical_retry(self):
        self.provider.responses = ["not-json", raw_envelope(decision_for(self.candidate))]
        result = self.run_curate()
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(self.provider.calls, 2)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["curation"], 2)
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["recovery"], 1)
        attempts = sorted(state["attempts"].values(), key=lambda row: row["reserved_at"])
        self.assertEqual([row["status"] for row in attempts], ["CONSUMED", "RESERVED"])
        self.assertNotIn("not-json", canonical(state).decode("utf-8"))
        self.attest(result)
        resumed = self.run_curate(result["candidate"], run_id=962)
        self.assertEqual(resumed["state"], "CURATED")
        _, state = self.store.load()
        self.assertEqual(
            [row["status"] for row in sorted(
                state["attempts"].values(), key=lambda row: row["reserved_at"],
            )],
            ["CONSUMED", "CONSUMED"],
        )

    def test_invalid_response_does_not_block_next_day_confirmation_after_wait_quota(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Revised fixture guidance."
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            "not-json",
            raw_envelope(decision_for(
                self.candidate, verdict="REVISE", revision_or_null=revised,
            )),
            raw_envelope(decision_for(revised)),
        ]

        first = self.run_curate()
        self.assertEqual(self.provider.calls, 2)
        self.attest(first)
        head, state = self.store.load()
        state["budgets"]["curator"].update(daily=10, monthly=10)
        self.store.commit(head, state)

        waiting = self.run_curate(first["candidate"], run_id=963)
        self.assertEqual(waiting["reason"], "WAIT_QUOTA")
        self.assertEqual(
            waiting["candidate"]["curation_progress"]["next_purpose"],
            "confirmation",
        )
        _, state = self.store.load()
        self.assertEqual(
            sorted(row["status"] for row in state["attempts"].values()),
            ["CONSUMED", "CONSUMED"],
        )

        self.clock.instant = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        resumed = self.run_curate(
            waiting["candidate"], context_for(revised), run_id=964,
        )
        self.assertEqual(resumed["state"], "RECOVERABLE")
        self.assertEqual(resumed["receipt"]["revision_digest"], revision_digest(revised))
        self.assertEqual(self.provider.calls, 3)
        _, state = self.store.load()
        self.assertEqual(
            [row["purpose"] for row in sorted(
                state["attempts"].values(), key=lambda row: row["reserved_at"],
            )],
            ["initial", "technical", "confirmation"],
        )

    def test_concurrent_reservation_count_is_not_lost_after_response(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]

        def reserve_competing_attempt():
            head, state = self.store.load()
            reserve(
                state,
                self.candidate["candidate_id"],
                {
                    "kind": "curator",
                    "provider": "groq",
                    "model": "openai/gpt-oss-120b",
                    "purpose": "technical",
                },
                self.clock(),
            )
            self.store.commit(head, state)

        self.provider.on_answer = reserve_competing_attempt
        self.run_curate()
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["curation"], 2)
        self.assertEqual(len(state["attempts"]), 2)

    def _historical_fixture(self, *, changed_policy=False, changed_context=False):
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        pending = self.run_curate()
        self.attest(pending)
        self.endpoint.committed_maintenance_bindings["e" * 40] = {
            "control_epoch": self.authority["control_epoch"],
            "writer_authority": "pipeline",
            "pipeline_mode": "assisted",
            "workflow_blob_sha": "f" * 40,
            "policy_identity": "d" * 64,
        }
        self.authority["master_sha"] = "a" * 40
        context = {**self.context, "master_sha": "a" * 40}
        if changed_policy:
            context["policy_identity"] = "b" * 64
        if changed_context:
            context["context_digest"] = "b" * 64
        return pending, context

    def test_compatible_historical_receipt_recovers_without_new_inference(self):
        pending, context = self._historical_fixture()
        result = self.run_curate(pending["candidate"], context, run_id=950)
        self.assertTrue(result["authenticated"])
        self.assertEqual(result["state"], "CURATED")
        self.assertEqual(result["receipt"]["master_sha"], "e" * 40)
        self.assertEqual(result["pointer"], pending["pointer"])
        self.assertEqual(self.provider.calls, 1)
        state = self.store.load()[1]
        self.assertEqual(state["attempts"][pending["receipt"]["reservation_id"]]["status"],
                         "CONSUMED")
        self.assertEqual(state["budgets"]["curator"]["daily"], 1)

    def test_invalid_historical_master_is_unusable_without_history_lookup(self):
        pending, context = self._historical_fixture()
        comment_key = (
            pending["pointer"]["issue_number"], pending["pointer"]["comment_id"],
        )
        original_comment = copy.deepcopy(self.endpoint.comments[comment_key])
        reservation_id = pending["receipt"]["reservation_id"]
        state = self.store.load()[1]

        for master in (None, "not-a-git-sha"):
            with self.subTest(master=master):
                receipt = copy.deepcopy(pending["receipt"])
                if master is None:
                    receipt.pop("master_sha")
                else:
                    receipt["master_sha"] = master
                self.endpoint.comments[comment_key]["body"] = (
                    knowledge_state._comment_body(receipt)
                )
                with patch.object(
                    self.endpoint, "committed_maintenance_issuer_binding",
                ) as lookup:
                    recovered = recover_receipt_with_pointer(
                        pending["candidate"], reservation_id,
                        {**context, "reservation_id": reservation_id},
                        self.endpoint, self.authority,
                        reservation=state["attempts"][reservation_id],
                    )
                self.assertEqual(recovered["status"], "UNAUTHENTICATED")
                lookup.assert_not_called()

        self.endpoint.comments[comment_key] = original_comment

    def test_epoch2_receipt_is_settled_not_adopted_under_epoch4_authority(self):
        self.authority["control_epoch"] = 2
        self.context["control_epoch"] = 2
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        pending = self.run_curate()
        self.attest(pending)
        self.endpoint.committed_maintenance_bindings["e" * 40] = {
            "control_epoch": 2,
            "writer_authority": "pipeline",
            "pipeline_mode": "assisted",
            "workflow_blob_sha": "f" * 40,
            "policy_identity": "d" * 64,
        }
        self.authority.update({
            "master_sha": "a" * 40,
            "control_epoch": 4,
        })
        current_context = {
            **self.context,
            "master_sha": "a" * 40,
            "control_epoch": 4,
        }

        result = self.run_curate(
            pending["candidate"], current_context, run_id=950,
        )

        self.assertFalse(result.get("authenticated", False))
        self.assertEqual(result["reason"], "historical_receipt_settled")
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertNotIn("decision", result)
        self.assertEqual(self.provider.calls, 1)
        state = self.store.load()[1]
        self.assertEqual(
            state["attempts"][pending["receipt"]["reservation_id"]]["status"],
            "CONSUMED",
        )

    def test_changed_historical_policy_or_context_settles_only_then_recurates(self):
        pending, context = self._historical_fixture(changed_policy=True, changed_context=True)
        result = self.run_curate(pending["candidate"], context, run_id=950)
        self.assertEqual(result["reason"], "historical_receipt_settled")
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertFalse(result.get("authenticated", False))
        self.assertNotIn("decision", result)
        self.assertEqual(self.provider.calls, 1)
        state = self.store.load()[1]
        self.assertEqual(state["attempts"][pending["receipt"]["reservation_id"]]["status"],
                         "CONSUMED")
        self.assertEqual(state["budgets"]["curator"]["daily"], 1)
        self.clock.instant += timedelta(days=1)
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        fresh = self.run_curate(result["candidate"], context, run_id=960)
        self.assertEqual(fresh["reason"], "attestation_pending")
        self.assertEqual(fresh["receipt"]["master_sha"], "a" * 40)
        self.assertEqual(fresh["receipt"]["policy_identity"], "b" * 64)
        self.assertEqual(self.provider.calls, 2)
        self.attest(fresh)
        adopted = self.run_curate(fresh["candidate"], context, run_id=970)
        self.assertEqual(adopted["state"], "CURATED")
        self.assertTrue(adopted["authenticated"])
        before = self.store.load()[1]
        old_id = pending["receipt"]["reservation_id"]
        fresh_id = fresh["receipt"]["reservation_id"]
        self.assertNotEqual(old_id, fresh_id)
        self.assertEqual(len(before["attempts"]), 2)
        for ident in (old_id, fresh_id):
            self.assertEqual(before["attempts"][ident]["status"], "CONSUMED")

        resumed = self.run_curate(adopted["candidate"], context, run_id=980)
        self.assertTrue(resumed["authenticated"])
        self.assertEqual(resumed["state"], "CURATED")
        self.assertEqual(resumed["receipt"], fresh["receipt"])
        self.assertEqual(resumed["decision"], fresh["receipt"])
        self.assertEqual(resumed["pointer"], fresh["pointer"])
        self.assertNotEqual(resumed["pointer"], pending["pointer"])
        self.assertNotEqual(resumed.get("reason"), "multiple_authenticated_receipts")
        self.assertEqual(self.provider.calls, 2)
        # Full state equality covers the durable attempt counters, reservation
        # status and all quota fields (including refunds/usage).
        self.assertEqual(self.store.load()[1], before)

        # The new exception must not hide two currently valid decisions.
        real_recover = recover_receipt_with_pointer
        def two_current_receipts(*args, **kwargs):
            recovered = real_recover(*args, **kwargs)
            if recovered["status"] == "STALE_AUTHENTICATED":
                return {**recovered, "status": "AUTHENTICATED"}
            return recovered
        with patch("knowledge_curator.recover_receipt_with_pointer",
                   side_effect=two_current_receipts):
            duplicate = self.run_curate(adopted["candidate"], context, run_id=981)
        self.assertFalse(duplicate.get("authenticated", False))
        self.assertEqual(duplicate["reason"], "multiple_authenticated_receipts")
        self.assertEqual(self.store.load()[1], before)

        # A matching old receipt without its original attestation must not
        # be treated as settled accounting evidence.
        self.endpoint.attest(pending["receipt"], pending["pointer"], marker=False)
        invalid = self.run_curate(adopted["candidate"], context, run_id=982)
        self.assertFalse(invalid.get("authenticated", False))
        self.assertNotIn("decision", invalid)
        self.assertEqual(invalid["reason"], "receipt_conflict")
        self.assertEqual(self.store.load()[1], before)
        self.attest(pending)

        # A stale receipt on its own must never authorize adoption.
        key = (fresh["pointer"]["issue_number"], fresh["pointer"]["comment_id"])
        comment = self.endpoint.comments.pop(key)
        try:
            stale_only = self.run_curate(adopted["candidate"], context, run_id=983)
            self.assertFalse(stale_only.get("authenticated", False))
            self.assertNotIn("decision", stale_only)
            self.assertEqual(self.store.load()[1], before)
        finally:
            self.endpoint.comments[key] = comment

        # A reserved attempt does not hide multiple authenticated decisions.
        unresolved_state = copy.deepcopy(before)
        unresolved_state["attempts"][old_id]["status"] = "RESERVED"
        self.store = InMemoryStore(unresolved_state)
        unresolved = self.run_curate(adopted["candidate"], context, run_id=984)
        self.assertFalse(unresolved.get("authenticated", False))
        self.assertEqual(unresolved["reason"], "multiple_authenticated_receipts")
        self.assertEqual(self.store.load()[1], unresolved_state)
        self.assertEqual(self.provider.calls, 2)

    def test_invalid_matching_receipt_blocks_historical_settlement(self):
        pending, context = self._historical_fixture(changed_policy=True)
        original_comment = self.endpoint.get_comment(
            pending["pointer"]["issue_number"], pending["pointer"]["comment_id"],
        )
        self.endpoint.create_comment(
            pending["pointer"]["issue_number"], original_comment["body"],
        )
        before = self.store.load()[1]

        result = self.run_curate(pending["candidate"], context, run_id=950)

        self.assertFalse(result.get("authenticated", False))
        self.assertEqual(result["state"], "OWNER_REQUIRED")
        self.assertEqual(result["reason"], "receipt_conflict")
        after = self.store.load()[1]
        reservation_id = pending["receipt"]["reservation_id"]
        self.assertEqual(after["attempts"], before["attempts"])
        self.assertEqual(after["attempts"][reservation_id]["status"], "RESERVED")
        self.assertEqual(
            after["budgets"]["curator"], before["budgets"]["curator"],
        )
        self.assertEqual(self.provider.calls, 1)

    def test_historical_settlement_after_revision_resumes_only_current_receipt(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Revised fixture guidance."
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            raw_envelope(decision_for(self.candidate, verdict="REVISE", revision_or_null=revised)),
            raw_envelope(decision_for(revised)),
        ]
        initial = self.run_curate()
        self.attest(initial)
        old = self.run_curate(initial["candidate"], run_id=940)
        self.attest(old)
        self.assertEqual(old["candidate"]["revision"], 2)
        self.authority["master_sha"] = "a" * 40
        context = {**context_for(revised), "master_sha": "a" * 40,
                   "policy_identity": "b" * 64, "context_digest": "b" * 64}
        self.endpoint.committed_maintenance_bindings["e" * 40] = {
            "control_epoch": self.authority["control_epoch"],
            "writer_authority": "pipeline",
            "pipeline_mode": "assisted",
            "workflow_blob_sha": "f" * 40,
            "policy_identity": "d" * 64,
        }
        old_id = old["receipt"]["reservation_id"]
        prior_id = initial["receipt"]["reservation_id"]
        state = self.store.load()[1]
        recovery_candidate = copy.deepcopy(old["candidate"])
        recovery_candidate["attempts"]["revision"] = max(
            1, recovery_candidate["attempts"]["revision"],
        )
        recovery_reservation = copy.deepcopy(state["attempts"][old_id])
        recovery_reservation["status"] = "CONSUMED"
        other_revision_receipt = {
            **old["receipt"],
            "revision_digest": revision_digest(initial["candidate"]),
        }
        other_revision_comment = self.endpoint.create_comment(
            old["pointer"]["issue_number"],
            knowledge_state._comment_body(other_revision_receipt),
        )
        original_key = (
            old["pointer"]["issue_number"], old["pointer"]["comment_id"],
        )
        original_comment = self.endpoint.comments.pop(original_key)
        other_revision_only = recover_receipt_with_pointer(
            recovery_candidate, old_id, {**context, "reservation_id": old_id},
            self.endpoint, self.authority, reservation=recovery_reservation,
        )
        self.assertEqual(other_revision_only["status"], "OTHER_REVISION")
        self.endpoint.comments[original_key] = original_comment
        conflicting = recover_receipt_with_pointer(
            recovery_candidate, old_id, {**context, "reservation_id": old_id},
            self.endpoint, self.authority, reservation=recovery_reservation,
        )
        self.assertEqual(conflicting["status"], "CONFLICT")
        self.endpoint.comments.pop(
            (old["pointer"]["issue_number"], other_revision_comment["id"]),
        )
        # The unrelated prior revision must not require historical Git data.
        with patch.object(self.endpoint, "committed_maintenance_issuer_binding",
                          side_effect=OSError("history unavailable")) as lookup:
            prior = recover_receipt_with_pointer(
                old["candidate"], prior_id, {**context, "reservation_id": prior_id},
                self.endpoint, self.authority, reservation=state["attempts"][prior_id],
            )
            self.assertEqual(prior["status"], "OTHER_REVISION")
            lookup.assert_not_called()
            matching = recover_receipt_with_pointer(
                old["candidate"], old_id, {**context, "reservation_id": old_id},
                self.endpoint, self.authority, reservation=state["attempts"][old_id],
            )
            self.assertEqual(matching["status"], "UNAVAILABLE")
            lookup.assert_called_once_with("e" * 40)
        # Candidate mismatch also cannot trigger a history lookup.
        wrong = {**old["receipt"], "candidate_id": "0" * 64}
        with patch("knowledge_state._receipt_from_comment", return_value=wrong), \
                patch.object(self.endpoint, "committed_maintenance_issuer_binding") as lookup:
            mismatch = recover_receipt_with_pointer(
                old["candidate"], old_id, {**context, "reservation_id": old_id},
                self.endpoint, self.authority, reservation=state["attempts"][old_id],
            )
            self.assertEqual(mismatch["status"], "UNAUTHENTICATED")
            lookup.assert_not_called()

        settled = self.run_curate(old["candidate"], context, run_id=950)
        self.assertEqual(settled["reason"], "historical_receipt_settled")
        self.clock.instant += timedelta(days=1)
        self.provider.responses = [raw_envelope(decision_for(revised))]
        fresh = self.run_curate(settled["candidate"], context, run_id=960)
        self.assertEqual(fresh["reason"], "attestation_pending")
        self.attest(fresh)
        curated = self.run_curate(fresh["candidate"], context, run_id=970)
        self.assertTrue(curated["authenticated"])
        self.assertEqual(curated["state"], "CURATED")
        before = self.store.load()[1]
        self.assertEqual(len(before["attempts"]), 3)
        self.assertTrue(all(row["status"] == "CONSUMED" for row in before["attempts"].values()))
        resumed = self.run_curate(curated["candidate"], context, run_id=980)
        self.assertTrue(resumed["authenticated"])
        self.assertEqual(resumed["state"], "CURATED")
        self.assertEqual(resumed["receipt"], fresh["receipt"])
        self.assertEqual(resumed["pointer"], fresh["pointer"])
        self.assertEqual(self.provider.calls, 3)
        self.assertEqual(self.store.load()[1], before)
        # Revision history must not suppress an invalid current-revision receipt.
        self.endpoint.attest(old["receipt"], old["pointer"], marker=False)
        held = self.run_curate(curated["candidate"], context, run_id=981)
        self.assertFalse(held.get("authenticated", False))
        self.assertEqual(held["reason"], "receipt_conflict")
        self.assertEqual(self.store.load()[1], before)
        self.assertEqual(self.provider.calls, 3)

    def test_historical_receipt_without_exact_log_remains_reserved(self):
        pending, context = self._historical_fixture(changed_policy=True)
        self.endpoint.attest(pending["receipt"], pending["pointer"], marker=False)
        result = self.run_curate(pending["candidate"], context, run_id=950)
        self.assertEqual(result["reason"], "inference_reservation_unresolved")
        self.assertEqual(self.provider.calls, 1)
        state = self.store.load()[1]
        self.assertEqual(state["attempts"][pending["receipt"]["reservation_id"]]["status"],
                         "RESERVED")

    def test_historical_receipt_route_mismatch_does_not_settle(self):
        pending, context = self._historical_fixture(changed_policy=True)
        head, state = self.store.load()
        reservation = state["attempts"][pending["receipt"]["reservation_id"]]
        reservation.update(provider="openrouter", model="fixture/model:free")
        self.store.commit(head, state)
        result = self.run_curate(pending["candidate"], context, run_id=950)
        self.assertEqual(result["reason"], "inference_reservation_unresolved")
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.store.load()[1]["attempts"][
            pending["receipt"]["reservation_id"]]["status"], "RESERVED")

    def test_historical_policy_mismatch_does_not_settle(self):
        pending, context = self._historical_fixture(changed_policy=True)
        self.endpoint.committed_maintenance_bindings["e" * 40][
            "policy_identity"
        ] = "0" * 64
        result = self.run_curate(pending["candidate"], context, run_id=950)
        self.assertEqual(result["reason"], "inference_reservation_unresolved")
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.store.load()[1]["attempts"][
            pending["receipt"]["reservation_id"]]["status"], "RESERVED")

    def test_valid_reject_is_never_retried(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate, verdict="REJECT"))]
        pending = self.run_curate()
        self.attest(pending)
        result = self.run_curate(pending["candidate"], run_id=950)
        self.assertEqual(result["state"], "REJECTED")
        self.assertEqual(result["receipt"]["verdict"], "REJECT")
        self.assertEqual(self.provider.calls, 1)

    def test_old_revision_receipt_cannot_approve_new_digest(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Changed fixture guidance."
        revised["attempts"]["revision"] = 1
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            raw_envelope(decision_for(self.candidate)),
            raw_envelope(decision_for(revised, verdict="REJECT")),
        ]
        first = self.run_curate()
        self.attest(first)
        revised["attempts"]["curation"] = first["candidate"]["attempts"]["curation"]
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        head, state = self.store.load()
        state["candidates"][revised["candidate_id"]] = copy.deepcopy(revised)
        self.store.commit(head, state)
        result = self.run_curate(revised, context_for(revised), run_id=960)
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(result["reason"], "inference_reservation_unresolved")
        self.assertNotIn("receipt", result)
        self.assertEqual(self.provider.calls, 1)

    def test_revision_requires_exact_one_confirmation(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Revised fixture guidance."
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            raw_envelope(decision_for(self.candidate, verdict="REVISE", revision_or_null=revised)),
            raw_envelope(decision_for(revised)),
        ]
        initial = self.run_curate()
        self.assertEqual(initial["state"], "RECOVERABLE")
        self.attest(initial)
        confirmation = self.run_curate(initial["candidate"], run_id=970)
        self.assertEqual(confirmation["state"], "RECOVERABLE")
        self.assertEqual(confirmation["candidate"]["revision"], 2)
        self.assertEqual(confirmation["receipt"]["revision_digest"], revision_digest(revised))
        self.assertEqual(self.provider.calls, 2)
        self.attest(confirmation)
        completed = self.run_curate(
            confirmation["candidate"], context_for(revised), run_id=980,
        )
        self.assertEqual(completed["state"], "CURATED")
        self.assertEqual(completed["receipt"]["revision_digest"], revision_digest(revised))
        self.assertEqual(self.provider.calls, 2)

    def test_need_evidence_during_confirmation_requires_owner_review(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Revised fixture guidance."
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            raw_envelope(decision_for(
                self.candidate, verdict="REVISE", revision_or_null=revised,
            )),
            raw_envelope(decision_for(
                revised,
                verdict="NEED_EVIDENCE",
                evidence_requests=["適用範囲を確認してください。"],
            )),
        ]
        first = self.run_curate()
        self.attest(first)
        confirmation = self.run_curate(first["candidate"], run_id=971)
        self.assertEqual(confirmation["state"], "RECOVERABLE")
        self.attest(confirmation)
        fetch_calls = []

        def unexpected_fetch(value, requests):
            fetch_calls.append((value, requests))
            raise AssertionError("confirmation must not trigger evidence expansion")

        result = self.run_curate(
            confirmation["candidate"],
            context_for(revised),
            fetch=unexpected_fetch,
            run_id=972,
        )

        self.assertEqual(result["state"], "OWNER_REQUIRED")
        self.assertEqual(result["reason"], "confirmation_requires_evidence")
        self.assertEqual(fetch_calls, [])
        self.assertEqual(self.provider.calls, 2)

    def test_revision_evidence_failure_resumes_before_confirmation_without_double_charge(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Revised fixture guidance."
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            raw_envelope(decision_for(
                self.candidate, verdict="REVISE", revision_or_null=revised,
            )),
            raw_envelope(decision_for(revised)),
        ]
        first = self.run_curate()
        self.attest(first)
        fetch_calls = []

        def failing_fetch(value, requests):
            fetch_calls.append((value, requests))
            raise RuntimeError("fixture revision evidence unavailable")

        result = self.run_curate(first["candidate"], fetch=failing_fetch, run_id=985)
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(result["reason"], "revision_evidence_unavailable")
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["revision"], 1)
        progress = state["candidates"][self.candidate["candidate_id"]]["curation_progress"]
        self.assertEqual(progress["pending_operation"], "REVISE")
        self.assertEqual(progress["receipt_reservation_id"], first["receipt"]["reservation_id"])

        resumed = self.run_curate(result["candidate"], run_id=986)
        self.assertEqual(resumed["state"], "RECOVERABLE")
        self.assertEqual(resumed["candidate"]["revision"], 2)
        self.assertEqual(resumed["receipt"]["revision_digest"], revision_digest(revised))
        _, state = self.store.load()
        saved = state["candidates"][self.candidate["candidate_id"]]
        self.assertEqual(saved["attempts"]["revision"], 1)
        self.assertIsNone(saved["curation_progress"]["next_purpose"])
        self.assertIsNone(saved["curation_progress"]["pending_operation"])
        self.assertEqual(
            [row["purpose"] for row in state["attempts"].values()
             if row["candidate_id"] == self.candidate["candidate_id"]][-1],
            "confirmation",
        )
        reservation = state["attempts"][first["receipt"]["reservation_id"]]
        self.assertEqual(reservation["status"], "CONSUMED")
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(self.provider.calls, 2)

    def test_replayed_adopt_receipt_does_not_regress_batched_candidate(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        pending = self.run_curate()
        self.attest(pending)
        head, state = self.store.load()
        state["candidates"][self.candidate["candidate_id"]]["state"] = "BATCHED"
        self.store.commit(head, state)

        replayed = self.run_curate(pending["candidate"], run_id=987)
        self.assertEqual(replayed["state"], "BATCHED")
        self.assertEqual(self.provider.calls, 1)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["state"], "BATCHED")

    def test_batched_candidate_reuses_consumed_receipt_with_separate_reserved_attempt(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        pending = self.run_curate()
        self.attest(pending)
        authenticated = self.run_curate(pending["candidate"], run_id=987)
        self.assertTrue(authenticated["authenticated"])
        self.assertEqual(authenticated["decision"]["verdict"], "ADOPT")

        head, state = self.store.load()
        candidate_id = self.candidate["candidate_id"]
        state["candidates"][candidate_id]["state"] = "BATCHED"
        outstanding = reserve(
            state,
            candidate_id,
            {
                "kind": "curator",
                "provider": "groq",
                "model": "openai/gpt-oss-120b",
                "purpose": "initial",
            },
            self.clock(),
        )
        self.assertEqual(outstanding["status"], "RESERVED")
        self.store.commit(head, state)
        before = copy.deepcopy(state)

        replayed = self.run_curate(authenticated["candidate"], run_id=988)

        self.assertTrue(replayed.get("authenticated", False), replayed)
        self.assertEqual(replayed["state"], "BATCHED")
        self.assertEqual(replayed["decision"]["verdict"], "ADOPT")
        self.assertEqual(self.provider.calls, 1)
        _, after = self.store.load()
        self.assertEqual(after["attempts"], before["attempts"])
        self.assertEqual(after["attempts"][outstanding["reservation_id"]]["status"], "RESERVED")
        self.assertEqual(after["budgets"], before["budgets"])

    def test_batched_candidate_rejects_unattested_receipt_for_separate_reservation(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        pending = self.run_curate()
        self.attest(pending)
        authenticated = self.run_curate(pending["candidate"], run_id=987)
        self.assertTrue(authenticated["authenticated"])

        head, state = self.store.load()
        candidate_id = self.candidate["candidate_id"]
        state["candidates"][candidate_id]["state"] = "BATCHED"
        outstanding = reserve(
            state,
            candidate_id,
            {
                "kind": "curator",
                "provider": "groq",
                "model": "openai/gpt-oss-120b",
                "purpose": "initial",
            },
            self.clock(),
        )
        self.store.commit(head, state)
        unauthenticated = copy.deepcopy(authenticated["decision"])
        unauthenticated["reservation_id"] = outstanding["reservation_id"]
        self.endpoint.create_comment(
            self.endpoint.issue_number,
            knowledge_state._comment_body(unauthenticated),
        )
        before = copy.deepcopy(self.store.load()[1])

        replayed = self.run_curate(authenticated["candidate"], run_id=988)

        self.assertFalse(replayed.get("authenticated", False), replayed)
        self.assertEqual(replayed["state"], "BATCHED", replayed)
        self.assertEqual(replayed["reason"], "receipt_conflict")
        self.assertEqual(self.provider.calls, 1)
        _, after = self.store.load()
        self.assertEqual(after, before)
        self.assertEqual(after["attempts"][outstanding["reservation_id"]]["status"], "RESERVED")

    def test_saved_evidence_purpose_survives_wait_quota(self):
        expanded = copy.deepcopy(self.candidate)
        expanded["revision"] = 2
        expanded["evidence"].append({
            "source_id": "official-docs",
            "source_sha256": self.candidate["source_sha256"],
            "locator": {
                "unit": "unicode-codepoint", "start": 35, "end": 47,
                "excerpt_sha256": "e" * 64,
            },
        })
        expanded["attempts"].update(
            curation=1, recovery=1, revision=1, evidence=1,
        )
        expanded["state"] = "RECOVERABLE"
        expanded["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        expanded["curation_progress"] = {
            "pending_operation": None,
            "next_purpose": "evidence",
            "receipt_reservation_id": None,
        }
        state = empty_state()
        state["candidates"][expanded["candidate_id"]] = copy.deepcopy(expanded)
        reserve(
            state, expanded["candidate_id"],
            {
                "kind": "curator", "provider": "groq",
                "model": "openai/gpt-oss-120b", "purpose": "confirmation",
                "reservation_id": "c" * 64,
            },
            datetime(2026, 12, 4, 11, 59, tzinfo=timezone.utc),
        )
        state["attempts"]["c" * 64]["status"] = "CONSUMED"
        state["budgets"]["curator"].update(day_utc="2026-12-04", month_utc="2026-12",
                                           daily=10, monthly=10)
        self.store = InMemoryStore(state)

        waiting = self.run_curate(expanded, context_for(expanded), run_id=988)
        self.assertEqual(waiting["reason"], "WAIT_QUOTA")
        self.assertEqual(waiting["candidate"]["curation_progress"]["next_purpose"], "evidence")
        self.assertEqual(self.provider.calls, 0)

        head, state = self.store.load()
        state["budgets"]["curator"].update(daily=0, last_request=0)
        self.store.commit(head, state)
        self.provider.responses = [raw_envelope(decision_for(expanded))]
        pending = self.run_curate(waiting["candidate"], context_for(expanded), run_id=989)
        self.assertEqual(pending["state"], "RECOVERABLE")
        self.assertEqual(self.provider.calls, 1)
        _, state = self.store.load()
        purposes = [
            row["purpose"] for row in state["attempts"].values()
            if row["candidate_id"] == expanded["candidate_id"]
        ]
        self.assertEqual(purposes[-1], "evidence")

    def test_reconciled_technical_retry_does_not_block_unreserved_confirmation(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["attempts"].update(curation=0, recovery=1, revision=1)
        revised["state"] = "RECOVERABLE"
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        state = empty_state()
        state["candidates"][revised["candidate_id"]] = copy.deepcopy(revised)
        reserve(
            state, revised["candidate_id"],
            {
                "kind": "curator", "provider": "groq",
                "model": "openai/gpt-oss-120b", "purpose": "technical",
                "reservation_id": "d" * 64,
            },
            datetime(2026, 12, 4, 11, 59, tzinfo=timezone.utc),
        )
        # An already reconciled historical attempt may precede a separate
        # confirmation; an ambiguous outstanding reservation may not.
        state["attempts"]["d" * 64]["status"] = "CONSUMED"
        self.store = InMemoryStore(state)
        self.provider.responses = [raw_envelope(decision_for(revised))]

        pending = self.run_curate(revised, context_for(revised), run_id=990)
        self.assertEqual(pending["state"], "RECOVERABLE")
        self.assertEqual(self.provider.calls, 1)
        _, state = self.store.load()
        purposes = [
            row["purpose"] for row in state["attempts"].values()
            if row["candidate_id"] == revised["candidate_id"]
        ]
        self.assertEqual(purposes[-1], "confirmation")

    def test_evidence_request_expands_once(self):
        expanded = copy.deepcopy(self.candidate["evidence"])
        expanded.append({
            "source_id": "official-docs",
            "source_sha256": self.candidate["source_sha256"],
            "locator": {
                "unit": "unicode-codepoint", "start": 35, "end": 47,
                "excerpt_sha256": "e" * 64,
            },
        })
        self.provider.responses = [
            raw_envelope(decision_for(
                self.candidate, verdict="NEED_EVIDENCE",
                evidence_requests=["取得した記述の直後にある適用条件を確認してください。"],
            )),
            # The implementation must bind this response to the expanded exact revision.
        ]
        first = self.run_curate()
        self.attest(first)
        expanded_candidate = copy.deepcopy(self.candidate)
        expanded_candidate["revision"] = 2
        expanded_candidate["evidence"] = expanded
        expanded_candidate["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses.append(raw_envelope(decision_for(expanded_candidate)))

        def fetch_expanded(value, requests):
            self.fetch_calls.append((copy.deepcopy(value), list(requests)))
            source_view = copy.deepcopy(value)
            source_view["evidence"] = copy.deepcopy(expanded)
            return {
                "evidence": copy.deepcopy(expanded),
                "context": context_for(source_view),
                "source_context": [{"text": "Verified expanded fixture evidence."}],
            }

        evaluated = self.run_curate(first["candidate"], fetch=fetch_expanded, run_id=990)
        self.assertEqual(evaluated["state"], "RECOVERABLE")
        self.assertEqual(evaluated["candidate"]["evidence"], expanded)
        self.assertEqual(evaluated["receipt"]["revision_digest"], revision_digest(expanded_candidate))
        self.assertEqual(len(self.fetch_calls), 1)
        self.assertEqual(self.provider.calls, 2)

    def test_reordered_existing_evidence_is_not_an_evidence_expansion(self):
        base = copy.deepcopy(self.candidate)
        base["evidence"].append({
            "source_id": "official-docs",
            "source_sha256": base["source_sha256"],
            "locator": {
                "unit": "unicode-codepoint", "start": 35, "end": 47,
                "excerpt_sha256": "e" * 64,
            },
        })
        head, state = self.store.load()
        state["candidates"][base["candidate_id"]] = copy.deepcopy(base)
        self.store.commit(head, state)
        self.context = context_for(base)
        self.provider.responses = [raw_envelope(decision_for(
            base, verdict="NEED_EVIDENCE",
            evidence_requests=["追加条件を確認してください。"],
        ))]
        pending = self.run_curate(base)
        self.attest(pending)

        def reordered_fetch(value, requests):
            reversed_evidence = list(reversed(value["evidence"]))
            source_view = copy.deepcopy(value)
            source_view["evidence"] = reversed_evidence
            return {"evidence": reversed_evidence, "context": context_for(source_view)}

        result = self.run_curate(
            pending["candidate"], context_for(base), fetch=reordered_fetch, run_id=991,
        )
        self.assertEqual(result["candidate"]["revision"], 1)
        self.assertEqual(result["candidate"]["evidence"], base["evidence"])
        self.assertEqual(self.provider.calls, 1)

    def test_need_evidence_after_bounded_expansion_does_not_infer_again(self):
        expanded = copy.deepcopy(self.candidate["evidence"])
        expanded.append({
            "source_id": "official-docs",
            "source_sha256": self.candidate["source_sha256"],
            "locator": {
                "unit": "unicode-codepoint", "start": 35, "end": 47,
                "excerpt_sha256": "e" * 64,
            },
        })
        expanded_candidate = copy.deepcopy(self.candidate)
        expanded_candidate["revision"] = 2
        expanded_candidate["evidence"] = expanded
        expanded_candidate["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            raw_envelope(decision_for(
                self.candidate, verdict="NEED_EVIDENCE",
                evidence_requests=["追加条件を確認してください。"],
            )),
            raw_envelope(decision_for(
                expanded_candidate, verdict="NEED_EVIDENCE",
                evidence_requests=["適用範囲をもう一度確認してください。"],
            )),
        ]
        first = self.run_curate()
        self.attest(first)

        def fetch_expanded(value, requests):
            source_view = copy.deepcopy(value)
            source_view["evidence"] = copy.deepcopy(expanded)
            return {
                "evidence": copy.deepcopy(expanded),
                "context": context_for(source_view),
            }

        evaluated = self.run_curate(first["candidate"], fetch=fetch_expanded, run_id=992)
        self.assertEqual(evaluated["candidate"]["revision"], 2)
        self.assertEqual(self.provider.calls, 2)
        self.attest(evaluated)
        final = self.run_curate(
            evaluated["candidate"], context_for(evaluated["candidate"]), run_id=993,
        )
        self.assertEqual(final["state"], "OWNER_REQUIRED")
        self.assertEqual(final["reason"], "evidence_expansion_limit")
        self.assertEqual(self.provider.calls, 2)

    def test_evidence_fetch_failure_remains_pending_for_a_later_retry(self):
        self.provider.responses = [raw_envelope(decision_for(
            self.candidate, verdict="NEED_EVIDENCE",
            evidence_requests=["確認した記述に適用範囲が含まれるか調べてください。"],
        ))]
        first = self.run_curate()
        self.attest(first)
        fetch_calls = []

        def failing_fetch(value, requests):
            fetch_calls.append((value, requests))
            raise RuntimeError("fixture source transport detail")

        result = self.run_curate(first["candidate"], fetch=failing_fetch, run_id=995)
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(result["reason"], "evidence_expansion_unavailable")
        self.assertEqual(self.provider.calls, 1)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["evidence"], 1)
        self.assertNotIn("fixture source transport detail", canonical(state).decode("utf-8"))
        repeated = self.run_curate(result["candidate"], fetch=failing_fetch, run_id=996)
        self.assertEqual(repeated["state"], "RECOVERABLE")
        self.assertEqual(repeated["reason"], "evidence_expansion_unavailable")
        _, state = self.store.load()
        progress = state["candidates"][self.candidate["candidate_id"]]["curation_progress"]
        self.assertEqual(progress["pending_operation"], "NEED_EVIDENCE")
        self.assertEqual(len(fetch_calls), 2)
        self.assertEqual(self.provider.calls, 1)

    def test_runtime_quota_is_used_by_curator_reservation(self):
        head, state = self.store.load()
        state["budgets"]["curator"].update(
            day_utc="2026-12-04", month_utc="2026-12", daily=10, monthly=51,
        )
        self.store.commit(head, state)
        self.provider.curator_quota = (30, 300)
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        self.run_curate()
        self.assertEqual(self.provider.calls, 1)
        _, state = self.store.load()
        self.assertEqual(state["budgets"]["curator"]["daily"], 11)
        self.assertEqual(state["budgets"]["curator"]["monthly"], 52)

    def test_provider_environment_validates_quota_before_catalog_or_transport(self):
        env = {"KNOWLEDGE_CURATOR_DAILY_LIMIT": "30",
               "KNOWLEDGE_CURATOR_MONTHLY_LIMIT": "300"}
        provider = CuratorProvider.from_environment(env, "schedule", self.endpoint)
        self.assertEqual(provider.curator_quota, (30, 300))
        with patch("knowledge_curator.advisory.config") as config:
            with self.assertRaisesRegex(ValueError, "^curator_quota$"):
                CuratorProvider.from_environment(
                    {**env, "KNOWLEDGE_CURATOR_DAILY_LIMIT": "31"},
                    "schedule", self.endpoint,
                )
            config.assert_not_called()

    def test_quota_exhaustion_never_calls_provider(self):
        head, state = self.store.load()
        state["budgets"]["curator"].update({
            "day_utc": "2026-12-04", "month_utc": "2026-12",
            "daily": 10, "monthly": 10,
        })
        self.store.commit(head, state)
        result = self.run_curate()
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(result["reason"], "WAIT_QUOTA")
        self.assertEqual(self.provider.calls, 0)

    def test_context_bound_to_different_master_never_reserves_or_calls(self):
        mismatched = {**self.context, "master_sha": "a" * 40}
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        result = self.run_curate(context=mismatched)
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(result["reason"], "context_authority_mismatch")
        self.assertEqual(self.provider.calls, 0)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["curation"], 0)

    def test_oversized_prompt_does_not_reserve_or_call_provider(self):
        oversized = {**self.context, "source_context": [{"text": "x" * 110_000}]}
        result = self.run_curate(context=oversized)
        self.assertEqual(result["state"], "RECOVERABLE")
        self.assertEqual(result["reason"], "prompt_unavailable")
        self.assertEqual(self.provider.calls, 0)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["curation"], 0)

    def test_unvalidated_or_terminal_input_is_not_promoted(self):
        for state_name in ("DISCOVERED", "REJECTED"):
            with self.subTest(state=state_name):
                fresh_store = InMemoryStore()
                unvalidated = copy.deepcopy(self.candidate)
                unvalidated["state"] = state_name
                self.provider.responses = [raw_envelope(decision_for(unvalidated))]
                result = curate(
                    unvalidated,
                    context_for(unvalidated),
                    fresh_store,
                    self.provider,
                    self.fetch_evidence,
                    self.clock,
                    {**self.authority, "run_id": 1100, "run_attempt": 1, "job_id": 1101},
                )
                self.assertEqual(result["state"], "OWNER_REQUIRED")
                self.assertEqual(self.provider.calls, 0)
                _, stored = fresh_store.load()
                self.assertEqual(stored["candidates"], {})

    def test_terminal_candidate_rerun_never_calls_provider(self):
        self.provider.responses = [raw_envelope(decision_for(self.candidate, verdict="REJECT"))]
        pending = self.run_curate()
        self.attest(pending)
        rejected = self.run_curate(pending["candidate"], run_id=1000)
        self.assertEqual(rejected["state"], "REJECTED")
        rerun = self.run_curate(rejected["candidate"], run_id=1010)
        self.assertEqual(rerun["state"], "REJECTED")
        self.assertEqual(self.provider.calls, 1)

    def test_paid_openrouter_route_is_never_called(self):
        self.provider.routes = [{
            "provider": "openrouter", "model": "vendor/paid-model",
            "max_tokens": 1024,
        }]
        self.provider.responses = [raw_envelope(decision_for(self.candidate))]
        result = self.run_curate()
        self.assertEqual(result["state"], "OWNER_REQUIRED")
        self.assertEqual(self.provider.calls, 0)

    def test_unavailable_final_confirmation_is_exhausted(self):
        revised = copy.deepcopy(self.candidate)
        revised["revision"] = 2
        revised["proposed"]["en"] = "Revised fixture guidance."
        revised["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        self.provider.responses = [
            raw_envelope(decision_for(self.candidate, verdict="REVISE", revision_or_null=revised)),
            ValueError("confirmation route unavailable"),
            ValueError("bounded technical retry also unavailable"),
        ]
        first = self.run_curate()
        self.attest(first)
        second = self.run_curate(first["candidate"], run_id=1020)
        self.assertEqual(second["state"], "EXHAUSTED")
        self.assertEqual(self.provider.calls, 3)
        _, state = self.store.load()
        self.assertLessEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["curation"], 4)

    def test_combined_failures_never_exceed_four_reservations(self):
        expanded = copy.deepcopy(self.candidate["evidence"])
        expanded.append({
            "source_id": "official-docs",
            "source_sha256": self.candidate["source_sha256"],
            "locator": {
                "unit": "unicode-codepoint", "start": 35, "end": 47,
                "excerpt_sha256": "e" * 64,
            },
        })
        expanded_candidate = copy.deepcopy(self.candidate)
        expanded_candidate["revision"] = 2
        expanded_candidate["evidence"] = expanded
        expanded_candidate["provenance"]["parent_revision_digest"] = revision_digest(self.candidate)
        revised_candidate = copy.deepcopy(expanded_candidate)
        revised_candidate["revision"] = 3
        revised_candidate["proposed"]["en"] = "Revised after evidence expansion."
        revised_candidate["provenance"]["parent_revision_digest"] = revision_digest(expanded_candidate)
        self.provider.responses = [
            "not-json",
            raw_envelope(decision_for(
                self.candidate, verdict="NEED_EVIDENCE",
                evidence_requests=["取得した記述の前後にある条件を確認してください。"],
            )),
            raw_envelope(decision_for(
                expanded_candidate, verdict="REVISE", revision_or_null=revised_candidate,
            )),
            "not-json-confirmation",
            "must-not-be-called",
        ]
        first = self.run_curate()
        self.assertEqual(self.provider.calls, 2)
        self.attest(first)

        def fetch_expanded(value, requests):
            source_view = copy.deepcopy(value)
            source_view["evidence"] = copy.deepcopy(expanded)
            return {
                "evidence": copy.deepcopy(expanded),
                "context": context_for(source_view),
                "source_context": [{"text": "Expanded evidence fixture."}],
            }

        second = self.run_curate(first["candidate"], fetch=fetch_expanded, run_id=1030)
        self.assertEqual(self.provider.calls, 3)
        self.attest(second)
        third = self.run_curate(
            second["candidate"], context_for(second["candidate"]),
            fetch=fetch_expanded, run_id=1040,
        )
        self.assertEqual(third["state"], "EXHAUSTED")
        self.assertEqual(self.provider.calls, 4)
        _, state = self.store.load()
        self.assertEqual(state["candidates"][self.candidate["candidate_id"]]["attempts"]["curation"], 4)


class TestClock:
    def __init__(self):
        self.instant = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        current = self.instant
        self.instant += timedelta(seconds=15)
        return current


class MockProvider:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.routes = [{
            "provider": "groq", "model": "openai/gpt-oss-120b", "max_tokens": 1024,
        }]
        self.responses = []
        self.calls = 0
        self.prompts = []
        self.on_answer = None
        self.unavailable_routes = set()

    def mark_route_unavailable(self, route):
        self.unavailable_routes.add((route["provider"], route["model"]))

    def answer_items(self, route, prompt):
        self.calls += 1
        self.prompts.append(prompt)
        if self.on_answer is not None:
            self.on_answer()
        if not self.responses:
            raise AssertionError("unexpected provider call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class ReceiptEndpoint:
    def __init__(self):
        self.issue_number = 77
        self.repository = "yohi/agent-compass"
        self.issue = {
            "number": self.issue_number,
            "repository": self.repository,
            "url": f"https://api.github.com/repos/{self.repository}/issues/{self.issue_number}",
        }
        self.comments = {}
        self.runs = {}
        self.jobs = {}
        self.logs = {}
        self.next_comment_id = 1000
        self.fail_find_comments = False
        self.committed_maintenance_bindings = {}

    def committed_maintenance_issuer_binding(self, master_sha):
        binding = self.committed_maintenance_bindings.get(master_sha)
        if not isinstance(binding, dict):
            raise ValueError("historical_issuer_unavailable")
        return copy.deepcopy(binding)

    def create_comment(self, issue_number, body):
        comment_id = self.next_comment_id
        self.next_comment_id += 1
        comment = {
            "id": comment_id,
            "issue_url": self.issue["url"],
            "user": {"id": 41898282, "login": "github-actions[bot]", "type": "Bot"},
            "performed_via_github_app": {"id": 15368, "slug": "github-actions"},
            "created_at": "2026-12-04T12:00:00Z",
            "updated_at": "2026-12-04T12:00:00Z",
            "body": body,
        }
        self.comments[(issue_number, comment_id)] = comment
        return copy.deepcopy(comment)

    def get_comment(self, issue_number, comment_id):
        return copy.deepcopy(self.comments[(issue_number, comment_id)])

    def get_issue(self, issue_number):
        return copy.deepcopy(self.issue)

    def find_comments(self, issue_number, marker, limit, page=1):
        if self.fail_find_comments:
            raise OSError("fixture API unavailable")
        matches = [
            copy.deepcopy(row) for (number, _), row in self.comments.items()
            if number == issue_number and marker in row["body"]
        ]
        start = (page - 1) * limit
        return matches[start:start + limit]

    def attest(self, receipt, pointer, *, step_success=True, marker=True):
        step_name = "Curate and attest decision"
        run_id, attempt, job_id = receipt["run_id"], receipt["run_attempt"], receipt["job_id"]
        self.runs[run_id] = {
            "id": run_id,
            "repository": {"full_name": self.repository},
            "head_repository": {"full_name": self.repository},
            "head_branch": "master",
            "head_sha": receipt["master_sha"],
            "path": receipt["workflow_path"],
            "workflow_id": 501,
            "event": "schedule",
            "actor": {"login": "yohi"},
            "triggering_actor": {"login": "yohi"},
            "run_attempt": attempt,
            "status": "completed",
            "conclusion": "failure",
        }
        self.jobs[(run_id, attempt)] = {
            "total_count": 1,
            "jobs": [{
                "id": job_id,
                "name": "curate",
                "conclusion": "failure",
                "steps": [{
                    "name": step_name,
                    "conclusion": "success" if step_success else "failure",
                }],
            }],
        }
        digest = hashlib.sha256(canonical(receipt)).hexdigest()
        line = (
            "KNOWLEDGE_DECISION_ATTESTED "
            f"{receipt['candidate_id']} {receipt['revision_digest']} {receipt['reservation_id']} "
            f"{pointer['comment_id']} {digest} {run_id} {attempt} {job_id}"
        )
        self.logs[(run_id, attempt, job_id, step_name)] = (
            line + "\n" if marker else "NO_ATTESTATION\n"
        )

    def get_run(self, run_id):
        return copy.deepcopy(self.runs[run_id])

    def get_attempt_jobs(self, run_id, attempt):
        return copy.deepcopy(self.jobs[(run_id, attempt)])

    def get_step_log(self, run_id, attempt, job_id, step_name):
        return self.logs[(run_id, attempt, job_id, step_name)]


def trusted_authority():
    return {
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
    }


def context_for(value):
    evidence = copy.deepcopy(value["evidence"])
    return {
        "verified_evidence": evidence,
        "evidence_digest": hashlib.sha256(canonical(evidence)).hexdigest(),
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
        "source_context": [{"text": "Verified fixture evidence."}],
    }


if __name__ == "__main__":
    unittest.main()
