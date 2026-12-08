import copy
from datetime import UTC, datetime, timezone
from datetime import timedelta
import hashlib
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import knowledge_extractor
import knowledge_state
import maintenance
import compass
from knowledge_types import validate_candidate
from test_knowledge_pipeline import PipelineEndpoint


class ExtractorReservationTests(unittest.TestCase):
    def setUp(self):
        self.endpoint = PipelineEndpoint()
        self.store = knowledge_state.InMemoryStore()
        self.config = maintenance.config()
        head, state = self.store.load()
        self.work = knowledge_state.register_extraction_work(
            state, "agents-md", "a" * 64, 0, 32, "classify",
        )
        self.store.commit(head, state)

    def call(self, reservation, enabled=True):
        return knowledge_extractor.call_reserved(
            self.store, self.endpoint, self.endpoint.runtime, 7,
            self.work, reservation, "synthetic-key", enabled, "synthetic", {}, self.config,
            now=datetime(2026, 12, 4, 12, tzinfo=timezone.utc),
        )

    def _extract_fixture_observation(self, now, clock=None):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        options = {"clock": clock} if clock is not None else {}
        return knowledge_extractor.extract_observation(
            self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
            targets, {}, "b" * 64, "synthetic-key", True, self.config, now,
            **options,
        )

    def _seed_extraction_range(self, source, content, config, now):
        source_hash = hashlib.sha256(content.encode()).hexdigest()
        row = {"identity": maintenance.identity(source, source_hash),
               "fingerprint": source_hash, "cursor": 0, "origin": "initial"}
        _, _, _, chunk_end = maintenance.make_prompt(
            source, content, row, {}, config, True,
        )
        head, state = self.store.load()
        progress = knowledge_state.begin_extraction(state, source["id"], source_hash)
        work_id = knowledge_state.register_extraction_work(
            state, source["id"], source_hash, 0, chunk_end, "classify",
        )
        reservation = knowledge_state.reserve(state, work_id, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": config["models"]["classify"]["id"],
            "role_limit": config["models"]["classify"]["daily_limit"],
            "min_interval_seconds": config["min_interval_seconds"],
        }, now)
        self.assertEqual(reservation["status"], "RESERVED")
        progress.update(
            work_id=work_id, reservation_id=reservation["reservation_id"],
            next_cursor=chunk_end,
        )
        self.store.commit(head, state)
        return work_id, reservation["reservation_id"], chunk_end

    def test_missing_reservation_and_disabled_extractor_never_infer(self):
        with patch.object(maintenance, "_prepare_model_transport") as prepare:
            self.assertIsNone(self.call("f" * 64))
            self.assertIsNone(self.call("f" * 64, enabled=False))
            prepare.assert_not_called()
    def test_multibyte_chunk_offsets_and_distinct_targets(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "前文です。\nAgents use event-driven scheduling for external events.\nClaude API requests use a header."
        cursor = len("前文です。\n")
        excerpt = text[cursor:]
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        row = {"identity": "a" * 64, "fingerprint": fingerprint, "cursor": cursor, "origin": "initial"}
        targets = {
            "common": {"id": "common", "kind": "common", "name": "Shared conventions"},
            "claude": {"id": "claude", "kind": "family", "name": "Claude"},
        }
        def proposal(target, quote, scope):
            return {"action": "add", "practice_id": "", "target": target,
                    "category": "workflow", "status": "candidate",
                    "en": "Use scheduling." if target == "common" else "Use Claude API headers.",
                    "ja": "適切に設定する。", "scope": scope, "reason": "Fixture.",
                    "evidence_quote": quote}
        value = {"proposals": [
            proposal("common", "Agents use event-driven scheduling for external events.",
                     "General agent architectures"),
            proposal("claude", "Claude API requests use a header.", "Claude API requests"),
        ]}
        archive = maintenance.validate_proposals(
            value, source, row, {}, excerpt, maintenance.config(),
            "gemini-3.8-flash", True, targets=targets,
        )
        candidates = knowledge_extractor.convert_candidates(
            archive, source, text, {}, "b" * 64, "2026-12-04T00:00:00Z",
            targets=targets, chunk_end=len(text),
        )
        self.assertEqual({candidate["target"] for candidate in candidates}, {"common", "claude"})
        for candidate in candidates:
            validate_candidate(candidate)
            self.assertEqual(candidate["proposed"]["status"], "conditional")
            self.assertEqual(candidate["state"], "EXTRACTED")
            loc = candidate["evidence"][0]["locator"]
            selected = text[loc["start"]:loc["end"]]
            self.assertGreaterEqual(loc["start"], cursor)
            self.assertEqual(hashlib.sha256(selected.encode()).hexdigest(), loc["excerpt_sha256"])
        archive["proposals"][0]["evidence_locator"]["quote_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            knowledge_extractor.convert_candidates(
                archive, source, text, {}, "b" * 64, "2026-12-04T00:00:00Z",
                targets=targets, chunk_end=len(text),
            )

    def test_utf8_chunk_cursor_advances_in_codepoints_across_multiple_chunks(self):
        source = {"id": "fixture", "target": "common", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "日本語の情報です。\n" * 3000
        row = maintenance.observe(maintenance.empty_state(), source, text, "2026-12-04")
        _, first, partial, next_cursor = maintenance.make_prompt(
            source, text, row, {}, self.config, True,
        )
        self.assertTrue(partial)
        self.assertEqual(first, text[:next_cursor])
        row["cursor"] = next_cursor
        _, second, _, after_second = maintenance.make_prompt(source, text, row, {}, self.config, True)
        self.assertEqual(second, text[next_cursor:after_second])
        self.assertGreater(after_second, next_cursor)

    def test_reserved_attempt_is_consumed_before_call_and_cannot_be_reused(self):
        head, state = self.store.load()
        knowledge_state.reserve(state, self.work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": self.config["models"]["classify"]["id"],
            "reservation_id": "f" * 64,
        }, datetime(2026, 12, 4, 12, tzinfo=timezone.utc))
        self.store.commit(head, state)

        def infer():
            self.assertEqual(self.store.load()[1]["attempts"]["f" * 64]["status"], "CONSUMED")
            return {"decision": "no_action", "reason": "fixture"}

        with patch.object(maintenance, "_prepare_model_transport", return_value=infer):
            self.assertEqual(self.call("f" * 64)["decision"], "no_action")
            self.assertIsNone(self.call("f" * 64))

    def test_control_change_denies_inference(self):
        head, state = self.store.load()
        knowledge_state.reserve(state, self.work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": self.config["models"]["classify"]["id"],
            "reservation_id": "f" * 64,
        }, datetime(2026, 12, 4, 12, tzinfo=timezone.utc))
        self.store.commit(head, state)
        self.endpoint.control = copy.deepcopy(self.endpoint.control)
        self.endpoint.control["content"] = b"invalid"
        with patch.object(maintenance, "_prepare_model_transport") as prepare:
            self.assertIsNone(self.call("f" * 64))
            prepare.assert_not_called()

    def test_offline_classification_then_extraction_persists_candidates_once(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"},
                   "claude": {"id": "claude", "kind": "family", "name": "Claude"}}
        proposal = {"action": "add", "practice_id": "", "target": "common",
                    "category": "workflow", "status": "candidate",
                    "en": "Use event-driven scheduling.", "ja": "イベントに応じて処理する。",
                    "scope": "General agent architectures", "reason": "Fixture.",
                    "evidence_quote": text}
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        responses = iter([{"decision": "analyze", "reason": "fixture"},
                          {"proposals": [proposal]}])
        def prepared(*args, **kwargs):
            return lambda: next(responses)
        with patch.object(maintenance, "_prepare_model_transport", side_effect=prepared):
            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7,
                source, text, targets, {}, "b" * 64, "synthetic-key", True,
                self.config, now,
            )
            self.assertEqual(result["status"], "CONTINUE")
            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7,
                source, text, targets, {}, "b" * 64, "synthetic-key", True,
                self.config, now + timedelta(seconds=15),
            )
            self.assertEqual(result["status"], "COMPLETE")
            self.assertEqual(len(result["candidates"]), 1)
        state = self.store.load()[1]
        self.assertEqual(len(state["candidates"]), 1)
        self.assertEqual(state["extraction_progress"]["fixture"]["status"], "COMPLETE")
        self.assertEqual(state["extraction_progress"]["fixture"]["completed"]["disposition"],
                         "CANDIDATES")
        completed_work = state["extraction_progress"]["fixture"]["completed"]["work_id"]
        self.assertEqual(state["extraction_work"][completed_work]["disposition"], "CANDIDATES")
        self.assertEqual(sum(state["budgets"]["extractor"]["usage"].values()), 2)

    def test_only_unavailable_analysis_routes_to_alternate(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"},
                   "claude": {"id": "claude", "kind": "family", "name": "Claude"}}
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        responses = iter([{"decision": "analyze", "reason": "fixture"},
                          HTTPError("https://example.invalid", 404, "fixture", {}, None)])
        def prepared(*_):
            def send():
                value = next(responses)
                if isinstance(value, Exception):
                    raise value
                return value
            return send
        with patch.object(maintenance, "_prepare_model_transport", side_effect=prepared):
            for instant in (now, now + timedelta(seconds=15)):
                knowledge_extractor.extract_observation(
                    self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                    targets, {}, "b" * 64, "synthetic-key", True, self.config, instant,
                )
        self.assertEqual(self.store.load()[1]["extraction_progress"]["fixture"]["stage"], "alternate")

    def test_schema_failure_is_not_an_empty_result_or_same_day_retry(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        with patch.object(maintenance, "_prepare_model_transport", return_value=lambda: {"unexpected": []}):
            for instant in (now, now + timedelta(seconds=15)):
                result = knowledge_extractor.extract_observation(
                    self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                    targets, {}, "b" * 64, "synthetic-key", True, self.config, instant,
                )
                self.assertEqual(result["status"], "FAILED")
        state = self.store.load()[1]
        self.assertEqual(sum(state["budgets"]["extractor"]["usage"].values()), 1)
        self.assertEqual(state["extraction_progress"]["fixture"]["status"], "PENDING")
        self.assertEqual(state["extraction_progress"]["fixture"]["failure"]["code"], "schema")

    def test_interrupted_consumed_attempt_is_not_reserved_again_same_day(self):
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        with patch.object(knowledge_extractor, "_call_reserved_outcome", return_value={"status": "FENCE"}):
            self._extract_fixture_observation(now)
        head, state = self.store.load()
        reservation = state["extraction_progress"]["fixture"]["reservation_id"]
        state["attempts"][reservation]["status"] = "CONSUMED"
        self.store.commit(head, state)
        with patch.object(maintenance, "_prepare_model_transport") as prepare:
            self._extract_fixture_observation(now + timedelta(seconds=15))
            prepare.assert_not_called()
        self.assertEqual(len(self.store.load()[1]["attempts"]), 1)

    def test_reserved_resume_waits_when_extractor_is_blocked(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        with patch.object(
            knowledge_extractor, "_call_reserved_outcome", return_value={"status": "FENCE"},
        ) as call_reserved:
            knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config, now,
            )
            call_reserved.reset_mock()
            head, state = self.store.load()
            state["budgets"]["extractor"]["blocked"] = ["all"]
            state["budgets"]["extractor"]["last_request"] = int(now.timestamp()) + 1
            self.store.commit(head, state)

            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config,
                now + timedelta(seconds=20),
            )

        self.assertEqual(result["status"], "WAIT_QUOTA")
        call_reserved.assert_not_called()

    def test_reserved_call_rechecks_extractor_model_block(self):
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        head, state = self.store.load()
        reservation = knowledge_state.reserve(state, self.work, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": self.config["models"]["classify"]["id"],
        }, now)
        state["budgets"]["extractor"]["blocked"] = [
            self.config["models"]["classify"]["id"],
        ]
        self.store.commit(head, state)

        with patch.object(maintenance, "_prepare_model_transport") as prepare:
            self.assertIsNone(self.call(reservation["reservation_id"]))

        prepare.assert_not_called()
        attempt = self.store.load()[1]["attempts"][reservation["reservation_id"]]
        self.assertEqual(attempt["status"], "RESERVED")

    def test_interrupted_attempt_blocks_other_work_same_day(self):
        state = knowledge_state.empty_state()
        one = knowledge_state.register_extraction_work(state, "one", "a" * 64, 0, 10, "classify")
        two = knowledge_state.register_extraction_work(state, "two", "b" * 64, 0, 10, "classify")
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        route = {"kind": "extractor", "provider": "google-ai-studio-free-tier",
                 "role": "classify", "model": "gemini-3.5-flash-lite"}
        reservation = knowledge_state.reserve(state, one, route, now)
        state["attempts"][reservation["reservation_id"]]["status"] = "CONSUMED"
        result = knowledge_state.reserve(state, two, route, now + timedelta(seconds=30))
        self.assertEqual((result["status"], result["reason"]), ("WAIT_QUOTA", "extractor_inflight_unknown"))

    def test_spacing_is_measured_after_the_previous_request_finishes(self):
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        with patch.object(maintenance, "_prepare_model_transport",
                          return_value=lambda: {"decision": "analyze", "reason": "fixture"}):
            self._extract_fixture_observation(
                now, clock=lambda: now + timedelta(seconds=12, microseconds=900000),
            )
            result = self._extract_fixture_observation(now + timedelta(seconds=27))
        self.assertEqual(result["status"], "WAIT_QUOTA")

    def test_previous_day_reservation_cannot_pay_for_new_day_inference(self):
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        with patch.object(knowledge_extractor, "_call_reserved_outcome", return_value={"status": "FENCE"}):
            self._extract_fixture_observation(now)
        with patch.object(maintenance, "_prepare_model_transport",
                          return_value=lambda: {"decision": "no_action", "reason": "fixture"}):
            self._extract_fixture_observation(now + timedelta(days=1))
        state = self.store.load()[1]
        self.assertEqual(len(state["attempts"]), 2)
        self.assertEqual(state["budgets"]["extractor"]["usage"]["gemini-3.5-flash-lite"], 1)

    def test_recovered_reservation_waits_after_newer_request(self):
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        with patch.object(knowledge_extractor, "_call_reserved_outcome", return_value={"status": "FENCE"}):
            self._extract_fixture_observation(now)
        head, state = self.store.load()
        other = knowledge_state.register_extraction_work(state, "other", "c" * 64, 0, 10, "classify")
        reserved = knowledge_state.reserve(state, other, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "classify", "model": "gemini-3.5-flash-lite",
        }, now + timedelta(seconds=15))
        state["attempts"][reserved["reservation_id"]]["status"] = "FINISHED"
        self.store.commit(head, state)
        with patch.object(maintenance, "_prepare_model_transport") as prepare:
            result = self._extract_fixture_observation(now + timedelta(seconds=20))
            self.assertEqual(result["status"], "WAIT_QUOTA")
            prepare.assert_not_called()

    def test_503_retry_waits_30_seconds_and_then_allows_alternate(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        outcomes = iter([{"decision": "analyze", "reason": "fixture"}, 503, 503])
        live = [now]
        waits = []
        def prepared(*_):
            def send():
                value = next(outcomes)
                if value == 503:
                    raise HTTPError("https://example.invalid", 503, "fixture", {}, None)
                return value
            return send
        def step(seconds):
            live[0] = now + timedelta(seconds=seconds)
            return knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config,
                live[0], clock=lambda: live[0],
                wait=lambda seconds: (waits.append(seconds),
                                      live.__setitem__(0, live[0] + timedelta(seconds=seconds))),
            )
        with patch.object(maintenance, "_prepare_model_transport", side_effect=prepared):
            step(0)
            result = step(15)
        state = self.store.load()[1]
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(waits, [30])
        self.assertEqual(sum(state["budgets"]["extractor"]["usage"].values()), 3)
        self.assertEqual(state["extraction_progress"]["fixture"]["stage"], "alternate")
        reservations = [
            attempt for attempt in state["attempts"].values()
            if attempt["kind"] == "extractor"
        ]
        self.assertEqual(len(reservations), 3)
        self.assertEqual(
            len({datetime.fromisoformat(item["reserved_at"].replace("Z", "+00:00"))
                 .astimezone(ZoneInfo("America/Los_Angeles")).date()
                 for item in reservations}),
            1,
        )

    def test_503_retry_without_clock_uses_elapsed_wait_time(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        now = datetime(2026, 12, 4, 12, tzinfo=UTC)
        outcomes = iter([{"decision": "analyze", "reason": "fixture"}, 503, {"proposals": []}])
        sends = []
        waits = []

        def prepared(*_):
            def send():
                sends.append(True)
                value = next(outcomes)
                if value == 503:
                    raise HTTPError("https://example.invalid", 503, "fixture", {}, None)
                return value
            return send

        with patch.object(maintenance, "_prepare_model_transport", side_effect=prepared):
            knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config, now,
            )
            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config,
                now + timedelta(seconds=15),
                wait=waits.append,
            )

        self.assertEqual(waits, [30])
        self.assertEqual(len(sends), 3)
        self.assertEqual(result["status"], "COMPLETE")

    def test_live_pacific_day_rollover_before_send_does_not_refund_reservation(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        before_midnight = datetime(2026, 12, 5, 7, 59, 50, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 12, 5, 8, 0, 1, tzinfo=timezone.utc)
        send = Mock(return_value={"decision": "no_action", "reason": "fixture"})
        with patch.object(maintenance, "_prepare_model_transport", return_value=send) as prepare:
            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7,
                source, text, targets, {}, "b" * 64, "synthetic-key", True,
                self.config, before_midnight, clock=lambda: after_midnight,
            )

        state = self.store.load()[1]
        self.assertEqual(result["status"], "WAIT_QUOTA")
        prepare.assert_called_once()
        send.assert_not_called()
        attempts = list(state["attempts"].values())
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "CONSUMED")
        self.assertEqual(state["budgets"]["extractor"]["usage"]["gemini-3.5-flash-lite"], 1)

        next_day = after_midnight + timedelta(seconds=17)
        with patch.object(maintenance, "_prepare_model_transport", return_value=send) as prepare:
            next_result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7,
                source, text, targets, {}, "b" * 64, "synthetic-key", True,
                self.config, next_day, clock=lambda: next_day,
            )
        self.assertEqual(next_result["status"], "COMPLETE")
        prepare.assert_called_once()
        send.assert_called_once()
        self.assertEqual(len(self.store.load()[1]["attempts"]), 2)

    def test_retry_interval_starts_after_failure_and_keeps_subsecond_precision(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        start = datetime(2026, 12, 4, 12, tzinfo=timezone.utc).replace(microsecond=900000)
        responses = iter([{"decision": "analyze", "reason": "fixture"}, 503,
                          {"proposals": []}])
        live = [start]
        waits = []
        def prepared(*_):
            def send():
                value = next(responses)
                if value == 503:
                    raise HTTPError("https://example.invalid", 503, "fixture", {}, None)
                return value
            return send
        with patch.object(maintenance, "_prepare_model_transport", side_effect=prepared):
            knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config, start,
            )
            live[0] = start + timedelta(seconds=25)
            knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config,
                start + timedelta(seconds=17),
                clock=lambda: live[0],
                wait=lambda seconds: (waits.append(seconds),
                                      live.__setitem__(0, start + timedelta(seconds=25 + seconds))),
            )
            result = self.store.load()[1]
        self.assertEqual(waits, [30])
        reservations = [row for row in result["attempts"].values()
                        if row.get("kind") == "extractor"]
        retry_time = datetime.fromisoformat(reservations[-1]["reserved_at"].replace("Z", "+00:00"))
        self.assertGreaterEqual(
            retry_time.timestamp(),
            datetime.fromtimestamp((start + timedelta(seconds=25)).timestamp() + 30,
                                   tz=timezone.utc).timestamp(),
        )

    def test_auth_failure_blocks_all_models_without_alternate(self):
        source = {"id": "fixture", "target": "claude", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        text = "Agents use event-driven scheduling to handle external events."
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        def fail():
            raise HTTPError("https://example.invalid", 401, "fixture", {}, None)
        with patch.object(maintenance, "_prepare_model_transport", return_value=fail):
            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7, source, text,
                targets, {}, "b" * 64, "synthetic-key", True, self.config,
                datetime(2026, 12, 4, 12, tzinfo=timezone.utc),
            )
        self.assertEqual(result["status"], "FAILED")
        state = self.store.load()[1]
        self.assertEqual(state["budgets"]["extractor"]["blocked"], ["all"])
        self.assertEqual(state["extraction_progress"]["fixture"]["stage"], "classify")

    def test_synthetic_offline_official_source_fixtures_produce_unadopted_targets(self):
        # Synthetic sentences for offline contract tests, not quotations from
        # the named pages and not actual Gemini or official-provider answers.
        fixtures = [
            ("https://claude.com/resources/articles/building-always-on-agents",
             "Anthropic", "common", "claude",
             "Agents use event-driven scheduling, durable memory, permission isolation, and human approval.",
             "Claude API permissions require explicit approval."),
            ("https://www.anthropic.com/research/effective-context-engineering-for-ai-agents",
             "Anthropic", "common", "claude",
             "Agents manage context, retrieve information, and delegate to subagents during long-running tasks.",
             "Claude API context uses scoped requests."),
            ("https://openai.com/index/harness-engineering/",
             "OpenAI", "codex", "codex",
             "Agents use harness engineering and verification to check changes.",
             "Codex settings control workspace permissions."),
        ]
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"},
                   "claude": {"id": "claude", "kind": "family", "name": "Claude"},
                   "codex": {"id": "codex", "kind": "harness", "name": "Codex"}}
        for index, (url, publisher, source_target, specific, general, vendor) in enumerate(fixtures):
            source = {"id": f"fixture-{index}", "url": url, "publisher": publisher,
                      "target": source_target}
            content = general + "\n" + vendor
            row = maintenance.observe(maintenance.empty_state(), source, content, "2026-12-04")
            proposals = []
            for target, quote, scope in (
                ("common", general, "General agent architectures"),
                (specific, vendor, targets[specific]["name"] + " usage"),
            ):
                proposals.append({
                    "action": "add", "practice_id": "", "target": target,
                    "category": "workflow", "status": "candidate",
                    "en": "Use a verified workflow.", "ja": "検証可能な手順を使用する。",
                    "scope": scope, "reason": "Synthetic fixture.", "evidence_quote": quote,
                })
            archive = maintenance.validate_proposals(
                {"proposals": proposals}, source, row, {}, content,
                self.config, "gemini-3.8-flash", False, targets=targets,
            )
            converted = knowledge_extractor.convert_candidates(
                archive, source, content, {}, "b" * 64, "2026-12-04T00:00:00Z",
                targets=targets, chunk_end=len(content),
            )
            self.assertEqual({item["target"] for item in converted}, {"common", specific})
            self.assertTrue(all(item["state"] == "EXTRACTED" for item in converted))

    def test_update_and_retirement_preserve_expected_record_digest(self):
        sources, targets, practices = compass.load_registry()
        practices = copy.deepcopy(practices)
        practices["BP-001"].update(
            scope="General agent architectures",
            en="Agents retain project-specific setup instructions.",
            ja="エージェントはプロジェクト固有の設定手順を維持する。",
        )
        source = sources["agents-md"]
        text = "Agents should retain project-specific setup instructions."
        row = maintenance.observe(maintenance.empty_state(), source, text, "2026-12-04")
        base = {"practice_id": "BP-001", "target": practices["BP-001"]["target"],
                "category": "persistent-instructions", "en": "Retain setup guidance.",
                "ja": "設定手順を維持する。", "scope": "Agent project instructions.",
                "reason": "Synthetic fixture.", "evidence_quote": text}
        for action, status, expected_type in (
            ("amend", "recommended", "PRACTICE_UPDATE"),
            ("deprecate", "deprecated", "PRACTICE_RETIRE"),
        ):
            archive = maintenance.validate_proposals(
                {"proposals": [{**base, "action": action, "status": status}]},
                source, row, practices, text, self.config, "gemini-3.8-flash", False,
                targets=targets,
            )
            candidate = knowledge_extractor.convert_candidates(
                archive, source, text, practices, "b" * 64, "2026-12-04T00:00:00Z",
                targets=targets, chunk_end=len(text),
            )[0]
            self.assertEqual(candidate["type"], expected_type)
            self.assertEqual(candidate["expected_record_digest"],
                             hashlib.sha256(knowledge_extractor.canonical(practices["BP-001"])).hexdigest())
            if action == "deprecate":
                self.assertEqual(set(candidate["proposed"]), {"practice_id", "status"})

    def test_saved_chunk_range_that_fits_current_budget_is_resumed(self):
        source = {"id": "fixture", "target": "common", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        content = "Agents have a documented workflow.\n" * 2000
        small = copy.deepcopy(self.config)
        small["max_input_bytes"] = 10000
        large = copy.deepcopy(self.config)
        large["max_input_bytes"] = 60000
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        work_id, reservation_id, saved_end = self._seed_extraction_range(
            source, content, small, now,
        )
        _, _, _, current_end = maintenance.make_prompt(
            source, content,
            {"identity": maintenance.identity(
                source, hashlib.sha256(content.encode()).hexdigest(),
            ), "fingerprint": hashlib.sha256(content.encode()).hexdigest(),
             "cursor": 0, "origin": "initial"},
            {}, large, True,
        )
        self.assertLess(saved_end, current_end)

        with patch.object(maintenance, "_prepare_model_transport",
                          return_value=lambda: {"decision": "no_action", "reason": "fixture"}):
            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7,
                source, content, {"common": {"id": "common", "kind": "common",
                                            "name": "Shared conventions"}},
                {}, "b" * 64, "synthetic-key", True, large, now,
            )

        state = self.store.load()[1]
        completed = state["extraction_progress"]["fixture"]["completed"]
        self.assertEqual(result["status"], "CONTINUE")
        self.assertEqual(completed["work_id"], work_id)
        self.assertEqual(completed["reservation_id"], reservation_id)
        self.assertEqual(completed["chunk_end"], saved_end)

    def test_resumed_partial_chunk_remains_marked_truncated(self):
        source = {"id": "fixture", "target": "common", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        content = "Agents have a documented workflow.\n" * 2000
        small = copy.deepcopy(self.config)
        small["max_input_bytes"] = 10000
        large = copy.deepcopy(self.config)
        large["max_input_bytes"] = 60000
        now = datetime(2026, 12, 4, 12, tzinfo=UTC)
        source_hash = hashlib.sha256(content.encode()).hexdigest()
        row = {"identity": maintenance.identity(source, source_hash),
               "fingerprint": source_hash, "cursor": 0, "origin": "initial"}
        _, _, _, saved_end = maintenance.make_prompt(
            source, content, row, {}, small, False, allowed_targets=["common"],
        )
        head, state = self.store.load()
        progress = knowledge_state.begin_extraction(state, source["id"], source_hash)
        work_id = knowledge_state.register_extraction_work(
            state, source["id"], source_hash, 0, saved_end, "analyze",
        )
        reservation = knowledge_state.reserve(state, work_id, {
            "kind": "extractor", "provider": "google-ai-studio-free-tier",
            "role": "analyze", "model": large["models"]["analyze"]["id"],
            "role_limit": large["models"]["analyze"]["daily_limit"],
            "min_interval_seconds": large["min_interval_seconds"],
        }, now)
        self.assertEqual(reservation["status"], "RESERVED")
        progress.update(
            stage="analyze", work_id=work_id,
            reservation_id=reservation["reservation_id"], next_cursor=saved_end,
        )
        self.store.commit(head, state)

        with patch.object(maintenance, "_prepare_model_transport",
                          return_value=lambda: {"proposals": []}), \
                patch.object(maintenance, "validate_proposals",
                             wraps=maintenance.validate_proposals) as validate:
            knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7,
                source, content, {"common": {"id": "common", "kind": "common",
                                            "name": "Shared conventions"}},
                {}, "b" * 64, "synthetic-key", True, large, now,
            )

        self.assertTrue(validate.call_args.args[7])

    def test_saved_chunk_range_that_exceeds_current_budget_gets_new_work(self):
        source = {"id": "fixture", "target": "common", "publisher": "Anthropic",
                  "url": "https://example.com/"}
        content = "Agents have a documented workflow.\n" * 2000
        large = copy.deepcopy(self.config)
        large["max_input_bytes"] = 60000
        small = copy.deepcopy(self.config)
        small["max_input_bytes"] = 10000
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
        old_work, old_reservation, old_end = self._seed_extraction_range(
            source, content, large, now,
        )
        _, _, _, current_end = maintenance.make_prompt(
            source, content,
            {"identity": maintenance.identity(
                source, hashlib.sha256(content.encode()).hexdigest(),
            ), "fingerprint": hashlib.sha256(content.encode()).hexdigest(),
             "cursor": 0, "origin": "initial"},
            {}, small, True,
        )
        self.assertLess(current_end, old_end)

        with patch.object(knowledge_extractor, "_call_reserved_outcome",
                          return_value={"status": "FENCE"}):
            result = knowledge_extractor.extract_observation(
                self.store, self.endpoint, self.endpoint.runtime, 7,
                source, content, {"common": {"id": "common", "kind": "common",
                                            "name": "Shared conventions"}},
                {}, "b" * 64, "synthetic-key", True, small, now + timedelta(seconds=15),
            )

        state = self.store.load()[1]
        progress = state["extraction_progress"]["fixture"]
        self.assertEqual(result["status"], "FAILED")
        self.assertNotEqual(progress["work_id"], old_work)
        self.assertNotEqual(progress["reservation_id"], old_reservation)
        self.assertEqual(progress["next_cursor"], current_end)
        self.assertEqual(state["attempts"][old_reservation]["status"], "RESERVED")
        self.assertEqual(state["extraction_work"][old_work]["chunk_end"], old_end)

    def test_retirement_applicability_uses_existing_record_text_and_scope(self):
        text = "Codex settings retire this workflow."
        source = {
            "id": "fixture", "target": "common", "publisher": "OpenAI",
            "url": "https://example.com/",
        }
        targets = {
            "common": {"id": "common", "kind": "common", "name": "Shared conventions"},
            "codex": {"id": "codex", "kind": "harness", "name": "Codex"},
        }
        old = {
            "id": "BP-001", "target": "codex", "scope": "Codex workflow settings",
            "en": "Configure Codex settings.", "ja": "Codex設定を行う。",
            "evidence": ["fixture"],
        }
        excerpt_hash = hashlib.sha256(text.encode()).hexdigest()
        archive = {
            "source_id": "fixture", "source_url": source["url"],
            "adoption_status": "UNADOPTED", "chunk_cursor": 0,
            "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "model": "gemini-3.8-flash",
            "proposals": [{
                "action": "deprecate", "practice_id": "BP-001",
                "proposed": {
                    "target": "codex", "category": "workflow", "status": "deprecated",
                    "scope": "Unrelated generated scope", "en": "Unrelated generated text.",
                    "ja": "無関係な生成文。",
                },
                "evidence_locator": {
                    "chunk_char_offset": 0, "quote_length": len(text),
                    "quote_sha256": excerpt_hash,
                },
            }],
        }

        candidates = knowledge_extractor.convert_candidates(
            archive, source, text, {"BP-001": old}, "b" * 64,
            "2026-12-04T00:00:00Z", targets=targets, chunk_end=len(text),
        )

        self.assertEqual(candidates[0]["type"], "PRACTICE_RETIRE")
        self.assertEqual(candidates[0]["proposed"], {
            "status": "deprecated", "practice_id": "BP-001",
        })
