"""Offline contracts for the optional operational completion adapters."""
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

import knowledge_github
import knowledge_pipeline
import knowledge_state


class CompletionTests(unittest.TestCase):
    def test_separate_reservation_survives_state_roundtrip_and_blocks_replay(self):
        state = knowledge_state.empty_state()
        runtime = {"run_id": 10, "master_sha": "a" * 40, "control_epoch": 2}
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.assertEqual(knowledge_state.reserve_operational_advice(state, runtime, now), "RESERVED")
        self.assertEqual(state["budgets"], knowledge_state.empty_state()["budgets"])
        restored = knowledge_state.GitStateBackend._state_from_tree(
            knowledge_state.GitStateBackend.files_for(state))
        self.assertEqual(restored, state)
        tomorrow = datetime(2026, 12, 11, tzinfo=timezone.utc)
        self.assertEqual(knowledge_state.reserve_operational_advice(
            restored, {**runtime, "run_id": 11}, tomorrow), "RECONCILIATION_REQUIRED")
        restored["operational_budget"]["status"] = "FINISHED"
        self.assertEqual(knowledge_state.reserve_operational_advice(restored, runtime, tomorrow),
                         "WAIT_QUOTA")
        self.assertEqual(knowledge_state.reserve_operational_advice(
            restored, {**runtime, "run_id": 11}, now), "WAIT_QUOTA")
        self.assertEqual(knowledge_state.reserve_operational_advice(
            restored, {**runtime, "run_id": 11}, tomorrow), "RESERVED")
        self.assertEqual(restored["operational_budget"]["monthly"], 2)

    def test_monthly_cap_and_invalid_state(self):
        state = knowledge_state.empty_state()
        runtime = {"run_id": 10, "master_sha": "a" * 40, "control_epoch": 2}
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        knowledge_state.reserve_operational_advice(state, runtime, now)
        state["operational_budget"].update(status="FINISHED", monthly=10)
        self.assertEqual(knowledge_state.reserve_operational_advice(
            state, {**runtime, "run_id": 11}, datetime(2026, 12, 11, tzinfo=timezone.utc)),
            "WAIT_QUOTA")
        state["operational_budget"]["monthly"] = 11
        with self.assertRaises(ValueError):
            knowledge_state.validate_state(state)

    def test_model_escalation_is_not_authority(self):
        observation = knowledge_pipeline.operation_status({"status": "unknown"})
        observation["allowed_actions"] = ["HOLD", "OWNER_REQUIRED"]
        advice = knowledge_pipeline.validate_operation_advice(observation, {
            "schema_version": 1, "classification": "UNKNOWN", "action": "OWNER_REQUIRED"})
        self.assertTrue(advice["owner_required"])
        self.assertFalse(advice["effect_authorized"])
        with self.assertRaises(ValueError):
            knowledge_pipeline.validate_operation_advice(observation, {
                "schema_version": 1, "classification": "UNKNOWN", "action": "MERGE"})

    def test_disabled_or_normal_advice_has_no_provider_call(self):
        store = knowledge_state.InMemoryStore()
        runtime = {"mode": "autonomous"}
        with patch("advisory.openrouter_free") as catalog:
            disabled = knowledge_pipeline.operational_advisory(
                {"status": "HELD"}, {}, None, store, runtime, {}, None)
            normal = knowledge_pipeline.operational_advisory(
                {"status": "PUBLISHED"}, {}, None, store, runtime,
                {"KNOWLEDGE_OPERATION_ADVICE_ENABLED": "true"}, None)
            self.assertEqual(disabled["status"], "DISABLED")
            self.assertEqual(normal["status"], "NOT_NEEDED")
            catalog.assert_not_called()
        self.assertNotIn("operational_budget", store.load()[1])

    def test_advice_reserves_before_send_and_retains_uncertain_effect(self):
        import json
        runtime = {
            "mode": "autonomous", "pipeline_mode": "autonomous", "run_id": 10,
            "master_sha": "a" * 40, "control_epoch": 2,
            "repository": "yohi/agent-compass", "ref": "refs/heads/master",
            "event": "schedule",
        }
        control = {"schema_version": 1, "epoch": 2, "writer_authority": "pipeline",
                   "pipeline_mode": "autonomous", "master_sha": "a" * 40,
                   "control_blob_sha": "b" * 40, "ref": "refs/heads/master"}
        model = "example/model:free"
        env = {"KNOWLEDGE_OPERATION_ADVICE_ENABLED": "true",
               "KNOWLEDGE_OPERATION_FREE_TIER_CONFIRMED": "true",
               "KNOWLEDGE_OPERATION_OPENROUTER_KEY": "separate",
               "KNOWLEDGE_OPERATION_OPENROUTER_MODEL": model}
        clock = lambda: datetime(2026, 12, 10, tzinfo=timezone.utc)
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                store = knowledge_state.InMemoryStore()
                calls = []

                def send():
                    self.assertEqual(store.load()[1]["operational_budget"]["status"], "RESERVED")
                    calls.append(True)
                    if uncertain:
                        raise OSError("untrusted error")
                    return {"model": model, "choices": [{
                        "finish_reason": "stop", "message": {"content": json.dumps({
                            "schema_version": 1, "classification": "UNKNOWN",
                            "action": "OWNER_REQUIRED"})}}]}

                with patch.object(knowledge_pipeline, "load_live_control", return_value=control), \
                        patch("advisory.openrouter_free", return_value=True), \
                        patch("advisory._prepare_http_json", return_value=send) as transport:
                    result = knowledge_pipeline.operational_advisory(
                        {"status": "unknown"}, {}, object(), store, runtime, env, clock)
                    self.assertEqual(result["status"], "RECONCILIATION_REQUIRED" if uncertain else "ADVISED")
                    self.assertTrue(result["owner_required"])
                    self.assertFalse(result["effect_authorized"])
                    self.assertEqual(store.load()[1]["operational_budget"]["status"],
                                     "RESERVED" if uncertain else "FINISHED")
                    payload = transport.call_args.args[2]
                    self.assertFalse(payload["provider"]["allow_fallbacks"])
                    self.assertEqual(payload["provider"]["max_price"]["completion"], 0)
                    repeat = knowledge_pipeline.operational_advisory(
                        {"status": "unknown"}, {}, object(), store, runtime, env, clock)
                    self.assertEqual(repeat["status"], "RECONCILIATION_REQUIRED" if uncertain else "WAIT_QUOTA")
                    self.assertEqual(calls, [True])

    def test_app_token_is_opt_in_and_guarded(self):
        env = {"KNOWLEDGE_BATCH_APP_CI": "true", "KNOWLEDGE_BATCH_PR_TOKEN": "opaque"}
        endpoint = knowledge_github.GitHubPipelineEndpoint(api=lambda *_: None, env=env)
        endpoint._runtime_context = {"pipeline_mode": "assisted"}
        self.assertIsNone(endpoint._batch_pull_token(None))
        endpoint._runtime_context = {"pipeline_mode": "autonomous"}
        with self.assertRaises(ValueError):
            endpoint._batch_pull_token(None)
        self.assertEqual(endpoint._batch_pull_token(lambda effect: effect()), "opaque")
        endpoint.env.pop("KNOWLEDGE_BATCH_PR_TOKEN")
        with self.assertRaises(ValueError):
            endpoint._batch_pull_token(lambda effect: effect())


if __name__ == "__main__":
    unittest.main()
