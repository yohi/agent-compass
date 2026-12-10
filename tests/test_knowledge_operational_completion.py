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

    def test_owner_settlement_preserves_charge_and_history(self):
        from copy import deepcopy
        from unittest.mock import Mock

        store = knowledge_state.InMemoryStore()
        head, state = store.load()
        original_runtime = {"run_id": 10, "master_sha": "a" * 40, "control_epoch": 2}
        day = datetime(2026, 12, 10, tzinfo=timezone.utc)
        knowledge_state.reserve_operational_advice(state, original_runtime, day)
        store.commit(head, state)
        original = deepcopy(state["operational_budget"])
        digest = knowledge_state.operational_reservation_id(original)
        control = {"schema_version": 1, "epoch": 3, "writer_authority": "stopped",
                   "pipeline_mode": "manual", "master_sha": "b" * 40,
                   "control_blob_sha": "c" * 40, "ref": "refs/heads/master"}
        runtime = {"repository": "yohi/agent-compass", "ref": "refs/heads/master",
                   "mode": "operational_reconciliation", "event": "workflow_dispatch",
                   "workflow_path": ".github/workflows/knowledge-pipeline.yml",
                   "master_sha": control["master_sha"], "control_epoch": 3,
                   "actor": "yohi", "triggering_actor": "yohi", "owner_verified": True,
                   "owner_id": 123, "run_id": 20, "run_attempt": 1,
                   "approval_digest": digest}
        endpoint = Mock()
        endpoint.operational_reconciliation_runtime.return_value = runtime
        endpoint.operational_reconciliation_evidence.return_value = {
            "target_run_attempt": 1, "target_conclusion": "cancelled"}
        endpoint.reconcile_effect.return_value = None
        with patch.object(knowledge_pipeline, "load_live_control", return_value=control):
            before = store.load()
            for invalid in (None, "", "f" * 64):
                self.assertEqual(knowledge_pipeline.reconcile_operational_reservation(
                    endpoint, store, invalid)["status"], "HOLD")
            for invalid_runtime in ({**runtime, "owner_verified": False},
                                    {**runtime, "triggering_actor": "other"},
                                    {**runtime, "repository": "other/repo"},
                                    {**runtime, "control_epoch": 2}):
                endpoint.operational_reconciliation_runtime.return_value = invalid_runtime
                self.assertEqual(knowledge_pipeline.reconcile_operational_reservation(
                    endpoint, store, digest)["status"], "HOLD")
            endpoint.operational_reconciliation_runtime.return_value = runtime
            proof = endpoint.operational_reconciliation_evidence.return_value
            endpoint.operational_reconciliation_evidence.return_value = None
            self.assertEqual(knowledge_pipeline.reconcile_operational_reservation(
                endpoint, store, digest)["status"], "HOLD")
            endpoint.operational_reconciliation_evidence.return_value = proof
            with patch.object(store, "commit", side_effect=ValueError("state_head_changed")):
                self.assertEqual(knowledge_pipeline.reconcile_operational_reservation(
                    endpoint, store, digest)["status"], "HOLD")
            self.assertEqual(store.load(), before)
            self.assertFalse(knowledge_pipeline.authorize_mutation(
                control, 3, "inference", runtime))
            self.assertFalse(knowledge_pipeline.authorize_mutation(
                control, 3, "state_write", runtime))
            result = knowledge_pipeline.reconcile_operational_reservation(endpoint, store, digest)
            self.assertEqual(result["status"], "RECONCILED")
            final_head, final = store.load()
            self.assertEqual(final["operational_budget"], {**original, "status": "CHARGED_UNKNOWN"})
            self.assertEqual(final["operational_reconciliations"][digest]["reservation"], original)
            self.assertEqual(final["budgets"], state["budgets"])
            self.assertEqual(knowledge_state.GitStateBackend._state_from_tree(
                knowledge_state.GitStateBackend.files_for(final)), final)
            inconsistent = deepcopy(final)
            inconsistent["operational_budget"]["status"] = "RESERVED"
            with self.assertRaises(ValueError):
                knowledge_state.validate_state(inconsistent)
            self.assertEqual(knowledge_pipeline.reconcile_operational_reservation(
                endpoint, store, digest)["status"], "ALREADY_RECONCILED")
            self.assertEqual(store.load(), (final_head, final))
            self.assertEqual(knowledge_state.reserve_operational_advice(final, original_runtime, day),
                             "WAIT_QUOTA")
            tomorrow = datetime(2026, 12, 11, tzinfo=timezone.utc)
            self.assertEqual(knowledge_state.reserve_operational_advice(
                final, {**original_runtime, "run_id": 21}, tomorrow), "RESERVED")
            self.assertEqual(final["operational_budget"]["monthly"], 2)
            self.assertEqual(final["operational_reconciliations"][digest]["reservation"], original)
            class EmptyWriters:
                def list_writer_runs(self, group):
                    return []
            self.assertEqual(knowledge_pipeline.drain_writer_runs(
                EmptyWriters(), owner="yohi", actor="yohi", triggering_actor="yohi",
                store=store)["status"], "DRAINED")

    def test_drain_blocks_unknown_even_when_advice_disabled(self):
        store = knowledge_state.InMemoryStore()
        head, state = store.load()
        runtime = {"run_id": 10, "master_sha": "a" * 40, "control_epoch": 2}
        knowledge_state.reserve_operational_advice(
            state, runtime, datetime(2026, 12, 10, tzinfo=timezone.utc))
        store.commit(head, state)

        class EmptyWriters:
            def list_writer_runs(self, group):
                return []

        result = knowledge_pipeline.drain_writer_runs(
            EmptyWriters(), owner="yohi", actor="yohi", triggering_actor="yohi", store=store)
        self.assertEqual(result["status"], "RECONCILIATION_REQUIRED")

    def test_owner_dispatch_requires_canonical_owner_and_exact_opt_in(self):
        from unittest.mock import Mock

        digest = "a" * 64
        runtime = {"event": "workflow_dispatch", "run_id": 20, "run_attempt": 1,
                   "master_sha": "b" * 40, "workflow_path": ".github/workflows/knowledge-pipeline.yml"}
        user = {"login": "yohi", "id": 123, "type": "User"}
        run = {"status": "in_progress", "run_attempt": 1, "head_sha": runtime["master_sha"],
               "path": runtime["workflow_path"], "event": "workflow_dispatch",
               "actor": user, "triggering_actor": user}
        endpoint = knowledge_github.GitHubPipelineEndpoint(api=lambda *_: None, env={
            "KNOWLEDGE_OPERATIONAL_RESERVATION_ID": digest,
            "KNOWLEDGE_OPERATIONAL_RECONCILE": "true",
        })
        endpoint.runtime_context = Mock(return_value=runtime)
        endpoint.get_run = Mock(return_value=run)
        endpoint._request = Mock(return_value={"full_name": "yohi/agent-compass", "owner": user})
        verified = endpoint.operational_reconciliation_runtime()
        self.assertTrue(verified["owner_verified"])
        self.assertEqual(verified["approval_digest"], digest)
        endpoint.runtime_context.assert_called_with(job_name="reconcile-operational")
        for change in ({"actor": {**user, "id": 999}},
                       {"triggering_actor": {**user, "type": "Bot"}},
                       {"status": "completed"}, {"event": "schedule"}):
            endpoint.get_run.return_value = {**run, **change}
            self.assertEqual(endpoint.operational_reconciliation_runtime(), {})
        endpoint.get_run.return_value = run
        endpoint.env.pop("KNOWLEDGE_OPERATIONAL_RECONCILE")
        self.assertEqual(endpoint.operational_reconciliation_runtime(), {})

    def test_terminal_run_and_writer_evidence(self):
        import hashlib
        import json
        from unittest.mock import Mock

        row = {"run_id": 10, "master_sha": "a" * 40, "epoch": 2, "day_utc": "2026-12-10",
               "daily": 1, "monthly": 3, "status": "RESERVED"}
        runtime = {"run_id": 20, "run_attempt": 1, "master_sha": "b" * 40,
                   "workflow_path": ".github/workflows/knowledge-pipeline.yml"}
        repo = {"full_name": "yohi/agent-compass"}
        target = {"id": 10, "status": "completed", "conclusion": "cancelled",
                  "run_attempt": 1, "workflow_id": 123, "path": runtime["workflow_path"],
                  "head_branch": "master", "head_sha": row["master_sha"], "event": "schedule",
                  "repository": repo, "head_repository": repo,
                  "created_at": "2026-12-10T01:00:00Z", "updated_at": "2026-12-10T02:00:00Z"}
        current = {"id": 20, "status": "in_progress", "repository": repo,
                   "path": runtime["workflow_path"], "head_sha": runtime["master_sha"], "run_attempt": 1}
        raw = json.dumps({"schema_version": 1, "epoch": 2, "writer_authority": "pipeline",
                          "pipeline_mode": "autonomous"}).encode()
        sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        endpoint = knowledge_github.GitHubPipelineEndpoint(api=lambda *_: None,
            env={"KNOWLEDGE_PIPELINE_WORKFLOW_ID": "123"})
        endpoint.operational_reconciliation_runtime = Mock(return_value=runtime)
        endpoint.get_run = Mock(return_value=target)
        endpoint.committed_workflow_blob_sha = Mock(return_value=sha)
        endpoint._git_blob_bytes = Mock(return_value=raw)
        endpoint.get_attempt_jobs = Mock(return_value={"jobs": [{"name": "curate", "status": "completed"}]})

        def pages(method, path):
            rows = [current] if "status=in_progress&" in path else []
            return {"total_count": len(rows), "workflow_runs": rows}

        endpoint._request = Mock(side_effect=pages)
        self.assertEqual(endpoint.operational_reconciliation_evidence(row, runtime),
                         {"target_run_attempt": 1, "target_conclusion": "cancelled"})
        for change in ({"status": "in_progress"}, {"head_sha": "f" * 40},
                       {"created_at": "2026-12-11T01:00:00Z"}, {"repository": {"full_name": "other/repo"}}):
            endpoint.get_run.return_value = {**target, **change}
            self.assertIsNone(endpoint.operational_reconciliation_evidence(row, runtime))
        endpoint.get_run.return_value = target
        endpoint._request.side_effect = None
        endpoint._request.return_value = {"total_count": 101, "workflow_runs": []}
        self.assertIsNone(endpoint.operational_reconciliation_evidence(row, runtime))
        endpoint._request.return_value = {"total_count": 1, "workflow_runs": [
            {"id": 99, "status": "queued", "repository": repo}]}
        self.assertIsNone(endpoint.operational_reconciliation_evidence(row, runtime))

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
