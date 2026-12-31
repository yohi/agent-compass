import hashlib
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import unittest
from datetime import UTC, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import check_portal
import compass
import knowledge_pipeline


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "yohi/agent-compass"
MASTER = "refs/heads/master"
WRITER_GROUP = "agent-compass-knowledge-writer"


INITIAL_CONTROL_FIXTURE = {
    "schema_version": 1,
    "epoch": 1,
    "writer_authority": "stopped",
    "pipeline_mode": "manual",
}


def control(authority, mode, epoch=7):
    return {
        "schema_version": 1,
        "epoch": epoch,
        "writer_authority": authority,
        "pipeline_mode": mode,
    }


def live_control_endpoint(body, blob_sha):
    snapshot = {
        "ref": MASTER,
        "commit_sha": "a" * 40,
        "path": "registry/knowledge-control.json",
        "blob_sha": blob_sha,
        "content": body,
    }
    return SimpleNamespace(read_master_control=lambda: snapshot)


def fake_subprocess(run):
    return SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError)


def runtime(mode, *, legacy_enabled=True, owner=True, reviewed=True):
    return {
        "repository": REPOSITORY,
        "ref": MASTER,
        "master_sha": "a" * 40,
        "event": "workflow_dispatch" if owner else "schedule",
        "actor": "yohi" if owner else "github-actions[bot]",
        "triggering_actor": "yohi" if owner else "yohi",
        "legacy_enabled": legacy_enabled,
        "evidence_reviewed": reviewed,
        "mode": mode,
        "pipeline_mode": mode,
    }


class ControlEndpoint:
    def __init__(self, value):
        self.value = value
        self.commit_sha = "a" * 40
        self.read_count = 0

    def read_master_control(self):
        self.read_count += 1
        body = (json.dumps(value := self.value, sort_keys=True, separators=(",", ":"))
                + "\n").encode("utf-8")
        blob_header = f"blob {len(body)}\0".encode("ascii")
        return {
            "ref": MASTER,
            "commit_sha": self.commit_sha,
            "path": "registry/knowledge-control.json",
            "blob_sha": hashlib.sha1(blob_header + body).hexdigest(),
            "content": body,
        }


class KnowledgeCutoverTests(unittest.TestCase):
    def test_scheduler_source_selection_accepts_os_environ_mapping(self):
        with patch.dict(os.environ, {"KNOWLEDGE_PIPELINE_SCHEDULER": "github"}):
            self.assertTrue(knowledge_pipeline.scheduler_source_allowed(
                os.environ, "schedule",
            ))
            self.assertTrue(knowledge_pipeline.scheduler_source_allowed(
                os.environ, "workflow_dispatch",
            ))

    def test_scheduler_source_selection_is_explicit_and_event_bound(self):
        source_allowed = knowledge_pipeline.scheduler_source_allowed
        cases = (
            ({}, "schedule", True),
            ({"KNOWLEDGE_PIPELINE_SCHEDULER": "github"}, "schedule", True),
            ({"KNOWLEDGE_PIPELINE_SCHEDULER": "circleci"}, "workflow_dispatch", True),
            ({"KNOWLEDGE_PIPELINE_SCHEDULER": "circleci"}, "schedule", False),
            ({"KNOWLEDGE_PIPELINE_SCHEDULER": "github"}, "workflow_dispatch", True),
            ({"KNOWLEDGE_PIPELINE_SCHEDULER": "unknown"}, "schedule", False),
            ({"KNOWLEDGE_PIPELINE_SCHEDULER": "unknown"}, "workflow_dispatch", True),
            ({"KNOWLEDGE_PIPELINE_SCHEDULER": ""}, "schedule", True),
        )
        for env, event, expected in cases:
            with self.subTest(env=env, event=event):
                self.assertEqual(source_allowed(env, event), expected)

    def test_scheduler_slot_must_match_exact_utc_window(self):
        slot = "circleci-20261224-1847z"
        self.assertTrue(knowledge_pipeline.scheduler_slot_is_current(
            slot, "2026-12-24T18:48:25Z",
            datetime(2026, 12, 24, 19, 16, tzinfo=UTC),
        ))
        for invalid_slot, created_at, now in (
            (
                slot, "2026-12-24T19:17:00Z",
                datetime(2026, 12, 24, 23, 00, tzinfo=UTC),
            ),
            (
                slot, "2026-12-24T18:46:59Z",
                datetime(2026, 12, 24, 18, 50, tzinfo=UTC),
            ),
            (
                "circleci-20261223-1847z", "2026-12-24T18:48:25Z",
                datetime(2026, 12, 24, 18, 50, tzinfo=UTC),
            ),
            (
                "circleci-20261324-1847z", "2026-12-24T18:48:25Z",
                datetime(2026, 12, 24, 18, 50, tzinfo=UTC),
            ),
        ):
            with self.subTest(slot=invalid_slot, created_at=created_at, now=now):
                self.assertFalse(knowledge_pipeline.scheduler_slot_is_current(
                    invalid_slot, created_at, now,
                ))

    def test_scheduler_admission_uses_run_creation_and_expires_at_next_slot(self):
        slot = "circleci-20261230-1847z"
        delayed_start = datetime(2026, 12, 30, 23, 39, 57, tzinfo=UTC)
        created_at = "2026-12-30T18:48:25Z"

        self.assertTrue(knowledge_pipeline.scheduler_slot_is_current(
            slot, created_at, delayed_start,
        ))

        invalid_cases = (
            (slot, "2026-12-30T18:46:59Z", delayed_start),
            (slot, "2026-12-30T19:17:00Z", delayed_start),
            (slot, "2026-12-30T18:48:25Z", datetime(
                2026, 12, 31, 18, 47, tzinfo=UTC,
            )),
            (slot, "2026-12-30T18:48:25Z", datetime(
                2026, 12, 30, 18, 48, 24, tzinfo=UTC,
            )),
            (slot, None, delayed_start),
            (slot, "not-a-timestamp", delayed_start),
            (slot, "2026-12-30T18:48:25", delayed_start),
            (slot, "2026-12-30T18:48:26Z", datetime(
                2026, 12, 30, 18, 48, 25, tzinfo=UTC,
            )),
            ("circleci-20261231-1847z", created_at, delayed_start),
        )
        for candidate_slot, candidate_created_at, now in invalid_cases:
            with self.subTest(
                slot=candidate_slot, created_at=candidate_created_at, now=now,
            ):
                self.assertFalse(
                    knowledge_pipeline.scheduler_slot_is_current(
                        candidate_slot, candidate_created_at, now,
                    ),
                )

    def test_scheduler_duplicate_gate_ignores_current_run_but_rejects_prior_slot(self):
        slot = "circleci-20261224-1847z"
        own = {"id": 55, "display_title": f"Knowledge pipeline [{slot}]"}
        prior = {"id": 54, "display_title": f"Knowledge pipeline [{slot}]"}

        self.assertFalse(knowledge_pipeline.scheduler_slot_has_prior_run(
            [own], slot, 55,
        ))
        self.assertTrue(knowledge_pipeline.scheduler_slot_has_prior_run(
            [own, prior], slot, 55,
        ))
        with self.assertRaises(ValueError):
            knowledge_pipeline.scheduler_slot_has_prior_run(
                [{"id": 55, "display_title": "Knowledge pipeline [another-slot]"}],
                slot,
                55,
            )
        with self.assertRaises(ValueError):
            knowledge_pipeline.scheduler_slot_has_prior_run([{}], slot, 55)

    def test_circleci_autonomous_mutation_requires_exact_scheduler_runtime(self):
        current = control("pipeline", "autonomous")
        accepted = runtime("autonomous", owner=False)
        accepted.update({
            "event": "workflow_dispatch",
            "actor": "agent-compass-scheduler[bot]",
            "triggering_actor": "agent-compass-scheduler[bot]",
            "scheduler_source": "circleci",
            "scheduler_slot": "circleci-20261224-1847z",
            "scheduler_slot_valid": True,
        })

        for operation in ("pipeline", "reservation"):
            with self.subTest(operation=operation):
                self.assertIs(knowledge_pipeline.authorize_mutation(
                    current, current["epoch"], operation, accepted,
                ), True)
        for field, value in (
            ("actor", "attacker"),
            ("triggering_actor", "attacker"),
            ("repository", "attacker/agent-compass"),
            ("ref", "refs/heads/feature"),
            ("pipeline_mode", "assisted"),
            ("scheduler_slot", ""),
            ("scheduler_slot_valid", False),
            ("scheduler_source", "github"),
        ):
            invalid = {**accepted, field: value}
            for operation in ("pipeline", "reservation"):
                with self.subTest(field=field, operation=operation):
                    self.assertIs(knowledge_pipeline.authorize_mutation(
                        current, current["epoch"], operation, invalid,
                    ), False)

    def test_circleci_scheduler_cannot_authorize_owner_recovery_or_manual_reruns(self):
        scheduler = runtime("autonomous", owner=False)
        scheduler.update({
            "event": "workflow_dispatch",
            "actor": "agent-compass-scheduler[bot]",
            "triggering_actor": "agent-compass-scheduler[bot]",
            "scheduler_source": "circleci",
            "scheduler_slot": "circleci-20261224-1847z",
            "scheduler_slot_valid": True,
        })
        stopped = control("stopped", "manual")

        self.assertFalse(knowledge_pipeline.authorize_mutation(
            stopped, stopped["epoch"], "operational_reconciliation", scheduler,
        ))
        self.assertFalse(knowledge_pipeline.authorize_mutation(
            stopped, stopped["epoch"], "rollback", scheduler,
        ))

    def test_control_matrix_all_6_states_7_operations(self):
        cases = (
            ("legacy", control("legacy", "manual"), "legacy",
             (True, True, True, True, False, True, True)),
            ("offline", control("legacy", "manual"), "offline",
             (True, True, True, True, True, True, True)),
            ("assisted", control("pipeline", "assisted"), "assisted",
             (False, False, False, False, True, True, True)),
            ("autonomous", control("pipeline", "autonomous"), "autonomous",
             (False, False, False, False, True, True, True)),
            ("stopped", control("stopped", "manual"), "manual",
             (False, False, False, False, False, True, True)),
            ("rollback", control("stopped", "manual"), "rollback",
             (False, False, False, False, False, True, True)),
        )
        operations = (
            "legacy_maintenance",
            "legacy_advisory",
            "legacy_auto_adoption",
            "legacy_registration_adoption",
            "pipeline",
            "monitor",
            "pages_publish",
        )

        for name, current, mode, expected in cases:
            with self.subTest(state=name):
                permissions = tuple(
                    knowledge_pipeline.authorize_mutation(
                        current, current["epoch"], operation, runtime(mode),
                    )
                    for operation in operations
                )
                self.assertEqual(permissions, expected)

    def test_invalid_or_missing_control_denies_mutation(self):
        valid = control("pipeline", "assisted")
        valid_body = (json.dumps(valid, sort_keys=True, separators=(",", ":"))
                      + "\n").encode("utf-8")
        valid_blob = hashlib.sha1(
            f"blob {len(valid_body)}\0".encode("ascii") + valid_body,
        ).hexdigest()
        snapshots = (
            None,
            {},
            {
                "ref": "refs/heads/feature",
                "commit_sha": "a" * 40,
                "path": "registry/knowledge-control.json",
                "blob_sha": valid_blob,
                "content": valid_body,
            },
            {
                "ref": MASTER,
                "commit_sha": "a" * 40,
                "path": "registry/knowledge-control.json",
                "blob_sha": "0" * 40,
                "content": valid_body,
            },
        )
        for snapshot in snapshots:
            with self.subTest(snapshot=snapshot):
                class Endpoint:
                    def read_master_control(self):
                        return snapshot

                with self.assertRaises(ValueError):
                    knowledge_pipeline.load_live_control(Endpoint())

        malformed = [
            {"schema_version": 1, "epoch": True,
             "writer_authority": "pipeline", "pipeline_mode": "assisted"},
            {"schema_version": 1, "epoch": 7,
             "writer_authority": "legacy", "pipeline_mode": "autonomous"},
            {"schema_version": 1, "epoch": 7, "writer_authority": "pipeline",
             "pipeline_mode": "assisted", "unexpected": "field"},
        ]
        for document in malformed:
            with self.subTest(document=document):
                with self.assertRaises(ValueError):
                    knowledge_pipeline.validate_control(document)

        self.assertFalse(knowledge_pipeline.authorize_mutation(
            malformed[0], 7, "pipeline", runtime("assisted"),
        ))

    def test_live_control_uses_fixed_read_only_git_hash_command(self):
        body = (
            b'{\r\n  "schema_version": 1,\r\n  "epoch": 7,\r\n'
            b'  "writer_authority": "stopped",\r\n'
            b'  "pipeline_mode": "manual"\r\n}\n'
        )
        blob_sha = hashlib.sha1(
            f"blob {len(body)}\0".encode("ascii") + body,
        ).hexdigest()
        calls = []

        def git_run(args, **kwargs):
            calls.append((args, kwargs))
            if args == ["git", "rev-parse", "--show-object-format=storage"]:
                return SimpleNamespace(returncode=0, stdout=b"sha1\n", stderr=b"")
            if args == [
                "git", "hash-object", "-t", "blob", "--stdin", "--no-filters",
            ]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=(blob_sha + "\n").encode("ascii"),
                    stderr=b"",
                )
            self.fail(f"unexpected Git arguments: {args!r}")

        endpoint = live_control_endpoint(body, blob_sha)
        with patch.dict(os.environ, {
            "GIT_DIR": "/tmp/untrusted-git-dir",
            "GIT_OBJECT_DIRECTORY": "/tmp/untrusted-git-objects",
        }), patch.object(
            knowledge_pipeline,
            "subprocess",
            fake_subprocess(git_run),
            create=True,
        ):
            current = knowledge_pipeline.load_live_control(endpoint)

        self.assertEqual(current["writer_authority"], "stopped")
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0][0],
            ["git", "rev-parse", "--show-object-format=storage"],
        )
        self.assertEqual(
            calls[1][0],
            ["git", "hash-object", "-t", "blob", "--stdin", "--no-filters"],
        )
        self.assertEqual(calls[1][1]["input"], body)
        for _args, kwargs in calls:
            self.assertEqual(kwargs["cwd"], str(ROOT))
            self.assertEqual(kwargs["timeout"], 10)
            self.assertIs(kwargs["shell"], False)
            self.assertTrue(kwargs["check"])
            self.assertTrue(kwargs["capture_output"])
            self.assertEqual(set(kwargs["env"]), {"PATH"})

    def test_live_control_matches_fixed_git_blob_id_without_writing_objects(self):
        body = (
            b'{"epoch":7,"pipeline_mode":"manual","schema_version":1,'
            b'"writer_authority":"stopped"}\n'
        )
        endpoint = live_control_endpoint(
            body, "2a46e931f48cb68f5b905f174b655273437abdd2",
        )
        before = subprocess.run(
            ["git", "count-objects", "-v"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            shell=False,
        ).stdout

        current = knowledge_pipeline.load_live_control(endpoint)

        after = subprocess.run(
            ["git", "count-objects", "-v"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            shell=False,
        ).stdout
        self.assertEqual(current["control_blob_sha"],
                         "2a46e931f48cb68f5b905f174b655273437abdd2")
        self.assertEqual(after, before)

    def test_live_control_fails_closed_on_git_execution_errors(self):
        body = (
            b'{"epoch":7,"pipeline_mode":"manual","schema_version":1,'
            b'"writer_authority":"stopped"}\n'
        )
        blob_sha = hashlib.sha1(
            f"blob {len(body)}\0".encode("ascii") + body,
        ).hexdigest()
        format_ok = SimpleNamespace(returncode=0, stdout=b"sha1\n", stderr=b"")
        failures = (
            ("missing git for object format", (FileNotFoundError("git"),)),
            ("object format timeout", (
                subprocess.TimeoutExpired(["git"], 10),
            )),
            ("object format nonzero exit", (
                subprocess.CalledProcessError(128, ["git"]),
            )),
            ("missing git for blob hash", (format_ok, FileNotFoundError("git"))),
            ("blob hash timeout", (
                format_ok, subprocess.TimeoutExpired(["git"], 10),
            )),
            ("blob hash nonzero exit", (
                format_ok, subprocess.CalledProcessError(128, ["git"]),
            )),
        )
        for name, effects in failures:
            with self.subTest(failure=name):
                pending = iter(effects)

                def git_run(*_args, **_kwargs):
                    result = next(pending)
                    if isinstance(result, BaseException):
                        raise result
                    return result

                with patch.object(
                    knowledge_pipeline,
                    "subprocess",
                    fake_subprocess(git_run),
                    create=True,
                ), self.assertRaisesRegex(
                    ValueError, "^control_blob_verification$",
                ):
                    knowledge_pipeline.load_live_control(
                        live_control_endpoint(body, blob_sha),
                    )

    def test_live_control_rejects_unexpected_git_format_and_blob_output(self):
        body = (
            b'{"epoch":7,"pipeline_mode":"manual","schema_version":1,'
            b'"writer_authority":"stopped"}\n'
        )
        blob_sha = hashlib.sha1(
            f"blob {len(body)}\0".encode("ascii") + body,
        ).hexdigest()
        malformed_formats = (b"", b"sha256\n", b"sha1\nsha256\n")
        for output in malformed_formats:
            with self.subTest(object_format=output):
                calls = []

                def git_run(args, **_kwargs):
                    calls.append(args)
                    return SimpleNamespace(
                        returncode=0, stdout=output, stderr=b"",
                    )

                with patch.object(
                    knowledge_pipeline,
                    "subprocess",
                    fake_subprocess(git_run),
                    create=True,
                ), self.assertRaisesRegex(
                    ValueError, "^control_blob_verification$",
                ):
                    knowledge_pipeline.load_live_control(
                        live_control_endpoint(body, blob_sha),
                    )
                self.assertEqual(
                    calls,
                    [["git", "rev-parse", "--show-object-format=storage"]],
                )

        malformed_hashes = (
            b"",
            None,
            "a" * 40,
            b"a" * 40,
            b"a" * 39 + b"\n",
            b"A" * 40 + b"\n",
            b"g" * 40 + b"\n",
            b"a" * 64 + b"\n",
            b"a" * 40 + b"\nextra\n",
            b"a" * 40 + b"\n" + b"b" * 40 + b"\n",
        )
        for output in malformed_hashes:
            with self.subTest(blob_output=output):
                outputs = iter((
                    SimpleNamespace(returncode=0, stdout=b"sha1\n", stderr=b""),
                    SimpleNamespace(returncode=0, stdout=output, stderr=b""),
                ))
                with patch.object(
                    knowledge_pipeline,
                    "subprocess",
                    fake_subprocess(
                        lambda *_args, **_kwargs: next(outputs),
                    ),
                    create=True,
                ), self.assertRaisesRegex(
                    ValueError, "^control_blob_verification$",
                ):
                    knowledge_pipeline.load_live_control(
                        live_control_endpoint(body, blob_sha),
                    )

    def test_live_control_preserves_blob_mismatch_error(self):
        body = (
            b'{"epoch":7,"pipeline_mode":"manual","schema_version":1,'
            b'"writer_authority":"stopped"}\n'
        )
        with self.assertRaisesRegex(ValueError, "^control_blob_mismatch$"):
            knowledge_pipeline.load_live_control(
                live_control_endpoint(body, "0" * 40),
            )

    def test_fenced_effect_denies_malformed_runtime_without_running_effect(self):
        endpoint = ControlEndpoint(control("pipeline", "assisted"))
        actions = []

        result = knowledge_pipeline.execute_fenced_effect(
            endpoint,
            expected_epoch=7,
            operation="state_write",
            runtime=None,
            effect=lambda: actions.append("write"),
        )

        self.assertEqual(result["status"], "DENIED")
        self.assertEqual(actions, [])

    def test_manual_does_not_enable_legacy(self):
        current = control("legacy", "manual")
        disabled_runtime = runtime("legacy", legacy_enabled=False)
        for operation in (
            "legacy_maintenance", "legacy_advisory", "legacy_auto_adoption",
            "legacy_registration_adoption",
        ):
            with self.subTest(operation=operation):
                self.assertFalse(knowledge_pipeline.authorize_mutation(
                    current, current["epoch"], operation, disabled_runtime,
                ))

        stopped = control("stopped", "manual")
        self.assertFalse(knowledge_pipeline.authorize_mutation(
            stopped, stopped["epoch"], "legacy_maintenance",
            runtime("legacy", legacy_enabled=True),
        ))

    def test_workflow_run_auto_adoption_requires_verified_upstream_attempt(self):
        current = control("legacy", "manual")
        upstream = runtime("legacy", owner=False)
        upstream.update({
            "event": "workflow_run",
            "upstream_workflow": "Independent adoption advisory",
            "upstream_conclusion": "success",
            "upstream_head_branch": "master",
            "upstream_repository": REPOSITORY,
        })

        self.assertFalse(knowledge_pipeline.authorize_mutation(
            current, current["epoch"], "legacy_auto_adoption", upstream,
        ))
        verified = dict(upstream, upstream_verified=True)
        self.assertTrue(knowledge_pipeline.authorize_mutation(
            current, current["epoch"], "legacy_auto_adoption", verified,
        ))

    def test_workflow_run_environment_maps_to_upstream_authority(self):
        current = control("legacy", "manual")
        values = {
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REF": MASTER,
            "GITHUB_SHA": "a" * 40,
            "GITHUB_EVENT_NAME": "workflow_run",
            "GITHUB_ACTOR": "github-actions[bot]",
            "KNOWLEDGE_CONTROL_TRIGGERING_ACTOR": "yohi",
            "KNOWLEDGE_CONTROL_MODE": "legacy",
            "KNOWLEDGE_CONTROL_ENABLED": "true",
            "KNOWLEDGE_CONTROL_EVIDENCE_REVIEWED": "false",
            "KNOWLEDGE_CONTROL_UPSTREAM_WORKFLOW": "Independent adoption advisory",
            "KNOWLEDGE_CONTROL_UPSTREAM_CONCLUSION": "success",
            "KNOWLEDGE_CONTROL_UPSTREAM_BRANCH": "master",
            "KNOWLEDGE_CONTROL_UPSTREAM_REPOSITORY": REPOSITORY,
            "KNOWLEDGE_CONTROL_UPSTREAM_VERIFIED": "true",
        }

        with patch.dict(os.environ, values, clear=False):
            mapped = knowledge_pipeline._legacy_runtime_from_environment()

        self.assertEqual(mapped["event"], "workflow_run")
        self.assertEqual(mapped["upstream_workflow"], values["KNOWLEDGE_CONTROL_UPSTREAM_WORKFLOW"])
        self.assertEqual(mapped["upstream_conclusion"], "success")
        self.assertEqual(mapped["upstream_head_branch"], "master")
        self.assertEqual(mapped["upstream_repository"], REPOSITORY)
        self.assertTrue(mapped["upstream_verified"])
        self.assertTrue(knowledge_pipeline.authorize_mutation(
            current, current["epoch"], "legacy_auto_adoption", mapped,
        ))

    def test_epoch_changed_before_reserve_inference_write_or_merge_denies_effect(self):
        current = control("pipeline", "assisted")
        endpoint = ControlEndpoint(current)
        actions = []
        for operation in (
            "reservation", "inference", "state_write", "receipt_write", "merge",
        ):
            with self.subTest(operation=operation):
                endpoint.value = control("pipeline", "assisted", epoch=8)
                result = knowledge_pipeline.execute_fenced_effect(
                    endpoint,
                    expected_epoch=7,
                    operation=operation,
                    runtime=runtime("assisted"),
                    effect=lambda op=operation: actions.append(op),
                )
                self.assertEqual(result["status"], "DENIED")
                self.assertEqual(actions, [])

    def test_master_advance_before_effect_denies_stale_pipeline_context(self):
        endpoint = ControlEndpoint(control("pipeline", "autonomous"))
        stale_runtime = runtime("autonomous")
        stale_runtime["master_sha"] = "b" * 40
        actions = []

        result = knowledge_pipeline.execute_fenced_effect(
            endpoint,
            expected_epoch=7,
            operation="state_write",
            runtime=stale_runtime,
            effect=lambda: actions.append("write"),
        )

        self.assertEqual(result["status"], "DENIED")
        self.assertEqual(actions, [])

    def test_epoch_changed_after_effect_reconciles_once_without_repeating(self):
        class MovingEndpoint(ControlEndpoint):
            def __init__(self):
                super().__init__(control("pipeline", "autonomous"))
                self.reconciled = []

            def reconcile_effect(self, operation):
                self.reconciled.append(operation)
                return {"status": "RECONCILED"}

        endpoint = MovingEndpoint()
        actions = []

        def effect():
            actions.append("merge")
            endpoint.value = control("stopped", "manual", epoch=8)
            return "merged"

        result = knowledge_pipeline.execute_fenced_effect(
            endpoint,
            expected_epoch=7,
            operation="merge",
            runtime=runtime("autonomous"),
            effect=effect,
        )

        self.assertEqual(result["status"], "RECONCILED")
        self.assertEqual(result["value"], "merged")
        self.assertEqual(actions, ["merge"])
        self.assertEqual(endpoint.reconciled, ["merge"])

    def test_master_advance_after_fenced_effect_requires_reconciliation(self):
        endpoint = ControlEndpoint(control("pipeline", "autonomous"))
        actions = []

        def effect():
            actions.append("write")
            endpoint.commit_sha = "b" * 40
            return "written"

        result = knowledge_pipeline.execute_fenced_effect(
            endpoint,
            expected_epoch=7,
            operation="state_write",
            runtime=runtime("autonomous"),
            effect=effect,
        )

        self.assertEqual(result["status"], "RECONCILE_REQUIRED")
        self.assertEqual(actions, ["write"])

    def test_legacy_effect_requires_live_legacy_control_before_and_after(self):
        endpoint = ControlEndpoint(control("legacy", "manual"))
        actions = []
        guard = getattr(knowledge_pipeline, "guard_legacy_effect", None)
        self.assertTrue(callable(guard), "legacy write guard is not implemented")
        with patch.dict(
            os.environ,
            {
                "KNOWLEDGE_CONTROL_OPERATION": "legacy_maintenance",
                "KNOWLEDGE_CONTROL_ENABLED": "true",
            },
            clear=False,
        ), patch.object(
            knowledge_pipeline, "_LEGACY_CONTROL_EPOCHS", {}, create=True,
        ):
            result = guard(
                "legacy_maintenance",
                lambda: actions.append("write") or "ok",
                endpoint=endpoint,
                runtime=runtime("legacy"),
            )

        self.assertEqual(result, "ok")
        self.assertEqual(actions, ["write"])
        self.assertGreaterEqual(endpoint.read_count, 3)

    def test_legacy_effect_is_denied_when_control_is_stopped(self):
        endpoint = ControlEndpoint(control("stopped", "manual"))
        actions = []
        guard = getattr(knowledge_pipeline, "guard_legacy_effect", None)
        self.assertTrue(callable(guard), "legacy write guard is not implemented")
        with patch.dict(
            os.environ,
            {
                "KNOWLEDGE_CONTROL_OPERATION": "legacy_maintenance",
                "KNOWLEDGE_CONTROL_ENABLED": "true",
            },
            clear=False,
        ), patch.object(
            knowledge_pipeline, "_LEGACY_CONTROL_EPOCHS", {}, create=True,
        ):
            with self.assertRaisesRegex(ValueError, "legacy_control_denied"):
                guard(
                    "legacy_maintenance",
                    lambda: actions.append("write"),
                    endpoint=endpoint,
                    runtime=runtime("legacy"),
                )

        self.assertEqual(actions, [])

    def test_legacy_effect_stops_if_control_epoch_changes_during_write(self):
        endpoint = ControlEndpoint(control("legacy", "manual"))
        actions = []
        guard = getattr(knowledge_pipeline, "guard_legacy_effect", None)
        self.assertTrue(callable(guard), "legacy write guard is not implemented")

        def effect():
            actions.append("write")
            endpoint.value = control("stopped", "manual", epoch=8)
            return "written"

        with patch.dict(
            os.environ,
            {
                "KNOWLEDGE_CONTROL_OPERATION": "legacy_maintenance",
                "KNOWLEDGE_CONTROL_ENABLED": "true",
            },
            clear=False,
        ), patch.object(
            knowledge_pipeline, "_LEGACY_CONTROL_EPOCHS", {}, create=True,
        ):
            with self.assertRaisesRegex(ValueError, "legacy_control_reconcile_required"):
                guard(
                    "legacy_maintenance", effect, endpoint=endpoint,
                    runtime=runtime("legacy"),
                )

        self.assertEqual(actions, ["write"])

    def test_legacy_effect_is_denied_if_master_advances_before_effect(self):
        class AdvancingEndpoint(ControlEndpoint):
            def read_master_control(self):
                self.read_count += 1
                self.commit_sha = "a" * 40 if self.read_count == 1 else "b" * 40
                body = (json.dumps(
                    self.value, sort_keys=True, separators=(",", ":"),
                ) + "\n").encode("utf-8")
                return {
                    "ref": MASTER,
                    "commit_sha": self.commit_sha,
                    "path": "registry/knowledge-control.json",
                    "blob_sha": hashlib.sha1(
                        f"blob {len(body)}\0".encode("ascii") + body,
                    ).hexdigest(),
                    "content": body,
                }

        endpoint = AdvancingEndpoint(control("legacy", "manual"))
        actions = []
        with patch.dict(
            os.environ,
            {
                "KNOWLEDGE_CONTROL_OPERATION": "legacy_maintenance",
                "KNOWLEDGE_CONTROL_ENABLED": "true",
            },
            clear=False,
        ), patch.object(
            knowledge_pipeline, "_LEGACY_CONTROL_EPOCHS", {}, create=True,
        ):
            with self.assertRaisesRegex(ValueError, "legacy_control_denied"):
                knowledge_pipeline.guard_legacy_effect(
                    "legacy_maintenance",
                    lambda: actions.append("write"),
                    endpoint=endpoint,
                    runtime=runtime("legacy"),
                )

        self.assertEqual(actions, [])

    def test_legacy_control_change_after_effect_stops_with_reconcile_required(self):
        class ChangingEndpoint(ControlEndpoint):
            def read_master_control(self):
                self.read_count += 1
                # Change the control only for the fence's post-effect read:
                # the legacy effect itself ran under an authorized control.
                if self.read_count >= 3:
                    if self.after_mode == "epoch":
                        self.value = control("legacy", "manual", epoch=8)
                    else:
                        self.commit_sha = "d" * 40
                body = (json.dumps(self.value, sort_keys=True, separators=(",", ":"))
                        + "\n").encode("utf-8")
                blob_header = f"blob {len(body)}\0".encode("ascii")
                return {
                    "ref": MASTER,
                    "commit_sha": self.commit_sha,
                    "path": "registry/knowledge-control.json",
                    "blob_sha": hashlib.sha1(blob_header + body).hexdigest(),
                    "content": body,
                }

        for after_mode in ("epoch", "master"):
            with self.subTest(after_mode=after_mode):
                endpoint = ChangingEndpoint(control("legacy", "manual"))
                endpoint.after_mode = after_mode
                actions = []
                with patch.dict(
                    os.environ,
                    {"KNOWLEDGE_CONTROL_OPERATION": "legacy_maintenance",
                     "KNOWLEDGE_CONTROL_ENABLED": "true"},
                    clear=False,
                ), patch.object(
                    knowledge_pipeline, "_LEGACY_CONTROL_EPOCHS", {}, create=True,
                ):
                    with self.assertRaisesRegex(
                        ValueError, "legacy_control_reconcile_required",
                    ):
                        knowledge_pipeline.guard_legacy_effect(
                            "legacy_maintenance",
                            lambda: actions.append("write"),
                            endpoint=endpoint,
                            runtime=runtime("legacy"),
                        )

                self.assertEqual(actions, ["write"])

    def test_live_github_control_endpoint_pins_contents_to_master_commit(self):
        body = (json.dumps(control("stopped", "manual"), sort_keys=True,
                           separators=(",", ":")) + "\n").encode("utf-8")
        calls = []
        responses = [
            {"ref": "refs/heads/master", "object": {
                "type": "commit", "sha": "c" * 40,
            }},
            {
                "type": "file",
                "path": "registry/knowledge-control.json",
                "sha": hashlib.sha1(
                    f"blob {len(body)}\0".encode("ascii") + body,
                ).hexdigest(),
                "encoding": "base64",
                "content": base64.b64encode(body).decode("ascii"),
            },
        ]

        def gh(*args):
            calls.append(args)
            return responses.pop(0)

        endpoint_type = getattr(knowledge_pipeline, "GitHubControlEndpoint", None)
        self.assertIsNotNone(endpoint_type, "live GitHub control reader is not implemented")
        endpoint = endpoint_type(gh=gh)
        snapshot = endpoint.read_master_control()

        self.assertEqual(snapshot["ref"], MASTER)
        self.assertEqual(snapshot["commit_sha"], "c" * 40)
        self.assertEqual(snapshot["path"], "registry/knowledge-control.json")
        self.assertEqual(snapshot["content"], body)
        self.assertEqual(len(calls), 2)
        self.assertIn("git/ref/heads/master", calls[0][0])
        self.assertIn("ref=" + "c" * 40, calls[1][0])

    def test_legacy_auto_adoption_accepts_only_trusted_advisory_completion(self):
        upstream = runtime("legacy", owner=False)
        upstream.update({
            "event": "workflow_run",
            "upstream_workflow": "Independent adoption advisory",
            "upstream_conclusion": "success",
            "upstream_head_branch": "master",
            "upstream_repository": REPOSITORY,
        })
        current = control("legacy", "manual")

        self.assertFalse(knowledge_pipeline.authorize_mutation(
            current, current["epoch"], "legacy_auto_adoption", upstream,
        ))
        upstream["upstream_verified"] = True
        self.assertTrue(knowledge_pipeline.authorize_mutation(
            current, current["epoch"], "legacy_auto_adoption", upstream,
        ))
        upstream["upstream_conclusion"] = "failure"
        self.assertFalse(knowledge_pipeline.authorize_mutation(
            current, current["epoch"], "legacy_auto_adoption", upstream,
        ))

    def test_compass_github_writes_use_live_guard_but_reads_do_not(self):
        guarded = []

        def run_guard(operation, effect, **_):
            guarded.append(operation)
            return effect()

        with patch.dict(
            os.environ,
            {"KNOWLEDGE_CONTROL_OPERATION": "legacy_maintenance"},
            clear=False,
        ), patch(
            "knowledge_pipeline.guard_legacy_effect", side_effect=run_guard,
            create=True,
        ), patch(
            "compass.subprocess.run",
            return_value=SimpleNamespace(stdout='{"ok": true}'),
        ) as run:
            compass.gh("repos/yohi/agent-compass/issues")
            self.assertEqual(guarded, [])
            compass.gh(
                "--method", "POST", "repos/yohi/agent-compass/issues",
                payload={"title": "synthetic"},
            )

        self.assertEqual(guarded, ["legacy_maintenance"])
        self.assertEqual(run.call_count, 2)

    def test_compass_github_write_is_denied_when_operation_is_unset(self):
        with patch.dict(os.environ, {}, clear=True), patch(
            "compass.subprocess.run",
            return_value=SimpleNamespace(stdout='{"ok": true}'),
        ) as run:
            with self.assertRaisesRegex(ValueError, "legacy_control_denied"):
                compass.gh(
                    "--method", "POST", "repos/yohi/agent-compass/issues",
                    payload={"title": "synthetic"},
                )

        run.assert_not_called()

    def test_compass_monitor_issue_write_uses_monitor_guard(self):
        guarded = []

        def run_guard(effect, **_):
            guarded.append("monitor")
            return effect()

        with patch.dict(
            os.environ, {"KNOWLEDGE_CONTROL_OPERATION": "monitor"}, clear=False,
        ), patch(
            "knowledge_pipeline.guard_monitor_effect",
            side_effect=run_guard,
            create=True,
        ), patch(
            "compass.subprocess.run",
            return_value=SimpleNamespace(stdout='{"ok": true}'),
        ) as run:
            compass.gh(
                "--method", "POST", "repos/yohi/agent-compass/issues",
                payload={"title": "Agent Compass — source monitor state", "body": "synthetic"},
            )

        self.assertEqual(guarded, ["monitor"])
        run.assert_called_once()

    def test_monitor_effect_remains_available_when_writers_are_stopped(self):
        endpoint = ControlEndpoint(control("stopped", "manual"))
        effects = []
        with patch.dict(
            os.environ, {"KNOWLEDGE_CONTROL_OPERATION": "monitor"}, clear=False,
        ):
            result = knowledge_pipeline.guard_monitor_effect(
                lambda: effects.append("issue_metadata") or "ok",
                endpoint=endpoint,
                runtime=runtime("manual"),
            )

        self.assertEqual(result, "ok")
        self.assertEqual(effects, ["issue_metadata"])
        self.assertGreaterEqual(endpoint.read_count, 3)

    def test_monitor_operation_cannot_write_registry_api_paths(self):
        with patch.dict(
            os.environ, {"KNOWLEDGE_CONTROL_OPERATION": "monitor"}, clear=False,
        ), patch("compass.subprocess.run") as run:
            with self.assertRaisesRegex(ValueError, "monitor_write_scope"):
                compass.gh(
                    "--method", "PATCH",
                    "repos/yohi/agent-compass/contents/registry/practices.json",
                    payload={"message": "synthetic"},
                )

        run.assert_not_called()

    def test_drain_keeps_canceled_runs_obligations_across_calls(self):
        import knowledge_state

        class Runs:
            def __init__(self):
                self.rows = [
                    {"id": 31, "status": "in_progress", "workflow_id": 301},
                ]
                self.cancelled = []
                self.reconcile_attempts = 0

            def list_writer_runs(self, group):
                # GitHub stops listing cancelled-but-unreconciled runs in the
                # shared writer groups, so the obligations must carry them.
                if self.reconcile_attempts:
                    return [
                        row for row in self.rows
                        if row.get("conclusion") != "cancelled"
                    ]
                return list(self.rows)

            def cancel_run(self, run_id):
                self.cancelled.append(run_id)
                for row in self.rows:
                    if row["id"] == run_id:
                        row["status"] = "completed"
                        row["conclusion"] = "cancelled"

            def reconcile_run_effects(self, run_id):
                self.reconcile_attempts += 1
                if self.reconcile_attempts == 1:
                    raise OSError("simulated reconciliation outage")
                return {"status": "RECONCILED", "run_id": run_id}

        endpoint = Runs()
        store = knowledge_state.InMemoryStore()
        first = knowledge_pipeline.drain_writer_runs(
            endpoint, owner="yohi", actor="yohi", triggering_actor="yohi",
            store=store,
        )

        self.assertEqual(first["status"], "RECONCILIATION_REQUIRED", first)
        self.assertEqual(endpoint.cancelled, [31])
        self.assertEqual(first["runs"], [31])
        self.assertEqual(
            first["obligations"],
            {"31": {"run_id": 31, "workflow_id": 301}},
        )

        second = knowledge_pipeline.drain_writer_runs(
            endpoint, owner="yohi", actor="yohi", triggering_actor="yohi",
            obligations=first["obligations"], store=store,
        )

        self.assertEqual(second["status"], "DRAINED", second)
        self.assertEqual(endpoint.reconcile_attempts, 2)
        self.assertEqual(second["obligations"], {})

    def test_drain_persists_obligation_before_cancel_and_loads_it_on_retry(self):
        import knowledge_state

        class Runs:
            def __init__(self):
                self.rows = [{"id": 41, "status": "in_progress", "workflow_id": 401}]
                self.store = knowledge_state.InMemoryStore()
                self.persisted_at_cancel = None
                self.reconcile_attempts = 0

            def list_writer_runs(self, _group):
                if self.reconcile_attempts:
                    return []
                return list(self.rows)

            def cancel_run(self, run_id):
                self.persisted_at_cancel = self.store.load()[1]["drain_obligations"]
                self.rows[0].update({"status": "completed", "conclusion": "cancelled"})

            def reconcile_run_effects(self, run_id):
                self.reconcile_attempts += 1
                if self.reconcile_attempts == 1:
                    raise OSError("retry reconciliation")
                return {"status": "RECONCILED", "run_id": run_id}

        endpoint = Runs()
        first = knowledge_pipeline.drain_writer_runs(
            endpoint, owner="yohi", actor="yohi", triggering_actor="yohi",
            store=endpoint.store,
        )
        self.assertEqual(first["status"], "RECONCILIATION_REQUIRED")
        self.assertEqual(
            endpoint.persisted_at_cancel,
            {"41": {"run_id": 41, "workflow_id": 401}},
        )

        second = knowledge_pipeline.drain_writer_runs(
            endpoint, owner="yohi", actor="yohi", triggering_actor="yohi",
            store=endpoint.store,
        )
        self.assertEqual(second["status"], "DRAINED")
        self.assertEqual(second["obligations"], {})
        self.assertEqual(endpoint.store.load()[1]["drain_obligations"], {})

    def test_drain_fails_closed_before_cancel_when_no_durable_store_is_given(self):
        class Runs:
            def __init__(self):
                self.cancelled = []

            def list_writer_runs(self, _group):
                return [{"id": 42, "status": "in_progress", "workflow_id": 402}]

            def cancel_run(self, run_id):
                self.cancelled.append(run_id)

        endpoint = Runs()

        result = knowledge_pipeline.drain_writer_runs(
            endpoint,
            owner="yohi",
            actor="yohi",
            triggering_actor="yohi",
        )

        self.assertEqual(result["status"], "DRAIN_REQUIRED")
        self.assertEqual(endpoint.cancelled, [])

    def test_active_and_queued_runs_are_drained_before_rollback(self):
        import knowledge_state

        class Runs:
            def __init__(self):
                self.rows = [
                    {"id": 11, "status": "in_progress", "workflow_id": 501},
                    {"id": 12, "status": "queued", "workflow_id": 501},
                    {"id": 13, "status": "completed"},
                ]
                self.cancelled = []
                self.reconciled = []

            def list_writer_runs(self, group):
                self.assert_group = group
                return list(self.rows)

            def cancel_run(self, run_id):
                self.cancelled.append(run_id)
                for row in self.rows:
                    if row["id"] == run_id:
                        row["status"] = "completed"
                        row["conclusion"] = "cancelled"

            def reconcile_run_effects(self, run_id):
                self.reconciled.append(run_id)
                return {"status": "RECONCILED", "run_id": run_id}

        endpoint = Runs()
        store = knowledge_state.InMemoryStore()
        result = knowledge_pipeline.drain_writer_runs(
            endpoint, owner="yohi", actor="yohi", triggering_actor="yohi",
            store=store,
        )
        self.assertEqual(endpoint.assert_group, WRITER_GROUP)
        self.assertEqual(endpoint.cancelled, [11, 12])
        self.assertEqual(endpoint.reconciled, [11, 12])
        self.assertEqual(result["status"], "DRAINED")
        self.assertEqual(result["runs"], [11, 12])
        self.assertEqual(result["obligations"], {})

    def test_drain_reconciles_runs_from_legacy_and_shared_writer_groups(self):
        legacy_groups = {
            "agent-compass-knowledge-maintenance": [
                {"id": 21, "status": "queued", "workflow_id": 502},
            ],
            "agent-compass-advisory": [
                {"id": 22, "status": "in_progress", "workflow_id": 503},
            ],
            "agent-compass-adoption": [
                {"id": 23, "status": "waiting", "workflow_id": 504},
            ],
            WRITER_GROUP: [
                {"id": 24, "status": "pending", "workflow_id": 501},
            ],
        }

        class Runs:
            def __init__(self):
                self.groups = []
                self.cancelled = []
                self.reconciled = []

            def list_writer_runs(self, group):
                self.groups.append(group)
                return legacy_groups[group]

            def cancel_run(self, run_id):
                self.cancelled.append(run_id)
                for rows in legacy_groups.values():
                    for row in rows:
                        if row["id"] == run_id:
                            row["status"] = "completed"
                            row["conclusion"] = "cancelled"

            def reconcile_run_effects(self, run_id):
                self.reconciled.append(run_id)
                return {"status": "RECONCILED", "run_id": run_id}

        endpoint = Runs()
        import knowledge_state

        result = knowledge_pipeline.drain_writer_runs(
            endpoint, owner="yohi", actor="yohi", triggering_actor="yohi",
            store=knowledge_state.InMemoryStore(),
        )

        expected_groups = {
            "agent-compass-knowledge-maintenance",
            "agent-compass-advisory",
            "agent-compass-adoption",
            WRITER_GROUP,
        }
        self.assertEqual(set(endpoint.groups), expected_groups)
        self.assertEqual(endpoint.cancelled, [21, 22, 23, 24])
        self.assertEqual(endpoint.reconciled, [21, 22, 23, 24])
        self.assertEqual(result["status"], "DRAINED")
        self.assertEqual(result["runs"], [21, 22, 23, 24])
        self.assertEqual(result["obligations"], {})

    def test_rollback_requires_owner_and_reconciled_reservations(self):
        stopped = control("stopped", "manual")
        rollback = runtime("rollback")
        self.assertFalse(knowledge_pipeline.authorize_mutation(
            stopped, stopped["epoch"], "rollback", rollback,
        ))
        authorized = dict(rollback, rollback_owner_approved=True,
                          reservations_reconciled=True,
                          writer_runs_drained=True)
        self.assertTrue(knowledge_pipeline.authorize_mutation(
            stopped, stopped["epoch"], "rollback", authorized,
        ))
        unauthorized = dict(authorized, actor="automation",
                            triggering_actor="automation")
        self.assertFalse(knowledge_pipeline.authorize_mutation(
            stopped, stopped["epoch"], "rollback", unauthorized,
        ))

    def test_writer_groups_shared_but_validator_monitor_and_pages_are_independent(self):
        writers = (
            "maintenance.yml", "advisory.yml", "auto-adopt.yml",
            "register.yml", "adopt.yml", "knowledge-pipeline.yml",
        )
        for filename in writers:
            with self.subTest(workflow=filename):
                text = (ROOT / ".github/workflows" / filename).read_text(
                    encoding="utf-8",
                )
                if filename == "knowledge-pipeline.yml":
                    match = re.search(
                        r"(?m)^    concurrency:\n      group: ([^\n]+)\n"
                        r"      cancel-in-progress: false$",
                        text,
                    )
                else:
                    match = re.search(
                        r"(?m)^concurrency:\n  group: ([^\n]+)\n"
                        r"  cancel-in-progress: false$",
                        text,
                    )
                self.assertIsNotNone(match, filename)
                self.assertEqual(match.group(1), WRITER_GROUP)

        independent = (
            "validate.yml", "validate-knowledge-batch.yml",
            "validate-adoption.yml", "monitor.yml", "pages.yml",
            "portal-health.yml",
        )
        for filename in independent:
            with self.subTest(workflow=filename):
                text = (ROOT / ".github/workflows" / filename).read_text(
                    encoding="utf-8",
                )
                self.assertNotIn(WRITER_GROUP, text)

    def test_legacy_writer_effects_are_bound_to_live_control_operations(self):
        operations = {
            "maintenance.yml": "legacy_maintenance",
            "advisory.yml": "legacy_advisory",
            "auto-adopt.yml": "legacy_auto_adoption",
            "register.yml": "legacy_registration_adoption",
            "adopt.yml": "legacy_registration_adoption",
        }
        for filename, operation in operations.items():
            with self.subTest(workflow=filename):
                text = (ROOT / ".github/workflows" / filename).read_text(
                    encoding="utf-8",
                )
                self.assertIn("KNOWLEDGE_CONTROL_OPERATION", text)
                self.assertIn(operation, text)
                self.assertIn("KNOWLEDGE_CONTROL_ENABLED", text)
                self.assertIn("GH_TOKEN: ${{ github.token }}", text)

    def test_legacy_writer_workflows_keep_only_owner_dispatch_recovery(self):
        for filename in ("maintenance.yml", "advisory.yml", "auto-adopt.yml"):
            with self.subTest(workflow=filename):
                text = (ROOT / ".github/workflows" / filename).read_text(
                    encoding="utf-8",
                )
                triggers = re.search(
                    r"(?ms)^on:\n(?P<body>.*?)(?=^permissions:)",
                    text,
                )
                self.assertIsNotNone(triggers, filename)
                self.assertRegex(triggers.group("body"), r"(?m)^  workflow_dispatch:")
                self.assertNotRegex(triggers.group("body"), r"(?m)^  (?:schedule|workflow_run):")
                self.assertIn(
                    "KNOWLEDGE_CONTROL_TRIGGERING_ACTOR: ${{ github.triggering_actor }}",
                    text,
                )

    def test_auto_adopt_workflow_passes_upstream_run_identity_for_api_verification(self):
        text = (ROOT / ".github/workflows/auto-adopt.yml").read_text(
            encoding="utf-8",
        )
        for field in (
            "workflow_run.id",
            "workflow_run.run_attempt",
            "workflow_run.workflow_id",
            "workflow_run.event",
            "workflow_run.head_sha",
            "workflow_run.repository.full_name",
        ):
            with self.subTest(field=field):
                self.assertIn("${{ github.event." + field + " }}", text)

    def test_auto_adopt_workflow_maps_upstream_event_fields_to_intended_env_vars(self):
        text = (ROOT / ".github/workflows/auto-adopt.yml").read_text(
            encoding="utf-8",
        )
        mapping = {
            "UPSTREAM_RUN_ID": "workflow_run.id",
            "UPSTREAM_RUN_ATTEMPT": "workflow_run.run_attempt",
            "UPSTREAM_WORKFLOW_ID": "workflow_run.workflow_id",
            "UPSTREAM_EVENT": "workflow_run.event",
            "UPSTREAM_HEAD_SHA": "workflow_run.head_sha",
            "UPSTREAM_REPOSITORY": "workflow_run.repository.full_name",
            "UPSTREAM_BRANCH": "workflow_run.head_branch",
            "UPSTREAM_REPO": "workflow_run.head_repository.full_name",
            "UPSTREAM_CONCLUSION": "workflow_run.conclusion",
            "KNOWLEDGE_CONTROL_UPSTREAM_WORKFLOW": "workflow_run.name",
            "KNOWLEDGE_CONTROL_UPSTREAM_REPOSITORY": "workflow_run.repository.full_name",
        }
        for variable, expression in mapping.items():
            with self.subTest(variable=variable):
                # Exactly one env line pairs this variable with this exact
                # upstream expression; no stray or duplicated mappings.
                expected_line = (
                    f"          {variable}: ${{{{ github.event.{expression} }}}}"
                )
                pattern = re.compile(
                    r"^" + re.escape(expected_line) + r"$", re.MULTILINE,
                )
                self.assertEqual(pattern.findall(text), [expected_line])

    def test_monitor_and_committed_pages_continue_while_stopped(self):
        stopped = control("stopped", "manual")
        for operation in ("monitor", "pages_publish"):
            with self.subTest(operation=operation):
                self.assertTrue(knowledge_pipeline.authorize_mutation(
                    stopped, stopped["epoch"], operation, runtime("manual"),
                ))

    def test_monitor_workflow_sets_independent_operation_context(self):
        text = (ROOT / ".github/workflows/monitor.yml").read_text(encoding="utf-8")
        self.assertIn("KNOWLEDGE_CONTROL_OPERATION: monitor", text)

    def test_initial_control_fixture_is_stopped_manual(self):
        self.assertEqual(knowledge_pipeline.validate_control(INITIAL_CONTROL_FIXTURE),
                         INITIAL_CONTROL_FIXTURE)

    def test_checked_in_control_follows_live_contract(self):
        document = json.loads(
            (ROOT / "registry/knowledge-control.json").read_text(encoding="utf-8")
        )
        validated = knowledge_pipeline.validate_control(document)
        self.assertEqual(validated, document)
        self.assertIn(
            (document["writer_authority"], document["pipeline_mode"]),
            knowledge_pipeline.CONTROL_PAIRS,
        )
        self.assertIs(type(document["epoch"]), int)
        self.assertGreaterEqual(document["epoch"], 1)

    def test_checked_in_control_rejects_invalid_values(self):
        document = json.loads(
            (ROOT / "registry/knowledge-control.json").read_text(encoding="utf-8")
        )
        for updates in (
            {"epoch": 0},
            {"epoch": "2"},
            {"writer_authority": "unknown"},
            {"pipeline_mode": "unknown"},
            {"writer_authority": "legacy", "pipeline_mode": "assisted"},
        ):
            with self.subTest(updates=updates):
                invalid = {**document, **updates}
                with self.assertRaises(ValueError):
                    knowledge_pipeline.validate_control(invalid)

    def test_pipeline_workflow_is_owner_gated_and_has_the_shared_writer_lock(self):
        text = (ROOT / ".github/workflows/knowledge-pipeline.yml").read_text(
            encoding="utf-8",
        )
        self.assertIn('cron: "47 18 * * *"', text)
        self.assertIn("KNOWLEDGE_PIPELINE_SCHEDULER", text)
        self.assertIn("scheduler_slot", text)
        for variable in ("KNOWLEDGE_CURATOR_DAILY_LIMIT", "KNOWLEDGE_CURATOR_MONTHLY_LIMIT"):
            self.assertIn(f"      {variable}: ${{{{ vars.{variable} }}}}", text)
        monitor = (ROOT / ".github/workflows/monitor.yml").read_text(encoding="utf-8")
        health = (ROOT / ".github/workflows/portal-health.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "47 17 * * *"', monitor)
        self.assertIn('cron: "23 20 * * *"', health)
        self.assertIn("workflow_run:", health)
        self.assertIn("workflow_dispatch:", monitor)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn(WRITER_GROUP, text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("vars.KNOWLEDGE_PIPELINE_MODE", text)
        self.assertIn("github.repository_owner", text)
        self.assertIn("github.triggering_actor", text)
        self.assertIn("inputs.mode", text)
        self.assertIn(
            "inputs.mode == 'autonomous' &&\n"
            "          vars.KNOWLEDGE_PIPELINE_MODE == 'autonomous' &&",
            text,
        )
        self.assertIn("name: Maintain and attest evidence", text)
        self.assertIn("name: Curate and attest decision", text)
        self.assertIn("timeout-minutes: 90", text)
        self.assertEqual(text.count("timeout-minutes: 5"), 1)
        self.assertEqual(text.count("timeout-minutes: 10"), 2)
        self.assertIn("recover-semantic", text)
        self.assertIn("name: Retire exact Owner-approved stale semantic batch", text)
        recovery_job = re.search(
            r"(?ms)^  semantic-recovery:\n(?P<body>.*?)(?=^  [a-z][a-z-]*:\n|\Z)",
            text,
        )
        self.assertIsNotNone(recovery_job)
        self.assertIn("      actions: read\n", recovery_job["body"])
        self.assertIn("name: Initialize shared runtime budget", text)
        self.assertIn("time.monotonic()+90*60", text)
        self.assertIn("actions: write", text)
        self.assertIn("issues: write", text)
        self.assertIn("contents: write", text)
        self.assertIn("pull-requests: write", text)
        self.assertIn("GH_TOKEN: ${{ github.token }}", text)
        self.assertIn(
            "KNOWLEDGE_PIPELINE_MODE: ${{ vars.KNOWLEDGE_PIPELINE_MODE }}",
            text,
        )
        self.assertIn(
            "python knowledge_github.py --stage maintenance", text,
        )
        self.assertIn(
            "python knowledge_github.py --stage curate", text,
        )

    def test_pipeline_workflow_attestation_steps_bind_receipt_kind(self):
        text = (ROOT / ".github/workflows/knowledge-pipeline.yml").read_text(
            encoding="utf-8",
        )

        def step_environment(step_name):
            step = re.search(
                rf"(?ms)^      - name: {re.escape(step_name)}\n"
                rf"(?P<body>.*?)(?=^      - name: |\Z)",
                text,
            )
            self.assertIsNotNone(step, step_name)
            env = re.search(
                r"(?m)^        env:\n(?P<values>"
                r"(?:^          [^\n]*\n)+)",
                step.group("body"),
            )
            self.assertIsNotNone(env, step_name)
            return {
                key.strip(): value.strip()
                for key, value in (
                    line.strip().split(":", 1)
                    for line in env.group("values").splitlines()
                )
            }

        self.assertEqual(
            step_environment("Maintain and attest evidence").get(
                "KNOWLEDGE_ATTESTATION_STEP",
            ),
            "Maintain and attest evidence",
        )
        self.assertEqual(
            step_environment("Curate and attest decision").get(
                "KNOWLEDGE_ATTESTATION_STEP",
            ),
            "Curate and attest decision",
        )

    def test_pages_workflow_routes_optional_build_date_to_site_builder(self):
        text = (ROOT / ".github/workflows/pages.yml").read_text(
            encoding="utf-8",
        )
        dispatch = re.search(
            r"(?ms)^  workflow_dispatch:\n(?P<body>.*?)(?=^permissions:)",
            text,
        )
        self.assertIsNotNone(dispatch)
        self.assertRegex(
            dispatch.group("body"),
            r"(?m)^    inputs:\n"
            r"      build_date:\n"
            r"        description: .+\n"
            r"        required: false\n"
            r"        type: string$",
        )

        build_step = re.search(
            r"(?ms)^      - name: Build site\n"
            r"(?P<body>.*?)(?=^      - |\Z)",
            text,
        )
        self.assertIsNotNone(build_step)
        body = build_step.group("body")
        self.assertIn(
            "PAGES_BUILD_DATE: ${{ github.event.inputs.build_date }}",
            body,
        )
        self.assertIn('build_date="${PAGES_BUILD_DATE:-$(date -u +%F)}"', body)
        self.assertIn(
            'python build_site.py --output _site --public-build --today-utc "$build_date"',
            body,
        )
        self.assertIn('test "$BUILD_DATE" = "$(date -u +%F)"', text)

    def test_pages_workflow_schedules_public_model_variable_snapshot(self):
        text = (ROOT / ".github/workflows/pages.yml").read_text(
            encoding="utf-8",
        )
        self.assertRegex(
            text,
            r'(?m)^  schedule:\n    - cron: "17 3 \* \* \*"$',
        )
        self.assertIn("  push:\n", text)
        self.assertIn("  workflow_dispatch:\n", text)
        self.assertIn("if: github.ref == 'refs/heads/master'", text)
        self.assertIn("permissions:\n  contents: read", text)
        self.assertNotIn("secrets.", text)

        build_step = re.search(
            r"(?ms)^      - name: Build site\n"
            r"(?P<body>.*?)(?=^      - |\Z)",
            text,
        )
        self.assertIsNotNone(build_step)
        mappings = re.findall(
            r"(?m)^\s+(PAGES_MODEL_[A-Z_]+): \$\{\{ vars\.([A-Z_]+) \}\}$",
            build_step.group("body"),
        )
        self.assertEqual(mappings, [
            ("PAGES_MODEL_GEMINI_CLASSIFY_MODEL", "GEMINI_CLASSIFY_MODEL"),
            ("PAGES_MODEL_GEMINI_ANALYZE_MODEL", "GEMINI_ANALYZE_MODEL"),
            ("PAGES_MODEL_GEMINI_COMPLEX_MODEL", "GEMINI_COMPLEX_MODEL"),
            ("PAGES_MODEL_GEMINI_ALTERNATE_MODEL", "GEMINI_ALTERNATE_MODEL"),
            ("PAGES_MODEL_NVIDIA_PRIMARY_MODEL", "NVIDIA_PRIMARY_MODEL"),
            ("PAGES_MODEL_NVIDIA_FALLBACK_MODEL", "NVIDIA_FALLBACK_MODEL"),
            ("PAGES_MODEL_OPENROUTER_MODEL", "OPENROUTER_MODEL"),
            ("PAGES_MODEL_GROQ_MODEL", "GROQ_MODEL"),
        ])
        self.assertIn("api/v1/model-variables.json", check_portal.ENDPOINTS)

    def test_pages_workflow_uploads_attempt_scoped_manifest(self):
        text = (ROOT / ".github/workflows/pages.yml").read_text(
            encoding="utf-8",
        )
        self.assertIn(
            "name: pages-manifest-${{ github.run_id }}-${{ github.run_attempt }}",
            text,
        )
        self.assertRegex(
            text,
            r"(?ms)- uses: actions/upload-artifact@[0-9a-f]{40} # v7\.0\.2\n"
            r"\s+with:\n"
            r"\s+name: pages-manifest-\$\{\{ github\.run_id \}\}-"
            r"\$\{\{ github\.run_attempt \}\}\n"
            r"\s+path: _site/api/v1/manifest\.json\n"
            r"\s+if-no-files-found: error\n"
            r"\s+retention-days: 7",
        )
        self.assertIn(
            "uses: actions/upload-pages-artifact@",
            text,
        )

    def test_portal_health_downloads_exact_pages_run_attempt_manifest(self):
        text = (ROOT / ".github/workflows/portal-health.yml").read_text(
            encoding="utf-8",
        )
        self.assertIn(
            "if: github.event_name != 'workflow_run' || "
            "(github.event.workflow_run.conclusion == 'success' && "
            "github.event.workflow_run.head_branch == 'master' && "
            "github.event.workflow_run.name == 'Publish knowledge portal' && "
            "github.event.workflow_run.repository.full_name == github.repository)",
            text,
        )
        self.assertRegex(
            text,
            r"(?ms)^  health:\n(?:(?!^  [a-zA-Z_-]+:).)*?"
            r"^    permissions:\n"
            r"      actions: read\n"
            r"      contents: read$",
        )
        self.assertRegex(
            text,
            r"uses: actions/download-artifact@[0-9a-f]{40} # v8\.0\.2",
        )
        self.assertIn(
            "name: pages-manifest-${{ github.event.workflow_run.id }}-"
            "${{ github.event.workflow_run.run_attempt }}",
            text,
        )
        self.assertIn(
            "run-id: ${{ github.event.workflow_run.id }}",
            text,
        )
        self.assertIn("repository: ${{ github.repository }}", text)
        self.assertIn("github-token: ${{ github.token }}", text)
        self.assertIn(
            "path: ${{ runner.temp }}/portal-manifest",
            text,
        )
        self.assertNotIn("continue-on-error: true", text)
        self.assertIn(
            "ref: ${{ github.event_name == 'workflow_run' && "
            "github.event.workflow_run.head_sha || github.sha }}",
            text,
        )
        self.assertIn(
            "if: github.event_name != 'workflow_run'",
            text,
        )
        self.assertIn("python check_portal.py --expected-manifest", text)
        self.assertIn("python check_portal.py && exit 0", text)

    def test_pipeline_pages_dispatch_permission_is_scoped_to_curate_job(self):
        text = (ROOT / ".github/workflows/knowledge-pipeline.yml").read_text(
            encoding="utf-8",
        )
        curate = text.split("  curate:", 1)[1]
        checkout = curate.split("      - uses: actions/checkout@", 1)[1].split(
            "      - uses: actions/setup-python@", 1,
        )[0]
        self.assertRegex(checkout, r"(?m)^\s+fetch-depth:\s*0$")
        self.assertIn("persist-credentials: false", checkout)
        self.assertRegex(
            curate,
            r"(?m)^    permissions:\n"
            r"      actions: write\n"
            r"      checks: read\n",
        )
        offline = text.split("  curate:", 1)[0]
        self.assertNotIn("actions: write", offline)

    def test_owner_can_dispatch_offline_pipeline_tests_without_live_mode_opt_in(self):
        text = (ROOT / ".github/workflows/knowledge-pipeline.yml").read_text(
            encoding="utf-8",
        )
        self.assertIn("  offline:", text)
        self.assertIn("inputs.mode == 'offline'", text)
        self.assertIn("name: Run offline pipeline tests", text)

    def test_registry_ci_runs_pipeline_and_cutover_contract_suites(self):
        text = (ROOT / ".github/workflows/validate.yml").read_text(
            encoding="utf-8",
        )
        self.assertIn(
            "python -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v",
            text,
        )
        self.assertIn(
            "python -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v",
            text,
        )

    def test_batch_validator_is_the_existing_pull_request_ci_workflow(self):
        workflow_path = ".github/workflows/validate.yml"
        for filename in ("knowledge_batch.py", "knowledge_github.py"):
            with self.subTest(adapter=filename):
                text = (ROOT / filename).read_text(encoding="utf-8")
                self.assertIn(workflow_path, text)

        workflow = (ROOT / workflow_path).read_text(encoding="utf-8")
        self.assertIn("  pull_request:", workflow)
        self.assertIn("  test:", workflow)
        self.assertIn("python -m unittest discover -s tests -v", workflow)
        self.assertIn("contents: read", workflow)
        self.assertNotIn("contents: write", workflow)


if __name__ == "__main__":
    unittest.main()
