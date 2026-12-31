import copy
import hashlib
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import compass
import maintenance as m
import check_portal as health


class MaintenanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = m.config()
        cls.sources, _, cls.practices = compass.load_registry()
        cls.source = cls.sources["agents-md"]

    def test_observe_latest_and_pending(self):
        s = m.empty_state()
        a = m.observe(s, self.source, "initial", "2026-11-27")
        self.assertEqual(a["origin"], "initial")
        self.assertIs(m.observe(s, self.source, "initial", "2026-11-28"), a)
        b = m.observe(s, self.source, "next", "2026-11-28")
        self.assertEqual(b["superseded"], 1)
        self.assertEqual(b["origin"], "changed")
        b["stage"], b["comment"] = "ready", 12
        b["proposal_identity"], b["next_cursor"], b["document_end"] = m.chunk_identity(b), 4, True
        self.assertIs(m.observe(s, self.source, "later", "2026-11-28"), b)
        self.assertEqual(m.read_state(m.state_body(s)), s)

    def test_suspended_source_is_not_fetched_or_published_by_maintenance(self):
        source = copy.deepcopy(self.sources["cursor-rules"])
        source["monitoring"] = {
            "status": "suspended",
            "reason": "cross-host redirect outside the approved source boundary",
            "approval": "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
        }

        class FakeLedger:
            def __init__(self, _repo):
                self.state = m.empty_state()
                self.state["sources"]["cursor-rules"] = {
                    "stage": "ready",
                    "next_cursor": 0,
                    "document_end": True,
                }

            def load_archive(self, *_):
                raise AssertionError("suspended source proposal must not be published")

            def save(self):
                pass

        with patch.object(compass, "load_registry", return_value=(
            {"cursor-rules": source}, {}, {},
        )), patch.object(m, "Ledger", FakeLedger), \
                patch.object(compass, "fetch_document") as fetch, \
                patch.object(m, "publish") as publish:
            result = m.run(
                m.REPO,
                "a" * 40,
                "synthetic-key",
                True,
                {},
            )

        self.assertEqual(result, 0)
        fetch.assert_not_called()
        publish.assert_not_called()

    def test_durable_budget_and_daily_reset(self):
        s = m.empty_state()
        c = copy.deepcopy(self.c)
        c["models"]["analyze"]["daily_limit"] = 1
        saved = []
        with patch.object(m, "pacific_day", return_value="2026-11-27"):
            self.assertEqual(m.reserve(s, "analyze", c, lambda: saved.append(copy.deepcopy(s)),
                                       now=lambda: 1000, sleep=lambda _: None), "gemini-3.8-flash")
            self.assertEqual(saved[0]["usage"]["gemini-3.8-flash"], 1)
            self.assertIsNone(m.reserve(s, "analyze", c, lambda: None, now=lambda: 1020))
        with patch.object(m, "pacific_day", return_value="2026-11-28"):
            self.assertEqual(m.reserve(s, "analyze", c, lambda: None, now=lambda: 2000),
                             "gemini-3.8-flash")
            self.assertEqual(s["usage"]["gemini-3.8-flash"], 1)

    def test_persistent_block_and_reset(self):
        s = m.empty_state()
        with patch.object(m, "pacific_day", return_value="2026-11-27"):
            m.reserve(s, "analyze", self.c, lambda: None, now=lambda: 1000)
            s["blocked"] = ["gemini-3.8-flash"]
            self.assertIsNone(m.reserve(s, "analyze", self.c, lambda: None, now=lambda: 1020))
        with patch.object(m, "pacific_day", return_value="2026-11-28"):
            self.assertEqual(m.reserve(s, "analyze", self.c, lambda: None, now=lambda: 2000),
                             "gemini-3.8-flash")
            self.assertEqual(s["blocked"], [])

    def test_reservation_failure_prevents_call(self):
        with patch.object(m, "pacific_day", return_value="2026-11-27"):
            with self.assertRaises(OSError):
                m.reserve(m.empty_state(), "classify", self.c,
                          lambda: (_ for _ in ()).throw(OSError("failed")), now=lambda: 1000)

    def test_model_inference_uses_live_legacy_control_guard(self):
        guarded = []

        def run_guard(operation, effect, **_):
            guarded.append(operation)
            return effect()

        class BrokenOpener:
            def open(self, *_args, **_kwargs):
                raise OSError("synthetic provider outage")

        with patch.dict(
            os.environ, {"KNOWLEDGE_CONTROL_OPERATION": "legacy_maintenance"},
            clear=False,
        ), patch(
            "knowledge_pipeline.guard_legacy_effect",
            side_effect=run_guard,
            create=True,
        ), patch.object(m, "build_opener", return_value=BrokenOpener()):
            with self.assertRaises(OSError):
                m.call_model(
                    "gemini-3.8-flash", "synthetic-key", "synthetic prompt",
                    {}, self.c,
                )

        self.assertEqual(guarded, ["legacy_maintenance"])

    def test_model_inference_is_denied_when_operation_is_unset(self):
        class UnexpectedOpener:
            def open(self, *_args, **_kwargs):
                raise OSError("provider request escaped the control fence")

        with patch.dict(os.environ, {}, clear=True), patch.object(
            m, "build_opener", return_value=UnexpectedOpener(),
        ) as opener:
            with self.assertRaisesRegex(ValueError, "legacy_control_denied"):
                m.call_model(
                    "gemini-3.8-flash", "synthetic-key", "synthetic prompt",
                    {}, self.c,
                )

        opener.assert_not_called()

    def test_prepared_transport_does_not_send_until_invoked(self):
        with patch.object(m, "build_opener") as opener:
            send = m._prepare_model_transport(
                "gemini-3.8-flash", "synthetic-key", "synthetic prompt", {}, self.c,
            )
            opener.assert_not_called()
            self.assertTrue(callable(send))

    def test_validate_proposal_and_evidence(self):
        text = "A source sentence provides project setup guidance."
        row = m.observe(m.empty_state(), self.source, text, "2026-11-27")
        p = {"action": "amend", "practice_id": "BP-001", "target": "common",
             "category": "persistent-instructions", "status": "recommended", "en": "Use setup guidance.",
             "ja": "設定を記載する。", "scope": "Project instructions only.", "reason": "Clarify scope.",
             "evidence_quote": "project setup guidance"}
        value = {"proposals": [p]}
        result = m.validate_proposals(value, self.source, row, self.practices, text,
                                      self.c, "gemini-3.8-flash", False)
        self.assertEqual(result["adoption_status"], "UNADOPTED")
        self.assertNotIn("evidence_quote", json.dumps(result))
        self.assertEqual(result["proposals"][0]["proposed"]["local_eval"], "not_verified")
        for mutation in ({"evidence_quote": "fabricated quote"}, {"practice_id": "BP-025"},
                         {"target": "codex"}, {"action": "deprecate"}, {"local_eval": "supported"}):
            with self.assertRaises(ValueError):
                m.validate_proposals({"proposals": [{**p, **mutation}]}, self.source, row,
                                     self.practices, text, self.c, "gemini-3.8-flash", False)

    def test_cross_target_add_requires_registered_target_and_applicability(self):
        source = {"id": "fixture", "url": "https://example.com/", "target": "claude",
                  "publisher": "Anthropic"}
        text = "Agents use event-driven scheduling to handle external events."
        row = m.observe(m.empty_state(), source, text, "2026-11-27")
        proposal = {"action": "add", "practice_id": "", "target": "common",
                    "category": "workflow", "status": "candidate",
                    "en": "Use event-driven scheduling.", "ja": "イベントに応じて処理する。",
                    "scope": "General agent architectures", "reason": "General guidance.",
                    "evidence_quote": text}
        targets = {"common": {"id": "common", "kind": "common", "name": "Shared conventions"}}
        result = m.validate_proposals(
            {"proposals": [proposal]}, source, row, {}, text, self.c,
            "gemini-3.8-flash", False, targets=targets,
        )
        self.assertEqual(result["proposals"][0]["proposed"]["target"], "common")
        for changed in ({"target": "unknown"}, {"en": "Configure Claude Code settings."}):
            with self.assertRaises(ValueError):
                m.validate_proposals(
                    {"proposals": [{**proposal, **changed}]}, source, row, {}, text,
                    self.c, "gemini-3.8-flash", False, targets=targets,
                )

    def test_cross_target_prompt_lists_only_existing_targets(self):
        text = "Agents can schedule durable jobs."
        row = m.observe(m.empty_state(), self.source, text, "2026-11-27")
        prompt, excerpt, _, _ = m.make_prompt(
            self.source, text, row, self.practices, self.c, False,
            allowed_targets=["common", "claude"],
        )
        self.assertEqual(excerpt, text)
        self.assertIn("common, claude", prompt)
        self.assertIn("evidence", prompt.lower())

    def test_partial_input_and_schema(self):
        text = "public guidance " * 20000
        row = m.observe(m.empty_state(), self.source, text, "2026-11-27")
        prompt, excerpt, truncated, end = m.make_prompt(self.source, text, row, self.practices, self.c, False)
        self.assertTrue(truncated)
        self.assertLess(len(prompt.encode()), 20000)
        self.assertTrue(text.startswith(excerpt))
        self.assertEqual(text[:end], excerpt)
        self.assertEqual(m.make_prompt(self.source, text, row, self.practices, self.c, True)[1], excerpt)
        first_identity = m.chunk_identity(row)
        m.finish_chunk(row, "no_proposal", end, False)
        self.assertEqual(row["stage"], "classify")
        self.assertNotEqual(first_identity, m.chunk_identity(row))
        _, excerpt2, partial2, end2 = m.make_prompt(self.source, text, row, self.practices, self.c, False)
        self.assertTrue(partial2)
        self.assertEqual(text[end:end2], excerpt2)
        self.assertGreater(end2, end)
        with self.assertRaises(ValueError):
            m.classify({"decision": "invented", "reason": "test"})
        raw = json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"thought": True, "text": "hidden"}, {"text": '{"proposals":[]}'}]}}]})
        self.assertEqual(m.parse_response(raw), {"proposals": []})
        with self.assertRaises(ValueError):
            m.parse_response(raw.replace("STOP", "MAX_TOKENS"))

    def test_safe_response_diagnostics(self):
        def response(finish="STOP", parts=None):
            return json.dumps({"candidates": [{"finishReason": finish, "content": {"parts":
                               [{"text": "{}"}] if parts is None else parts}}]})
        cases = [
            ("not JSON PRIVATE", "response_envelope_json"),
            ("[]", "response_envelope_shape"),
            ("{}", "response_candidate_count"),
            (response("MAX_TOKENS"), "finish_max_tokens"),
            (response("PRIVATE_REASON"), "response_finish_unknown"),
            (response(parts=[{"thought": True, "text": "PRIVATE"}]), "response_empty_text"),
            (response(parts=[{"functionCall": {"name": "PRIVATE"}}]), "response_part_shape"),
            (response(parts=[{"text": "PRIVATE_INVALID_JSON"}]), "response_json"),
        ]
        for raw, code in cases:
            with self.subTest(code=code), self.assertRaises(m.DiagnosticError) as error:
                m.parse_response(raw)
            self.assertEqual(m.diagnostic(error.exception), code)
            self.assertNotIn("PRIVATE", str(error.exception))
        self.assertEqual(m.diagnostic(ValueError("PRIVATE")), "validation_failed")
        self.assertEqual(m.diagnostic(KeyError("PRIVATE")), "unexpected_structure")

    def test_proposal_diagnostic_and_schema(self):
        text = "A source sentence provides project setup guidance."
        row = m.observe(m.empty_state(), self.source, text, "2026-11-27")
        p = {"action": "amend", "practice_id": "BP-001", "target": "common",
             "category": "persistent-instructions", "status": "recommended", "en": "Use setup guidance.",
             "ja": "設定を記載する。", "scope": "Project instructions only.", "reason": "Clarify scope.",
             "evidence_quote": "fabricated PRIVATE quotation"}
        for updates, code in [({}, "evidence_quote_not_found"),
                              ({"category": "PRIVATE"}, "proposal_category_or_status"),
                              ({"practice_id": "PRIVATE"}, "proposal_link_or_duplicate"),
                              ({"evidence_quote": "short"}, "evidence_quote_length"),
                              ({"category": []}, "proposal_fields")]:
            with self.assertRaises(m.DiagnosticError) as error:
                m.validate_proposals({"proposals": [{**p, **updates}]}, self.source, row,
                                     self.practices, text, self.c, "gemini-3.8-flash", False)
            self.assertEqual(m.diagnostic(error.exception), code)
        self.assertEqual(set(m.ITEM_SCHEMA["properties"]["category"]["enum"]), m.CATEGORIES)

    def test_503_retry_is_reserved_and_bounded(self):
        error = HTTPError("https://example.invalid", 503, "PRIVATE", {}, None)
        args = ("gemini-3.8-flash", "fake", "prompt", m.ANALYSIS_SCHEMA, self.c)
        s = m.empty_state()
        c = copy.deepcopy(self.c)
        c["models"]["analyze"]["daily_limit"] = 2
        saved = []
        save = lambda: saved.append(copy.deepcopy(s))
        with patch.object(m, "pacific_day", return_value="2026-11-27"), \
                patch.object(m, "call_model", side_effect=[error, {"proposals": []}]) as call:
            model = m.reserve(s, "analyze", c, save, now=lambda: 1000)
            self.assertEqual(model, args[0])
            waits = []
            result = m.call_with_retry(*args,
                        lambda: m.reserve(s, "analyze", c, save, now=lambda: 1031),
                        "agents-md", "analyze", sleep=waits.append)
            self.assertEqual(result, {"proposals": []})
            self.assertEqual(call.call_count, 2)
            self.assertEqual(waits, [30])
            self.assertEqual([r["usage"][model] for r in saved], [1, 2])
        with patch.object(m, "pacific_day", return_value="2026-11-27"), \
                patch.object(m, "call_model", side_effect=error) as call:
            with self.assertRaises(HTTPError):
                m.call_with_retry(*args,
                        lambda: m.reserve(s, "analyze", c, save, now=lambda: 1062),
                        "agents-md", "analyze", sleep=lambda _: None)
            self.assertEqual(call.call_count, 1)  # exhausted quota
        with patch.object(m, "pacific_day", return_value="2026-11-27"), \
                patch.object(m, "call_model", side_effect=error) as call:
            with self.assertRaises(HTTPError):
                m.call_with_retry(*args, lambda: args[0], "agents-md", "analyze", sleep=lambda _: None)
            self.assertEqual(call.call_count, 2)  # no third attempt

    def test_retry_excludes_auth_quota_and_validation(self):
        args = ("gemini-3.8-flash", "fake", "prompt", m.ANALYSIS_SCHEMA, self.c)
        failures = [HTTPError("https://example.invalid", status, "PRIVATE", {}, None)
                    for status in (400, 401, 403, 404, 429, 500)]
        failures.append(m.DiagnosticError("response_json"))
        for exc in failures:
            with patch.object(m, "call_model", side_effect=exc) as call:
                with self.assertRaises(type(exc)):
                    m.call_with_retry(*args, lambda: self.fail("unexpected reservation"),
                                      "agents-md", "analyze", sleep=lambda _: self.fail("unexpected wait"))
                self.assertEqual(call.call_count, 1)
        with patch.object(m, "pacific_day", side_effect=["2026-11-26", "2026-11-27"]), \
                patch.object(m, "call_model", side_effect=HTTPError("https://example.invalid", 503, "", {}, None)) as call:
            with self.assertRaises(HTTPError):
                m.call_with_retry(*args, lambda: self.fail("unexpected reservation across midnight"),
                                  "agents-md", "analyze", sleep=lambda _: None)
            self.assertEqual(call.call_count, 1)

    def test_missing_enablement_no_writes(self):
        with patch.object(m, "Ledger") as ledger, patch.object(m, "call_model") as api:
            self.assertEqual(m.run(m.REPO, "a"*40, "fake", False), 0)
            self.assertEqual(m.run(m.REPO, "a"*40, "", True), 0)
            ledger.assert_not_called()
            api.assert_not_called()

    def test_existing_pr_is_not_overwritten(self):
        report = {"source_id": "agents-md", "identity": "a"*64}
        with patch.object(compass, "gh", return_value=[{"number": 5}]) as gh:
            self.assertEqual(m.publish(m.REPO, report, "b"*40), 5)
            self.assertEqual(gh.call_count, 1)
        with self.assertRaises(ValueError):
            m.publish("other/repo", report, "b"*40)

    def test_portal_health(self):
        paths = health.ENDPOINTS
        self.assertIn("changelog.html", paths)
        self.assertIn("api/v1/changelog.json", paths)
        files = {p: p.encode() for p in paths}
        manifest = {"schema_version": 1, "base_url": health.BASE, "registry_sha256": "a"*64,
                    "files": {p: {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                              for p, raw in files.items()}}
        files["api/v1/manifest.json"] = json.dumps(manifest).encode()
        files[""] = b"Agent Compass ./app.js"
        self.assertEqual(health.verify(files.__getitem__), manifest)
        for path in paths:
            original = files[path]
            files[path] = b"bad"
            with self.subTest(path=path), self.assertRaises(ValueError):
                health.verify(files.__getitem__)
            files[path] = original


class ModelVariableTests(unittest.TestCase):
    def test_model_override_preserves_historical_usage(self):
        c = m.config({"GEMINI_CLASSIFY_MODEL": "gemini-new-preview"})
        self.assertEqual(c["models"]["classify"], {"id": "gemini-new-preview", "daily_limit": 5})
        state = m.empty_state()
        state["usage"] = {"gemini-3.5-flash-lite": 49, "gemini-new-preview": 5}
        m.validate_state(state)
        with self.assertRaises(ValueError):
            m.config({"GEMINI_CLASSIFY_MODEL": "https://example.invalid"})
        with self.assertRaises(ValueError):
            m.config({"GEMINI_CLASSIFY_MODEL": "gemini-3.8-flash"})

    def test_aggregate_budget_cannot_be_reset_by_model_switch(self):
        c = m.config({"GEMINI_CLASSIFY_MODEL": "gemini-new-preview"})
        state = m.empty_state()
        state.update(day=m.pacific_day(), usage=dict(m.CAPS))
        self.assertIsNone(m.reserve(state, "classify", c, lambda: self.fail("unexpected save")))


if __name__ == "__main__":
    unittest.main()
