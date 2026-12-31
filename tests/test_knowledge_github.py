import base64
import copy
from contextlib import redirect_stdout, redirect_stderr
from datetime import UTC, date, datetime, timedelta, timezone
import io
import unittest
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock
import zipfile
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import knowledge_github
import knowledge_batch
import knowledge_pipeline
import knowledge_curator
import knowledge_domains
import knowledge_state
import discovery
from knowledge_types import canonical, revision_digest
from test_knowledge_receipts import ReceiptEndpoint, authority as receipt_authority
from test_knowledge_receipts import candidate as receipt_candidate
from test_knowledge_receipts import decision_receipt, publish_and_attest
from knowledge_pipeline_fixtures import (
    make_candidate, make_context, make_curator_result, make_shared_context,
)


def state_blob_sha(content):
    return hashlib.sha1(
        f"blob {len(content)}\0".encode("ascii") + content,
        usedforsecurity=False,
    ).hexdigest()


class RecordingAPI:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        response = self.responses[path]
        if isinstance(response, Exception):
            raise response
        return response


def receipt_batch_plan(base):
    candidate = make_candidate()
    candidate_context = make_context(candidate)
    candidate_context.update({
        "master_sha": base,
        "policy_identity": "6" * 64,
        "workflow_blob_sha": "7" * 40,
        "control_epoch": 1,
    })
    context = dict(candidate_context)
    context["receipts"] = {
        candidate["candidate_id"]: make_curator_result(
            candidate, candidate_context,
        ),
    }
    context["candidate_contexts"] = {
        candidate["candidate_id"]: candidate_context,
    }
    plan = knowledge_batch.plan_batch([candidate], context)
    return plan


def receipt_batch_files(base):
    plan = receipt_batch_plan(base)
    return plan["batch_id"], plan["files"], plan["expected_tree"]


def publication_batch_fixture(base, merge_sha):
    batch_id, files, expected_tree = receipt_batch_files(base)
    receipt_path = f"adoptions/{batch_id}.json"
    receipt = json.loads(files[receipt_path])
    file_digests = {
        path: hashlib.sha256(content.encode("utf-8")).hexdigest()
        for path, content in files.items()
    }
    row = {
        "batch_id": batch_id,
        "status": "MERGED",
        "base": base,
        "head": "b" * 40,
        "branch": f"knowledge-batches/{batch_id}",
        "expected_tree": expected_tree,
        "file_digests": file_digests,
        "record_digests": receipt["record_digests"],
        "receipt_path": receipt_path,
        "policy_identity": receipt["policy_identity"],
        "control_epoch": receipt["control_epoch"],
        "merge_sha": merge_sha,
    }
    proof = {
        "status": "MERGED",
        "ancestor": True,
        "base": base,
        "batch_id": batch_id,
        "tree_digest": expected_tree,
        "receipt_digest": file_digests[receipt_path],
        "record_digests": receipt["record_digests"],
        "merge_sha": merge_sha,
    }
    return batch_id, row, proof


def historical_publication_artifact_fixture(owner_id):
    manifest = json.dumps({
        "schema_version": 1,
        "base_url": "https://yohi.github.io/agent-compass/",
        "registry_sha256": "9" * 64,
        "files": {"api/v1/sources.json": {"bytes": 12, "sha256": "8" * 64}},
    }).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.json", manifest)
    raw = buffer.getvalue()
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    name = "pages-manifest-91-1"
    repo = {
        "id": 17, "full_name": knowledge_github.REPOSITORY,
        "owner": {"id": owner_id, "login": "yohi", "type": "User"},
    }
    health_path = ".github/workflows/portal-health.yml"
    artifact = {
        "id": 93, "name": name, "size_in_bytes": len(raw),
        "digest": digest, "expired": False,
        "expires_at": "2026-12-20T13:11:14Z",
        "workflow_run": {
            "id": 91, "head_sha": "c" * 40, "head_branch": "master",
            "repository_id": 17, "head_repository_id": 17,
        },
    }
    return manifest, raw, digest, name, repo, health_path, artifact


def historical_publication_api_responses(
    prefix, repo, artifact, health_path, merge_sha, health,
):
    return {
        prefix: repo,
        f"{prefix}/actions/runs/91/artifacts?per_page=100": {
            "total_count": 1, "artifacts": [artifact],
        },
        f"{prefix}/actions/workflows/pages.yml": {
            "id": 50, "path": ".github/workflows/pages.yml",
        },
        f"{prefix}/actions/workflows/portal-health.yml": {
            "id": 51, "path": health_path,
        },
        f"{prefix}/actions/workflows/51/runs?branch=master&head_sha={merge_sha}"
        "&event=workflow_run&per_page=100": {
            "total_count": 1, "workflow_runs": [health],
        },
    }


def add_matching_publication_blobs(responses, prefix, merge_sha, master, health_path):
    for path in (".github/workflows/pages.yml", health_path, "check_portal.py"):
        for ref in (merge_sha, master):
            responses[f"{prefix}/contents/{path}?ref={ref}"] = {
                "type": "file", "path": path, "sha": "e" * 40,
            }


def _dispatch_pages_fixture(dispatch_response):
    base, merge_sha = "a" * 40, "c" * 40
    batch_id, row, proof = publication_batch_fixture(base, merge_sha)
    row["publication_dispatch"] = {
        "merge_sha": merge_sha,
        "manifest_sha256": "e" * 64,
        "build_date": "2026-12-05",
        "attempt": 1,
        "run_id": None,
    }
    workflow_id = 44
    dispatch_path = (
        f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/dispatches"
    )
    api = RecordingAPI({
        "repos/yohi/agent-compass/actions/workflows/pages.yml": {
            "id": workflow_id,
            "path": ".github/workflows/pages.yml",
        },
        f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
        f"?ref={merge_sha}": {
            "type": "file",
            "path": ".github/workflows/pages.yml",
            "sha": "d" * 40,
        },
        f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/runs"
        f"?branch=master&head_sha={merge_sha}&per_page=100&page=1"
        "&event=workflow_dispatch": {
            "total_count": 0,
            "workflow_runs": [],
        },
        dispatch_path: dispatch_response,
    })
    endpoint = knowledge_github.GitHubPipelineEndpoint(api=api, env={})
    endpoint.store = mock.Mock()
    endpoint.store.load.return_value = ("f" * 40, {
        "batches": {batch_id: row},
    })
    endpoint.canonical_merge = mock.Mock(return_value=proof)
    endpoint.expected_publication_manifest = mock.Mock(
        return_value="e" * 64,
    )
    endpoint.current_control_epoch = mock.Mock(return_value=1)
    endpoint.current_ref = mock.Mock(return_value=merge_sha)
    endpoint._pages_run_status = mock.Mock(return_value={
        "status": "NOT_FOUND",
    })
    return endpoint, api, batch_id, dispatch_path, workflow_id, row, merge_sha


class GitHubPipelineEndpointTests(unittest.TestCase):
    def test_scheduler_duplicate_history_is_fail_closed_and_ignores_owner_path(self):
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}),
            env={"KNOWLEDGE_PIPELINE_WORKFLOW_ID": "501"},
        )
        slot = "circleci-20261224-1847z"
        endpoint._request = lambda *_args: {
            "total_count": 2,
            "workflow_runs": [
                {"id": 88, "display_title": f"Knowledge pipeline [{slot}]"},
                {"id": 89, "display_title": f"Knowledge pipeline [{slot}]"},
            ],
        }

        self.assertTrue(endpoint._scheduler_slot_has_prior_run(slot, 89))
        endpoint._request = lambda *_args: {"total_count": 1, "workflow_runs": []}
        self.assertIsNone(endpoint._scheduler_slot_has_prior_run(slot, 89))

    def test_scheduler_duplicate_history_rejects_changing_pagination_totals(self):
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}),
            env={"KNOWLEDGE_PIPELINE_WORKFLOW_ID": "501"},
        )
        slot = "circleci-20261224-1847z"
        responses = iter((
            {"total_count": 101, "workflow_runs": [
                {"id": index + 1, "display_title": "Other run"} for index in range(100)
            ]},
            {"total_count": 102, "workflow_runs": [
                {"id": 101, "display_title": "Other run"},
            ]},
        ))
        endpoint._request = lambda *_args: next(responses)

        self.assertIsNone(endpoint._scheduler_slot_has_prior_run(slot, 999))

    def test_scheduler_duplicate_history_stops_on_empty_page(self):
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}),
            env={"KNOWLEDGE_PIPELINE_WORKFLOW_ID": "501"},
        )
        slot = "circleci-20261224-1847z"
        responses = iter((
            {
                "total_count": 1200,
                "workflow_runs": [
                    {"id": index + 1, "display_title": "Other run"}
                    for index in range(100)
                ],
            },
            {"total_count": 1200, "workflow_runs": []},
        ))
        requests = []

        def request(method, path):
            requests.append((method, path))
            return next(responses)

        endpoint._request = request

        self.assertIsNone(endpoint._scheduler_slot_has_prior_run(slot, 999))
        self.assertEqual(len(requests), 2)

    def test_scheduler_duplicate_history_includes_pre_slot_runs_and_current_run(self):
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}),
            env={"KNOWLEDGE_PIPELINE_WORKFLOW_ID": "501"},
        )
        slot = "circleci-20261224-1847z"
        requests = []
        endpoint._request = lambda _method, path: (
            requests.append(path) or {
                "total_count": 2,
                "workflow_runs": [
                    {
                        "id": 88,
                        "display_title": f"Knowledge pipeline [{slot}]",
                        "created_at": "2026-12-24T18:46:59Z",
                    },
                    {
                        "id": 89,
                        "display_title": f"Knowledge pipeline [{slot}]",
                        "created_at": "2026-12-24T18:50:00Z",
                    },
                ],
            }
        )

        self.assertTrue(endpoint._scheduler_slot_has_prior_run(slot, 89))
        self.assertEqual(len(requests), 1)
        query = parse_qs(urlsplit(requests[0]).query)
        self.assertEqual(
            query["created"],
            ["2026-12-23T00:00:00Z..2026-12-25T00:00:00Z"],
        )

    def test_scheduler_duplicate_history_fails_closed_when_current_run_is_missing(self):
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}),
            env={"KNOWLEDGE_PIPELINE_WORKFLOW_ID": "501"},
        )
        slot = "circleci-20261224-1847z"
        endpoint._request = lambda *_args: {
            "total_count": 0,
            "workflow_runs": [],
        }

        self.assertIsNone(endpoint._scheduler_slot_has_prior_run(slot, 89))

    def test_first_scheduler_slot_proceeds_without_blocking_manual_runtime(self):
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}),
            env={"KNOWLEDGE_PIPELINE_WORKFLOW_ID": "501"},
        )
        slot = "circleci-20261224-1847z"
        endpoint._request = lambda *_args: {
            "total_count": 1,
            "workflow_runs": [{
                "id": 89,
                "display_title": f"Knowledge pipeline [{slot}]",
            }],
        }

        self.assertIs(
            endpoint._scheduler_slot_has_prior_run(slot, 89), False,
        )

    def test_circleci_scheduler_runtime_hands_off_initial_admission_to_curate(self):
        slot = "circleci-20261224-1847z"
        slot_validator = knowledge_pipeline.scheduler_slot_is_current

        def make_endpoint(stage, *, attempt=1, admission=None, prior_run=False,
                          github_env=None):
            env = {
                "GITHUB_REPOSITORY": "yohi/agent-compass",
                "GITHUB_REF": "refs/heads/master",
                "GITHUB_SHA": "a" * 40,
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_RUN_ID": "101",
                "GITHUB_RUN_ATTEMPT": str(attempt),
                "GITHUB_ACTOR": "agent-compass-scheduler[bot]",
                "KNOWLEDGE_PIPELINE_SCHEDULER": "circleci",
                "KNOWLEDGE_PIPELINE_MODE": "autonomous",
                "KNOWLEDGE_PIPELINE_SCHEDULER_SLOT": slot,
                "KNOWLEDGE_PIPELINE_WORKFLOW_ID": "44",
            }
            if admission is not None:
                env["KNOWLEDGE_PIPELINE_SCHEDULER_ADMISSION"] = admission
            if github_env is not None:
                env["GITHUB_ENV"] = str(github_env)
            endpoint = knowledge_github.GitHubPipelineEndpoint(
                api=RecordingAPI({}), env=env,
            )
            endpoint.stage = stage
            endpoint._local_head = mock.Mock(return_value="a" * 40)
            endpoint._git_output = mock.Mock(return_value="")
            endpoint._git_blob = mock.Mock(return_value="c" * 40)
            endpoint.get_run = mock.Mock(return_value={
                "workflow_id": 44,
                "path": ".github/workflows/knowledge-pipeline.yml",
                "head_branch": "master",
                "head_sha": "a" * 40,
                "event": "workflow_dispatch",
                "run_attempt": attempt,
                "status": "in_progress",
                "created_at": "2026-12-24T18:48:25Z",
                "repository": {"full_name": "yohi/agent-compass"},
                "head_repository": {"full_name": "yohi/agent-compass"},
                "actor": {"login": "agent-compass-scheduler[bot]"},
                "triggering_actor": {"login": "agent-compass-scheduler[bot]"},
            })
            endpoint.get_attempt_jobs = mock.Mock(return_value={
                "jobs": [{
                    "id": 303, "name": "curate", "status": "in_progress",
                }],
                "total_count": 1,
            })
            endpoint._scheduler_slot_has_prior_run = mock.Mock(
                return_value=prior_run,
            )
            return endpoint

        control = {
            "master_sha": "a" * 40,
            "epoch": 3,
            "writer_authority": "pipeline",
            "pipeline_mode": "autonomous",
        }
        with tempfile.TemporaryDirectory() as directory:
            github_env = Path(directory) / "github_env"
            maintenance = make_endpoint(
                "maintenance", github_env=github_env,
            )
            with (
                mock.patch.object(
                    knowledge_github.knowledge_pipeline,
                    "load_live_control", return_value=control,
                ),
                mock.patch.object(
                    knowledge_github.knowledge_pipeline,
                    "scheduler_slot_is_current",
                    side_effect=lambda candidate_slot, run_created_at, _now: (
                        slot_validator(
                            candidate_slot, run_created_at,
                            datetime(2026, 12, 24, 23, 39, 57, tzinfo=UTC),
                        )
                    ),
                ) as slot_admission,
            ):
                maintenance_runtime = maintenance.runtime_context(
                    scheduler_stage="maintenance",
                )
                maintenance.persist_scheduler_slot_admission(
                    maintenance_runtime,
                )
                pipeline_runtime = knowledge_pipeline._runtime(
                    maintenance, {}, "autonomous",
                )
            self.assertIs(
                maintenance_runtime.get("scheduler_slot_valid"), True,
            )
            self.assertIs(
                pipeline_runtime.get("scheduler_slot_valid"), True,
            )
            slot_admission.assert_any_call(
                slot, "2026-12-24T18:48:25Z", mock.ANY,
            )
            maintenance._scheduler_slot_has_prior_run.assert_has_calls([
                mock.call(slot, 101),
                mock.call(slot, 101),
            ])
            self.assertEqual(
                github_env.read_text(encoding="utf-8"),
                "KNOWLEDGE_PIPELINE_SCHEDULER_ADMISSION=circleci-20261224-1847z|101|1\n",
            )

        with tempfile.TemporaryDirectory() as directory:
            github_env = Path(directory) / "github_env"
            delayed = make_endpoint(
                "maintenance", github_env=github_env,
            )
            timeline = []
            delayed.get_attempt_jobs.side_effect = lambda *_args: (
                timeline.append("jobs"),
                {
                    "jobs": [{
                        "id": 303, "name": "curate", "status": "in_progress",
                    }],
                    "total_count": 1,
                },
            )[1]
            delayed._scheduler_slot_has_prior_run.side_effect = (
                lambda *_args: (timeline.append("history"), False)[1]
            )

            class FakeClock:
                UTC = UTC

            clock_times = iter((
                datetime(2026, 12, 25, 18, 46, 59, tzinfo=UTC),
                datetime(2026, 12, 25, 18, 47, 0, tzinfo=UTC),
            ))
            FakeClock.now = mock.Mock(
                side_effect=lambda *_args, **_kwargs: (
                    timeline.append("clock"), next(clock_times),
                )[1],
            )
            with (
                mock.patch.object(
                    knowledge_github.knowledge_pipeline,
                    "load_live_control", return_value=control,
                ),
                mock.patch.object(knowledge_github, "datetime", FakeClock),
            ):
                delayed_runtime = delayed.runtime_context(
                    scheduler_stage="maintenance",
                )

            self.assertEqual(delayed_runtime, {})
            self.assertEqual(FakeClock.now.call_count, 2)
            self.assertEqual(timeline, ["clock", "jobs", "history", "clock"])
            delayed.get_attempt_jobs.assert_called_once_with(101, 1)
            delayed._scheduler_slot_has_prior_run.assert_called_once_with(
                slot, 101,
            )
            self.assertFalse(github_env.exists())

        curate = make_endpoint(
            "curate", admission=f"{slot}|101|1",
        )
        with (
            mock.patch.object(
                knowledge_github.knowledge_pipeline,
                "load_live_control", return_value=control,
            ),
            mock.patch.object(
                knowledge_github.knowledge_pipeline,
                "scheduler_slot_is_current", return_value=False,
            ),
        ):
            curate_runtime = curate.runtime_context(scheduler_stage="curate")
            pipeline_runtime = knowledge_pipeline._runtime(
                curate, {}, "autonomous",
            )

        self.assertIs(curate_runtime.get("scheduler_slot_valid"), True)
        self.assertIs(pipeline_runtime.get("scheduler_slot_valid"), True)
        self.assertFalse(curate._scheduler_slot_has_prior_run.called)

    def test_circleci_scheduler_runtime_rejects_unadmitted_curate_and_invalid_entries(self):
        slot = "circleci-20261224-1847z"
        slot_validator = knowledge_pipeline.scheduler_slot_is_current
        control = {
            "master_sha": "a" * 40,
            "epoch": 3,
            "writer_authority": "pipeline",
            "pipeline_mode": "autonomous",
        }

        def runtime_for(stage, *, attempt=1, admission=None, now_valid=False,
                        prior_run=False, scheduler_source="circleci",
                        triggering_actor="agent-compass-scheduler[bot]",
                        created_at="2026-12-24T18:48:25Z"):
            env = {
                "GITHUB_REPOSITORY": "yohi/agent-compass",
                "GITHUB_REF": "refs/heads/master",
                "GITHUB_SHA": "a" * 40,
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_RUN_ID": "101",
                "GITHUB_RUN_ATTEMPT": str(attempt),
                "GITHUB_ACTOR": "agent-compass-scheduler[bot]",
                "KNOWLEDGE_PIPELINE_SCHEDULER": scheduler_source,
                "KNOWLEDGE_PIPELINE_MODE": "autonomous",
                "KNOWLEDGE_PIPELINE_SCHEDULER_SLOT": slot,
                "KNOWLEDGE_PIPELINE_WORKFLOW_ID": "44",
            }
            if admission is not None:
                env["KNOWLEDGE_PIPELINE_SCHEDULER_ADMISSION"] = admission
            endpoint = knowledge_github.GitHubPipelineEndpoint(
                api=RecordingAPI({}), env=env,
            )
            endpoint._local_head = mock.Mock(return_value="a" * 40)
            endpoint._git_output = mock.Mock(return_value="")
            endpoint._git_blob = mock.Mock(return_value="c" * 40)
            endpoint.get_run = mock.Mock(return_value={
                "workflow_id": 44,
                "path": ".github/workflows/knowledge-pipeline.yml",
                "head_branch": "master",
                "head_sha": "a" * 40,
                "event": "workflow_dispatch",
                "run_attempt": attempt,
                "status": "in_progress",
                "created_at": created_at,
                "repository": {"full_name": "yohi/agent-compass"},
                "head_repository": {"full_name": "yohi/agent-compass"},
                "actor": {"login": "agent-compass-scheduler[bot]"},
                "triggering_actor": {"login": triggering_actor},
            })
            endpoint.get_attempt_jobs = mock.Mock(return_value={
                "jobs": [{
                    "id": 303, "name": "curate", "status": "in_progress",
                }],
                "total_count": 1,
            })
            endpoint._scheduler_slot_has_prior_run = mock.Mock(
                return_value=prior_run,
            )
            with (
                mock.patch.object(
                    knowledge_github.knowledge_pipeline,
                    "load_live_control", return_value=control,
                ),
                mock.patch.object(
                    knowledge_github.knowledge_pipeline,
                    "scheduler_slot_is_current",
                    side_effect=lambda candidate_slot, run_created_at, _now: (
                        now_valid
                        and slot_validator(
                            candidate_slot, run_created_at,
                            datetime(2026, 12, 24, 23, 39, 57, tzinfo=UTC),
                        )
                    ),
                ),
            ):
                runtime = endpoint.runtime_context(scheduler_stage=stage)
            return endpoint, runtime

        cases = (
            ("curate_without_handoff", "curate", 1, None, True, False),
            ("curate_mismatched_handoff", "curate", 1, f"{slot}|101|2", True, False),
            ("curate_malformed_handoff", "curate", 1, "malformed", True, False),
            ("maintenance_outside_window", "maintenance", 1, None, False, False),
            ("maintenance_missing_created_at", "maintenance", 1, None, True, False,
             None),
            ("maintenance_rerun", "maintenance", 2, None, True, False),
            ("maintenance_duplicate_slot", "maintenance", 1, None, True, True),
        )
        for case in cases:
            name, stage, attempt, admission, now_valid, prior_run = case[:6]
            created_at = case[6] if len(case) > 6 else "2026-12-24T18:48:25Z"
            with self.subTest(name=name):
                endpoint, runtime = runtime_for(
                    stage, attempt=attempt, admission=admission,
                    now_valid=now_valid, prior_run=prior_run,
                    created_at=created_at,
                )
                self.assertEqual(runtime, {})
                if stage == "maintenance" and (
                    not now_valid or attempt != 1 or prior_run
                ):
                    if prior_run:
                        endpoint._scheduler_slot_has_prior_run.assert_called_once_with(
                            slot, 101,
                        )
                    else:
                        endpoint._scheduler_slot_has_prior_run.assert_not_called()

        for name, scheduler_source, triggering_actor in (
            ("wrong_source", "github", "agent-compass-scheduler[bot]"),
            ("wrong_triggering_actor", "circleci", "yohi"),
        ):
            with self.subTest(name=name):
                _endpoint, runtime = runtime_for(
                    "maintenance", now_valid=True,
                    scheduler_source=scheduler_source,
                    triggering_actor=triggering_actor,
                )
                self.assertEqual(runtime, {})

    def test_candidate_cap_selects_dependency_closed_components_and_keeps_unrelated_work(self):
        parent = make_candidate(candidate_id="b" * 64)
        child = make_candidate(
            candidate_id="a" * 64, dependencies=[parent["candidate_id"]],
        )
        unrelated = make_candidate(candidate_id="c" * 64)

        selected = knowledge_github.GitHubPipelineEndpoint \
            ._select_dependency_closed_candidates(
                [child, unrelated, parent], limit=2,
            )

        self.assertEqual(
            [item["candidate_id"] for item in selected],
            [parent["candidate_id"], child["candidate_id"]],
        )

    def test_candidate_selection_rejects_missing_or_cyclic_dependencies(self):
        missing = make_candidate(
            candidate_id="a" * 64, dependencies=["b" * 64],
        )
        unrelated = make_candidate(candidate_id="c" * 64)
        first = make_candidate(candidate_id="d" * 64, dependencies=["e" * 64])
        second = make_candidate(candidate_id="e" * 64, dependencies=["d" * 64])

        selected = knowledge_github.GitHubPipelineEndpoint \
            ._select_dependency_closed_candidates(
                [missing, unrelated, first, second], limit=25,
            )

        self.assertEqual(
            [item["candidate_id"] for item in selected],
            [unrelated["candidate_id"]],
        )

    def test_registration_resume_groups_rotate_within_and_across_classes(self):
        saved = [
            make_candidate(candidate_id=ident * 64, kind="SOURCE_REGISTER")
            for ident in ("a", "b", "c", "d")
        ]
        priorities = [(0, item) for item in saved[:2]] + [
            (2, item) for item in saved[2:]
        ]
        selected = []
        for day in range(5, 9):
            result = knowledge_github.GitHubPipelineEndpoint \
                ._select_dependency_closed_candidates(
                    saved, limit=1, today=f"2026-01-{day:02d}",
                    resume_candidates=priorities,
                )
            selected.append(result[0]["candidate_id"])

        self.assertEqual(set(selected), {item["candidate_id"] for item in saved})
        same_day = knowledge_github.GitHubPipelineEndpoint \
            ._select_dependency_closed_candidates(
                saved, limit=1, today="2026-01-05",
                resume_candidates=priorities,
            )
        self.assertEqual(same_day[0]["candidate_id"], selected[0])

    def test_registration_resume_rotation_has_mixed_radix_period(self):
        saved_by_class = {
            0: [
                make_candidate(candidate_id=f"{number:064x}", kind="SOURCE_REGISTER")
                for number in range(1, 3)
            ],
            1: [
                make_candidate(candidate_id=f"{number:064x}", kind="MODEL_REGISTER")
                for number in range(3, 6)
            ],
            2: [
                make_candidate(candidate_id=f"{number:064x}", kind="MODEL_LIFECYCLE_UPDATE")
                for number in range(6, 10)
            ],
        }
        candidates = [
            candidate
            for group in saved_by_class.values()
            for candidate in group
        ]
        priorities = [
            (priority, candidate)
            for priority, group in saved_by_class.items()
            for candidate in group
        ]

        def first_id(day):
            return knowledge_github.GitHubPipelineEndpoint \
                ._select_dependency_closed_candidates(
                    candidates, limit=1, today=day.isoformat(),
                    resume_candidates=priorities,
                )[0]["candidate_id"]

        first_day = date(2026, 1, 1)
        first_ids = [
            first_id(first_day + timedelta(days=offset))
            for offset in range(12)
        ]
        self.assertEqual(set(first_ids), {
            candidate["candidate_id"] for candidate in candidates
        })
        cycle = [
            first_id(first_day + timedelta(days=offset))
            for offset in range(72)
        ]
        self.assertEqual(cycle[:36], cycle[36:])

    def test_receipt_search_continues_after_full_page_without_marker(self):
        issue = 77
        page_size = knowledge_state.MAX_RECEIPT_LOOKUP
        issue_url = f"https://api.github.com/repos/yohi/agent-compass/issues/{issue}"
        first = [{"issue_url": issue_url, "body": "ordinary comment"}] * page_size
        receipt = {"issue_url": issue_url, "body": knowledge_state.RECEIPT_MARKER}
        api = RecordingAPI({
            f"repos/yohi/agent-compass/issues/{issue}/comments?per_page={page_size}&page=1": first,
            f"repos/yohi/agent-compass/issues/{issue}/comments?per_page={page_size}&page=2": [receipt],
        })
        endpoint = knowledge_github.GitHubPipelineEndpoint(api=api, env={})
        comments = list(knowledge_state._iter_receipt_comments(endpoint, issue))
        self.assertIn(receipt, comments)

    def test_committed_workflow_blob_sha_returns_committed_file_blob(self):
        master = "a" * 40
        path = ".github/workflows/knowledge-pipeline.yml"
        url = f"repos/yohi/agent-compass/contents/{path}?ref={master}"
        api = RecordingAPI({
            url: {"type": "file", "path": path, "sha": "b" * 40, "size": 64},
        })
        endpoint = knowledge_github.GitHubPipelineEndpoint(api=api, env={})
        self.assertEqual(
            endpoint.committed_workflow_blob_sha(master, path), "b" * 40,
        )
        self.assertEqual(api.calls, [("GET", url, None)])

    def test_committed_workflow_binding_cache_is_exact_and_never_caches_failure(self):
        path = ".github/workflows/knowledge-pipeline.yml"
        prefix = f"repos/yohi/agent-compass/contents/{path}?ref="
        old, newer = "a" * 40, "c" * 40
        api = RecordingAPI({
            prefix + old: {"type": "file", "path": path, "sha": "b" * 40},
            prefix + newer: knowledge_github.GitHubAPIError(503),
        })
        endpoint = self.require_endpoint()(api=api, env={})
        for _ in range(10):
            self.assertEqual(endpoint.committed_workflow_blob_sha(old, path), "b" * 40)
        self.assertEqual(len(api.calls), 1)  # old call graph: ten reads
        with self.assertRaisesRegex(ValueError, "workflow_blob_unavailable"):
            endpoint.committed_workflow_blob_sha(newer, path)
        api.responses[prefix + newer] = {"type": "file", "path": path, "sha": "d" * 40}
        self.assertEqual(endpoint.committed_workflow_blob_sha(newer, path), "d" * 40)
        self.assertEqual(len(api.calls), 3)

    def test_historical_maintenance_binding_reads_control_policy_and_workflow_from_commit(self):
        master = "a" * 40
        blobs = {
            path: hashlib.sha1(path.encode("utf-8")).hexdigest()
            for path in set(knowledge_github._POLICY_PATHS)
        }
        blobs["registry/knowledge-control.json"] = "f" * 40
        control = json.dumps({
            "schema_version": 1,
            "epoch": 2,
            "writer_authority": "pipeline",
            "pipeline_mode": "autonomous",
        }, separators=(",", ":")).encode("utf-8")
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}), env={},
        )
        endpoint._git_tree_entries = mock.Mock(return_value={
            path: ("100644", "blob", sha) for path, sha in blobs.items()
        })
        endpoint._git_blob_bytes = mock.Mock(return_value=control)

        binding = endpoint.committed_maintenance_issuer_binding(master)

        self.assertEqual(binding, {
            "control_epoch": 2,
            "writer_authority": "pipeline",
            "pipeline_mode": "autonomous",
            "workflow_blob_sha": blobs[
                ".github/workflows/knowledge-pipeline.yml"
            ],
            "policy_identity": hashlib.sha256(canonical(blobs)).hexdigest(),
        })
        endpoint._git_tree_entries.assert_called_once_with(master)
        endpoint._git_blob_bytes.assert_called_once_with("f" * 40)

    def test_historical_maintenance_binding_rejects_duplicate_control_fields(self):
        master = "a" * 40
        blobs = {
            path: hashlib.sha1(path.encode("utf-8")).hexdigest()
            for path in set(knowledge_github._POLICY_PATHS)
        }
        blobs["registry/knowledge-control.json"] = "f" * 40
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}), env={},
        )
        endpoint._git_tree_entries = mock.Mock(return_value={
            path: ("100644", "blob", sha) for path, sha in blobs.items()
        })
        endpoint._git_blob_bytes = mock.Mock(return_value=(
            b'{"schema_version":1,"epoch":2,"epoch":4,'
            b'"writer_authority":"pipeline","pipeline_mode":"autonomous"}'
        ))

        with self.assertRaisesRegex(ValueError, "historical_issuer_unavailable"):
            endpoint.committed_maintenance_issuer_binding(master)

    def test_receipt_metrics_distinguish_list_detail_and_write(self):
        endpoint = self.require_endpoint()(env={}, api=lambda *_: {})
        prefix = "repos/yohi/agent-compass/issues/"
        endpoint._request("GET", prefix + "27/comments?per_page=100&page=1")
        endpoint._request("GET", prefix + "comments/99")
        endpoint._request("POST", prefix + "27/comments", {"body": "secret"})
        metrics = endpoint.api_metrics()
        self.assertEqual(metrics["attempted"], 3)
        self.assertEqual(set(metrics["categories"]), {
            "receipt_comment_list_GET", "receipt_comment_detail_GET", "receipt_comment_POST",
        })
        self.assertNotIn("secret", json.dumps(metrics))

    def test_permanent_rate_limit_diagnostic_is_manual_owner_master_only(self):
        workflow = (Path(knowledge_github.__file__).resolve().parent /
                    ".github/workflows/github-api-rate-limit.yml").read_text(encoding="utf-8")
        self.assertIn("on:\n  workflow_dispatch:\n\npermissions:\n  contents: read\n", workflow)
        for guard in ("github.repository == 'yohi/agent-compass'",
                      "github.ref == 'refs/heads/master'",
                      "github.event_name == 'workflow_dispatch'",
                      "github.actor == github.repository_owner",
                      "github.triggering_actor == github.repository_owner"):
            self.assertIn(guard, workflow)
        self.assertNotIn("push:", workflow)
        self.assertNotIn("schedule:", workflow)
        self.assertNotIn("actions/checkout", workflow)
        self.assertEqual(workflow.count("gh api --method GET /rate_limit"), 1)

    def test_committed_workflow_blob_sha_fails_closed_for_wrong_shape_and_api_errors(self):
        master = "a" * 40
        path = ".github/workflows/knowledge-pipeline.yml"
        url = f"repos/yohi/agent-compass/contents/{path}?ref={master}"
        for broken in (
            {"type": "directory", "path": path, "sha": "b" * 40},
            {"type": "file", "path": "other/workflow.yml", "sha": "b" * 40},
            {"type": "file", "path": path, "sha": "short"},
            knowledge_github.GitHubAPIError(404),
        ):
            with self.subTest(response=type(broken).__name__):
                endpoint = knowledge_github.GitHubPipelineEndpoint(
                    api=RecordingAPI({url: broken}), env={},
                )
                with self.assertRaises(ValueError) as caught:
                    endpoint.committed_workflow_blob_sha(master, path)
                self.assertEqual(str(caught.exception), "workflow_blob_unavailable")

    def require_endpoint(self):
        self.assertIsNotNone(
            knowledge_github,
            "the production GitHub pipeline adapter must be available",
        )
        return knowledge_github.GitHubPipelineEndpoint

    def test_required_commit_status_uses_combined_response_sha(self):
        head = "a" * 40
        api = RecordingAPI({
            f"repos/yohi/agent-compass/commits/{head}/check-runs?per_page=100&page=1": {
                "total_count": 0, "check_runs": [],
            },
            f"repos/yohi/agent-compass/commits/{head}/status": {
                "sha": head, "total_count": 1,
                "statuses": [{"context": "external", "state": "success"}],
            },
        })
        endpoint = self.require_endpoint()(api=api, env={})
        result = endpoint._required_check_results(head, {
            "required_status_checks": {"contexts": ["external"], "checks": []},
        })
        self.assertEqual(result["runs"]["external"], {
            "head_sha": head, "conclusion": "success",
        })

    def test_effective_branch_rules_merge_all_required_checks(self):
        url = "repos/yohi/agent-compass/rules/branches/master?per_page=100&page=1"
        def rule(kind, ident, **parameters):
            return {"type": kind, "ruleset_id": ident, "ruleset_source_type": "Repository",
                    "ruleset_source": "yohi/agent-compass", "parameters": parameters}
        def required(ident, *checks):
            return rule("required_status_checks", ident,
                        required_status_checks=list(checks), strict_required_status_checks_policy=True)

        pr = rule("pull_request", 1)
        trusted = required(1, {"context": "test", "integration_id": 15368})
        additional = required(2, {"context": "external"}, {"context": "lint", "integration_id": 42})
        api = RecordingAPI({url: [pr, trusted, additional]})
        endpoint = self.require_endpoint()(api=api, env={})
        self.assertEqual(endpoint._effective_required_checks(), {"required_status_checks": {
            "contexts": [], "checks": [
                {"context": "external", "app_id": None},
                {"context": "lint", "app_id": 42},
                {"context": "test", "app_id": 15368},
            ],
        }})
        self.assertEqual(api.calls, [("GET", url, None)])
        for broken in (
            [], [pr], [trusted], {"rules": [pr, trusted]},
            [pr, required(1, {"context": "test"})],
            [pr, required(1, {"context": "test", "integration_id": 42})],
            [pr, trusted, required(2, {"context": "test", "integration_id": 42})],
            [pr, trusted, required(2, {"context": "test"})],
            [pr, trusted, trusted],
            [pr, trusted, required(2, {"context": "lint", "integration_id": True})],
            [pr, {**trusted, "parameters": {}}],
            [pr, trusted, {"type": "required_status_checks"}],
            knowledge_github.GitHubAPIError(403),
        ):
            with self.subTest(response=broken):
                api.responses[url] = broken
                with self.assertRaises((ValueError, knowledge_github.GitHubAPIError)):
                    endpoint._effective_required_checks()

    def test_effective_branch_rules_pagination_and_incomplete_reads(self):
        prefix = "repos/yohi/agent-compass/rules/branches/master?per_page=100&page="
        def rule(kind, ident):
            return {"type": kind, "ruleset_id": ident, "ruleset_source_type": "Repository",
                    "ruleset_source": "yohi/agent-compass"}
        first = [rule("pull_request", 1)] + [rule("deletion", n) for n in range(2, 101)]
        last = {**rule("required_status_checks", 1), "parameters": {
            "strict_required_status_checks_policy": True,
            "required_status_checks": [{"context": "test", "integration_id": 15368}],
        }}
        api = RecordingAPI({prefix + "1": first, prefix + "2": [last]})
        endpoint = self.require_endpoint()(api=api, env={})
        self.assertEqual(endpoint._effective_required_checks()["required_status_checks"]["checks"],
                         [{"context": "test", "app_id": 15368}])
        self.assertEqual([call[1] for call in api.calls], [prefix + "1", prefix + "2"])
        api.responses[prefix + "2"] = first
        with self.assertRaisesRegex(ValueError, "github_branch_rules_duplicate"):
            endpoint._effective_required_checks()
        api.responses[prefix + "2"] = knowledge_github.GitHubAPIError(503)
        with self.assertRaises(knowledge_github.GitHubAPIError):
            endpoint._effective_required_checks()

    def test_bound_required_check_rejects_wrong_app_and_head(self):
        head = "a" * 40
        check_url = f"repos/yohi/agent-compass/commits/{head}/check-runs?per_page=100&page=1"
        status_url = f"repos/yohi/agent-compass/commits/{head}/status"
        check = {"name": "test", "head_sha": head, "status": "completed",
                 "conclusion": "success", "app": {"id": 15368}}
        api = RecordingAPI({check_url: {"total_count": 1, "check_runs": [check]},
                            status_url: {"sha": head, "total_count": 1,
                                         "statuses": [{"context": "test", "state": "success"}]}})
        endpoint = self.require_endpoint()(api=api, env={})
        protection = {"required_status_checks": {"contexts": [],
                      "checks": [{"context": "test", "app_id": 15368}]}}
        self.assertEqual(endpoint._required_check_results(head, protection)["runs"]["test"]["conclusion"],
                         "success")
        for altered in ({**check, "app": {"id": 42}}, {**check, "head_sha": "b" * 40}):
            api.responses[check_url] = {"total_count": 1, "check_runs": [altered]}
            with self.assertRaisesRegex(ValueError, "github_required_check_missing"):
                endpoint._required_check_results(head, protection)

    def test_pull_run_requires_matching_pull_number(self):
        head, base, branch = "a" * 40, "b" * 40, "knowledge-batches/test"
        pull = {"number": 71, "head": {"ref": branch, "sha": head},
                "base": {"ref": "master", "sha": base}}
        run = {
            "workflow_id": 123, "path": ".github/workflows/validate.yml",
            "event": "pull_request", "head_branch": branch, "head_sha": head,
            "status": "completed", "conclusion": "success",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
            "pull_requests": [{"number": 72, "head": pull["head"],
                               "base": pull["base"]}],
        }
        self.assertFalse(self.require_endpoint()._pull_run_matches(
            run, pull, 123, branch, head,
        ))

    def _existing_batch_fixture(
        self, existing_tree_sha=None, parents=None, *,
        pull_number=72, existing_ref_error=False, create_batch=False,
    ):
        endpoint_type = self.require_endpoint()
        base = "a" * 40
        batch_id = "c" * 64
        branch = f"knowledge-batches/{batch_id}"
        tree_sha, commit_sha = "d" * 40, "e" * 40
        files = {
            "registry/sources.json": "[]\n",
            f"adoptions/{batch_id}.json": "{}\n",
        }
        file_digests = {
            path: hashlib.sha256(value.encode("utf-8")).hexdigest()
            for path, value in files.items()
        }
        expected_tree = hashlib.sha256(canonical({
            "base": base,
            "files": file_digests,
        })).hexdigest()
        if existing_tree_sha is None:
            existing_tree_sha = tree_sha
        if parents is None:
            parents = [{"sha": base}]
        api = RecordingAPI({
            "repos/yohi/agent-compass/git/ref/heads/master": {
                "ref": "refs/heads/master",
                "object": {"type": "commit", "sha": base},
            },
            "repos/yohi/agent-compass/git/ref/heads/" + branch: (
                knowledge_github.GitHubAPIError(404)
                if existing_ref_error else {
                    "ref": "refs/heads/" + branch,
                    "object": {"type": "commit", "sha": commit_sha},
                }
            ),
            f"repos/yohi/agent-compass/git/commits/{base}": {
                "sha": base,
                "tree": {"sha": "b" * 40},
            },
            "repos/yohi/agent-compass/git/trees": {
                "sha": tree_sha,
            },
            (
                "repos/yohi/agent-compass/git/commits"
                if create_batch else
                f"repos/yohi/agent-compass/git/commits/{commit_sha}"
            ): {
                "sha": commit_sha,
                "tree": {"sha": tree_sha if create_batch else existing_tree_sha},
                "parents": (
                    [{
                        "sha": base,
                        "url": (
                            "https://api.github.com/repos/"
                            f"yohi/agent-compass/git/commits/{base}"
                        ),
                        "html_url": (
                            "https://github.com/yohi/agent-compass/"
                            f"commit/{base}"
                        ),
                    }]
                    if create_batch else parents
                ),
            },
            **({
                "repos/yohi/agent-compass/git/refs": {
                    "ref": "refs/heads/" + branch,
                    "object": {"type": "commit", "sha": commit_sha},
                },
            } if create_batch else {}),
            "repos/yohi/agent-compass/pulls": {
                "number": pull_number,
                "state": "open",
                "draft": False,
                "head": {
                    "ref": branch,
                    "sha": commit_sha,
                    "repo": {"full_name": "yohi/agent-compass"},
                },
                "base": {
                    "ref": "master",
                    "sha": base,
                    "repo": {"full_name": "yohi/agent-compass"},
                },
            },
        })
        endpoint = endpoint_type(api=api, env={})
        return (
            endpoint, api, batch_id, base, branch, files, expected_tree,
            commit_sha,
        )

    def _registration_index_observation(
        self, seed, context, index_id, index_url, text,
    ):
        index = {
            "id": index_id, "url": index_url, "format": "text",
            "publisher": context["sources"][index_id]["publisher"],
            "target": seed["target"], "prefixes": ["/"],
            "model_prefixes": ["gpt"],
        }
        observation = {
            "id": index_id, "normalized_content": text, "complete": True,
            "final_url": index_url,
            "sha256": knowledge_github.compass.digest(text),
            "checked_at": "2026-12-05T00:00:00Z",
        }
        return index, observation

    def test_state_ref_reader_uses_exact_repository_ref(self):
        endpoint_type = self.require_endpoint()
        api = RecordingAPI({
            "repos/yohi/agent-compass/git/ref/heads/knowledge-state/v1": {
                "ref": "refs/heads/knowledge-state/v1",
                "object": {"type": "commit", "sha": "a" * 40},
            },
        })
        endpoint = endpoint_type(api=api, env={})

        head = endpoint.get_ref("refs/heads/knowledge-state/v1")

        self.assertEqual(head, "a" * 40)
        self.assertEqual(
            api.calls,
            [(
                "GET",
                "repos/yohi/agent-compass/git/ref/heads/knowledge-state/v1",
                None,
            )],
        )

    def test_state_ref_update_distinguishes_prewrite_rejection_from_unknown_response(self):
        endpoint_type = self.require_endpoint()
        endpoint = endpoint_type(api=RecordingAPI({}), env={})
        expected = "a" * 40
        new_sha = "b" * 40
        endpoint.get_ref = mock.Mock(return_value="c" * 40)

        self.assertIs(
            endpoint.update_ref(
                knowledge_state.STATE_REF, expected, new_sha, force=False,
            ),
            False,
        )
        self.assertEqual(endpoint._api.calls, [])

        branch = knowledge_state.STATE_REF.removeprefix("refs/heads/")
        path = f"repos/yohi/agent-compass/git/refs/heads/{branch}"
        endpoint._api = RecordingAPI({path: {}})
        endpoint.get_ref = mock.Mock(return_value=expected)
        with self.assertRaisesRegex(
            ValueError, "github_state_ref_update_unconfirmed",
        ):
            endpoint.update_ref(
                knowledge_state.STATE_REF, expected, new_sha, force=False,
            )
        self.assertEqual(
            endpoint._api.calls,
            [("PATCH", path, {"sha": new_sha, "force": False})],
        )

    def test_state_commit_builds_tree_then_fast_forward_commit(self):
        endpoint_type = self.require_endpoint()
        parent = "a" * 40
        tree_sha = "b" * 40
        commit_sha = "c" * 40
        api = RecordingAPI({
            f"repos/yohi/agent-compass/git/commits/{parent}": {
                "sha": parent,
                "tree": {"sha": "d" * 40},
            },
            "repos/yohi/agent-compass/git/trees": {
                "sha": tree_sha,
                "tree": [{"path": "state/meta.json", "sha": "e" * 40}],
            },
            "repos/yohi/agent-compass/git/commits": {
                "sha": commit_sha,
                "tree": {"sha": tree_sha},
                "parents": [{
                    "sha": parent,
                    "url": f"https://api.github.com/repos/yohi/agent-compass/git/commits/{parent}",
                    "html_url": f"https://github.com/yohi/agent-compass/commit/{parent}",
                }],
            },
        })
        endpoint = endpoint_type(api=api, env={})
        content = b'{"schema_version":1}\n'

        result = endpoint.create_commit(parent, {"state/meta.json": content})

        self.assertEqual(result, commit_sha)
        self.assertEqual(
            api.calls,
            [
                ("GET", f"repos/yohi/agent-compass/git/commits/{parent}", None),
                (
                    "POST",
                    "repos/yohi/agent-compass/git/trees",
                    {
                        "base_tree": "d" * 40,
                        "tree": [{
                            "path": "state/meta.json",
                            "mode": "100644",
                            "type": "blob",
                            "content": content.decode("utf-8"),
                        }],
                    },
                ),
                (
                    "POST",
                    "repos/yohi/agent-compass/git/commits",
                    {
                        "message": "Update knowledge pipeline state",
                        "tree": tree_sha,
                        "parents": [parent],
                    },
                ),
            ],
        )

    def test_extraction_work_tree_round_trip_uses_real_github_adapter(self):
        parent, tree_sha, commit_sha = "a" * 40, "b" * 40, "c" * 40
        state = knowledge_state.empty_state()
        ident = knowledge_state.register_extraction_work(
            state, "fixture", "d" * 64, 0, 20, "classify",
        )
        work_path = f"state/extraction_work/{ident}.json"
        files = knowledge_state.GitStateBackend.files_for(state)
        responses = {
            f"repos/yohi/agent-compass/git/commits/{parent}": {"tree": {"sha": "e" * 40}},
            "repos/yohi/agent-compass/git/trees": {"sha": tree_sha},
            "repos/yohi/agent-compass/git/commits": {
                "sha": commit_sha, "tree": {"sha": tree_sha}, "parents": [{"sha": parent}],
            },
            f"repos/yohi/agent-compass/git/commits/{commit_sha}": {"tree": {"sha": tree_sha}},
        }
        entries = [
            {"path": path, "mode": "040000", "type": "tree", "sha": "1" * 40}
            for path in ("state", "state/extraction_work")
        ]
        for path, content in sorted(files.items()):
            sha = state_blob_sha(content)
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": sha})
            responses[f"repos/yohi/agent-compass/git/blobs/{sha}"] = {
                "sha": sha, "encoding": "base64", "size": len(content),
                "content": base64.b64encode(content).decode("ascii"),
            }
        responses[f"repos/yohi/agent-compass/git/trees/{tree_sha}?recursive=1"] = {
            "truncated": False, "tree": entries,
        }
        api = RecordingAPI(responses)
        endpoint = self.require_endpoint()(api=api, env={})
        self.assertIn(work_path, files)
        self.assertEqual(endpoint.create_commit(parent, files), commit_sha)
        self.assertEqual(endpoint.get_tree(commit_sha), files)
        self.assertEqual(knowledge_state.GitStateBackend._state_from_tree(files), state)
        with self.assertRaisesRegex(ValueError, "github_state_files"):
            endpoint.create_commit(parent, {"state/extraction_work/unsafe.json": b"{}"})
        entries.append({"path": "state/untrusted", "mode": "040000",
                        "type": "tree", "sha": "2" * 40})
        with self.assertRaisesRegex(ValueError, "github_state_tree_path"):
            self.require_endpoint()(api=api, env={}).get_tree(commit_sha)

    def test_missing_trusted_receipt_ids_disable_receipt_authority_without_api_calls(self):
        endpoint_type = self.require_endpoint()
        api = RecordingAPI({})
        endpoint = endpoint_type(api=api, env={})

        authority = endpoint.receipt_authority()

        self.assertIsNone(authority)
        self.assertEqual(api.calls, [])

    def test_state_reader_ignores_valid_git_tree_directories(self):
        endpoint_type = self.require_endpoint()
        tree_sha = "b" * 40
        content = b'{"schema_version":1}\n'
        blob_sha = state_blob_sha(content)
        api = RecordingAPI({
            f"repos/yohi/agent-compass/git/commits/{'a' * 40}": {
                "tree": {"sha": tree_sha},
            },
            f"repos/yohi/agent-compass/git/trees/{tree_sha}?recursive=1": {
                "truncated": False,
                "tree": [
                    {"path": "state", "mode": "040000", "type": "tree", "sha": "1" * 40},
                    {
                        "path": "state/candidates", "mode": "040000",
                        "type": "tree", "sha": "2" * 40,
                    },
                    {
                        "path": "state/meta.json", "mode": "100644",
                        "type": "blob", "sha": blob_sha, "size": len(content),
                    },
                ],
            },
            f"repos/yohi/agent-compass/git/blobs/{blob_sha}": {
                "sha": blob_sha,
                "encoding": "base64",
                "content": "eyJzY2hlbWFfdmVyc2lvbiI6MX0K",
                "size": len(content),
            },
        })

        result = endpoint_type(api=api, env={}).get_tree("a" * 40)

        self.assertEqual(result, {"state/meta.json": content})

    def test_state_blob_cache_reuses_verified_bytes_but_refreshes_tree_and_ref(self):
        repo = "repos/yohi/agent-compass/git"
        ref = "refs/heads/knowledge-state/v1"
        ref_path = f"{repo}/ref/heads/knowledge-state/v1"
        commit_a, commit_b = "a" * 40, "b" * 40
        tree_a, tree_b = "c" * 40, "d" * 40
        meta_path = "state/meta.json"
        candidate_path = "state/candidates/" + "1" * 64 + ".json"
        meta_a, meta_b, candidate = b'{"version":1}', b'{"version":2}', b'{}'
        def entry(path, content):
            return {"path": path, "mode": "100644", "type": "blob",
                    "sha": state_blob_sha(content), "size": len(content)}
        def blob(content):
            return {"sha": state_blob_sha(content), "encoding": "base64",
                    "size": len(content),
                    "content": base64.b64encode(content).decode("ascii")}
        responses = {
            ref_path: {"ref": ref, "object": {"type": "commit", "sha": commit_a}},
            f"{repo}/commits/{commit_a}": {"tree": {"sha": tree_a}},
            f"{repo}/commits/{commit_b}": {"tree": {"sha": tree_b}},
            f"{repo}/trees/{tree_a}?recursive=1": {
                "truncated": False, "tree": [entry(meta_path, meta_a),
                                              entry(candidate_path, candidate)]},
            f"{repo}/trees/{tree_b}?recursive=1": {
                "truncated": False, "tree": [entry(meta_path, meta_b),
                                              entry(candidate_path, candidate)]},
        }
        for content in (meta_a, meta_b, candidate):
            responses[f"{repo}/blobs/{state_blob_sha(content)}"] = blob(content)
        api = RecordingAPI(responses)
        endpoint = self.require_endpoint()(api=api, env={})
        def read():
            head = endpoint.get_ref(ref)
            return endpoint.get_tree(head)

        self.assertEqual(read(), {meta_path: meta_a, candidate_path: candidate})
        self.assertEqual(len(api.calls), 5)
        api.calls.clear()
        self.assertEqual(read(), {meta_path: meta_a, candidate_path: candidate})
        # Same commit: only the mutable ref needs the network.
        self.assertEqual([call[1] for call in api.calls], [ref_path])

        responses[ref_path]["object"]["sha"] = commit_b
        api.calls.clear()
        self.assertEqual(read(), {meta_path: meta_b, candidate_path: candidate})
        self.assertEqual(len(api.calls), 4)
        self.assertEqual(api.calls[-1][1], f"{repo}/blobs/{state_blob_sha(meta_b)}")
        self.assertNotIn(state_blob_sha(meta_a), endpoint._state_blob_cache)

        # Even a warm cache must not mask a bad tree on a new commit or an
        # unavailable ref.
        commit_c, tree_c = "e" * 40, "f" * 40
        responses[ref_path]["object"]["sha"] = commit_c
        responses[f"{repo}/commits/{commit_c}"] = {"tree": {"sha": tree_c}}
        responses[f"{repo}/trees/{tree_c}?recursive=1"] = {
            "truncated": False, "tree": [dict(entry(meta_path, meta_b), size=1)]}
        with self.assertRaisesRegex(ValueError, "github_state_blob_size"):
            read()
        responses[ref_path] = knowledge_github.GitHubAPIError(503)
        with self.assertRaises(knowledge_github.GitHubAPIError):
            read()

    def test_state_blob_cache_rejects_wrong_content_and_does_not_cache_failed_read(self):
        repo = "repos/yohi/agent-compass/git"
        commit, tree = "a" * 40, "b" * 40
        content = b"{}"
        sha = state_blob_sha(content)
        path = f"{repo}/blobs/{sha}"
        api = RecordingAPI({
            f"{repo}/commits/{commit}": {"tree": {"sha": tree}},
            f"{repo}/trees/{tree}?recursive=1": {
                "truncated": False, "tree": [
                    {"path": "state/meta.json", "type": "blob", "mode": "100644",
                     "sha": sha, "size": 2}]},
            path: {"sha": sha, "encoding": "base64", "size": 2,
                   "content": base64.b64encode(b"[]").decode("ascii")},
        })
        endpoint = self.require_endpoint()(api=api, env={})
        with self.assertRaisesRegex(ValueError, "github_state_blob_digest"):
            endpoint.get_tree(commit)
        self.assertEqual(endpoint._state_blob_cache, {})
        api.responses[path]["content"] = base64.b64encode(content).decode("ascii")
        self.assertEqual(endpoint.get_tree(commit), {"state/meta.json": content})
        self.assertEqual(endpoint._state_blob_cache, {sha: content})

    def test_git_read_rate_limit_diagnostic_uses_only_safe_numeric_headers(self):
        path = "repos/yohi/agent-compass/git/commits/" + "a" * 40
        secret = "never-log-this-secret"
        response = (
            "HTTP/2.0 403 Forbidden\r\nX-RateLimit-Remaining: 0\r\n"
            "X-RateLimit-Reset: 1796732400\r\nRetry-After: 60\r\n"
            f"X-Other: {secret}\r\n\r\n"
            f'{{"message":"{secret}"}}'
        )
        failure = subprocess.CalledProcessError(
            1, ["gh"], output=response, stderr="gh: API rate limit exceeded (HTTP 403)",
        )
        with mock.patch.object(knowledge_github.subprocess, "run", side_effect=failure):
            with self.assertRaises(knowledge_github.GitHubAPIError) as raised:
                self.require_endpoint()._default_api("GET", path)
        self.assertEqual(knowledge_github._adapter_error_code(raised.exception),
                         "GITHUB_API_ERROR")
        self.assertEqual(raised.exception.diagnostic(), {
            "http_status": 403, "rate_limit_remaining": 0,
            "rate_limit_reset": 1796732400, "retry_after": 60,
            "rate_limited": True,
        })
        self.assertNotIn(secret, str(raised.exception))
        self.assertNotIn(secret, json.dumps(raised.exception.diagnostic()))

        success = subprocess.CompletedProcess(
            ["gh"], 0, stdout='HTTP/2.0 200 OK\nX-RateLimit-Remaining: 5\n\n{"ok":true}',
            stderr="",
        )
        with mock.patch.object(knowledge_github.subprocess, "run", return_value=success) as run:
            self.assertEqual(self.require_endpoint()._default_api("GET", path), {"ok": True})
            self.assertIn("--include", run.call_args.args[0])

    def test_receipt_api_workload_reuses_completed_attempt_evidence(self):
        from test_knowledge_receipts import (
            attestation_line, authority, context_for, publish_and_attest,
        )
        candidates = []
        receipts = []
        pointers = []
        fixture = ReceiptEndpoint()
        source_candidate = receipt_candidate()
        for index in range(10):
            candidate = {
                **source_candidate,
                "candidate_id": f"{index + 1:064x}",
            }
            receipt = decision_receipt(candidate)
            fixture, pointer = publish_and_attest(receipt, fixture)
            candidates.append(candidate)
            receipts.append(receipt)
            pointers.append(pointer)
        run_id = receipts[0]["run_id"]
        attempt = receipts[0]["run_attempt"]
        job_id = receipts[0]["job_id"]
        prefix = "repos/yohi/agent-compass"
        jobs_path = f"{prefix}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page=1"
        comment_paths = [
            f"{prefix}/issues/comments/{pointer['comment_id']}"
            for pointer in pointers
        ]
        run_path = f"{prefix}/actions/runs/{run_id}"
        step = knowledge_state.DECISION_STEP
        log = (
            f"KNOWLEDGE_STEP_LOG_BEGIN {step}\n"
            + "\n".join(
                attestation_line(receipt, pointer["comment_id"])
                for receipt, pointer in zip(receipts, pointers)
            )
            + f"\nKNOWLEDGE_STEP_LOG_END {step}\n"
        )
        def make_endpoint(cache_enabled):
            issue_id = pointers[0]["issue_number"]
            issue = fixture.get_issue(issue_id)
            responses = {
                path: fixture.get_comment(issue_id, pointer["comment_id"])
                for path, pointer in zip(comment_paths, pointers)
            }
            responses.update({
                f"{prefix}/issues/{issue_id}": {
                    **issue, "repository_url": "https://api.github.com/repos/yohi/agent-compass",
                },
                run_path: fixture.get_run(run_id),
                jobs_path: fixture.get_attempt_jobs(run_id, attempt),
            })
            api = RecordingAPI(responses)
            endpoint = self.require_endpoint()(api=api, env={}, log_fetcher=lambda _: log)
            if not cache_enabled:
                # Replay the current uncached call graph with the same
                # per-authentication jobs snapshot and step-log reader.
                endpoint.get_receipt_attempt_jobs = None
                endpoint.get_cached_receipt_step_log = None
                endpoint.cache_authenticated_receipt_step_log = None
                endpoint.get_receipt_step_log = lambda r, a, j, name, page, **kwargs: (
                    knowledge_github.GitHubPipelineEndpoint.get_receipt_step_log(
                        endpoint, r, a, j, name, page,
                    )
                )
            return endpoint, api

        outcomes = []
        counts = []
        for cache_enabled in (False, True):
            endpoint, api = make_endpoint(cache_enabled)
            for candidate, receipt, pointer in zip(candidates, receipts, pointers):
                outcomes.append(knowledge_state.authenticate_receipt(
                    pointer, candidate, context_for(candidate), endpoint, authority(),
                ))
            counts.append(endpoint.api_metrics()["attempted"])
            self.assertEqual(sum(path == run_path for _, path, _ in api.calls), 10)
            self.assertEqual(
                sum(path in comment_paths for _, path, _ in api.calls), 10,
            )
            expected_repeated_reads = 10 if not cache_enabled else 1
            self.assertEqual(
                endpoint.api_metrics()["categories"]["job_log_GET"]["attempted"],
                expected_repeated_reads,
            )
            self.assertEqual(
                sum(path == jobs_path for _, path, _ in api.calls),
                expected_repeated_reads,
            )
            # The latest run identity is still read on every authentication.
            api.responses[run_path]["run_attempt"] = attempt + 1
            with self.assertRaisesRegex(ValueError, "receipt_run_attempt"):
                knowledge_state.authenticate_receipt(
                    pointers[-1], candidates[-1], context_for(candidates[-1]),
                    endpoint, authority(),
                )
        self.assertEqual(outcomes, receipts * 2)
        self.assertEqual(counts, [50, 32])

    def test_receipt_authentication_failure_does_not_cache_unverified_jobs(self):
        from test_knowledge_receipts import (
            attestation_line, authority, context_for, publish_and_attest,
        )

        fixture = ReceiptEndpoint()
        candidates = []
        receipts = []
        pointers = []
        for index in range(3):
            candidate = {**receipt_candidate(), "candidate_id": f"{index + 1:064x}"}
            receipt = decision_receipt(candidate)
            fixture, pointer = publish_and_attest(receipt, fixture)
            candidates.append(candidate)
            receipts.append(receipt)
            pointers.append(pointer)

        run_id = receipts[0]["run_id"]
        attempt = receipts[0]["run_attempt"]
        issue_id = pointers[0]["issue_number"]
        prefix = "repos/yohi/agent-compass"
        jobs_path = (
            f"{prefix}/actions/runs/{run_id}/attempts/{attempt}/"
            "jobs?per_page=100&page=1"
        )
        run_path = f"{prefix}/actions/runs/{run_id}"
        comment_paths = [
            f"{prefix}/issues/comments/{pointer['comment_id']}" for pointer in pointers
        ]
        issue_path = f"{prefix}/issues/{issue_id}"
        jobs_page = fixture.get_attempt_jobs(run_id, attempt)
        invalid_page = copy.deepcopy(jobs_page)
        invalid_page["jobs"][0]["steps"] = None
        log = (
            f"KNOWLEDGE_STEP_LOG_BEGIN {knowledge_state.DECISION_STEP}\n"
            + "\n".join(
                attestation_line(receipt, pointer["comment_id"])
                for receipt, pointer in zip(receipts, pointers)
            )
            + f"\nKNOWLEDGE_STEP_LOG_END {knowledge_state.DECISION_STEP}\n"
        )
        responses = {
            **{
                path: fixture.get_comment(issue_id, pointer["comment_id"])
                for path, pointer in zip(comment_paths, pointers)
            },
            issue_path: {
                **fixture.get_issue(issue_id),
                "repository_url": "https://api.github.com/repos/yohi/agent-compass",
            },
            run_path: fixture.get_run(run_id),
            jobs_path: invalid_page,
        }
        api = RecordingAPI(responses)
        endpoint = self.require_endpoint()(api=api, env={}, log_fetcher=lambda _: log)

        with self.assertRaisesRegex(ValueError, "receipt_job_steps"):
            knowledge_state.authenticate_receipt(
                pointers[0], candidates[0], context_for(candidates[0]),
                endpoint, authority(),
            )

        wrong_job_page = copy.deepcopy(jobs_page)
        wrong_job_page["jobs"][0]["id"] += 100
        api.responses[jobs_path] = wrong_job_page
        with self.assertRaisesRegex(ValueError, "receipt_job_id"):
            knowledge_state.authenticate_receipt(
                pointers[1], candidates[1], context_for(candidates[1]),
                endpoint, authority(),
            )

        api.responses[jobs_path] = jobs_page
        self.assertEqual(
            knowledge_state.authenticate_receipt(
                pointers[2], candidates[2], context_for(candidates[2]),
                endpoint, authority(),
            ),
            receipts[2],
        )
        self.assertEqual(sum(path == jobs_path for _, path, _ in api.calls), 3)
        self.assertEqual(
            endpoint.api_metrics()["categories"]["job_log_GET"]["attempted"], 1,
        )

    def test_receipt_log_failure_does_not_commit_jobs_snapshot(self):
        from test_knowledge_receipts import (
            attestation_line, authority, context_for, publish_and_attest,
        )

        for bad_log in ("raise", "missing-marker"):
            with self.subTest(bad_log=bad_log):
                fixture = ReceiptEndpoint()
                candidates = []
                receipts = []
                pointers = []
                for index in range(2):
                    candidate = {
                        **receipt_candidate(), "candidate_id": f"{index + 3:064x}",
                    }
                    receipt = decision_receipt(candidate)
                    fixture, pointer = publish_and_attest(receipt, fixture)
                    candidates.append(candidate)
                    receipts.append(receipt)
                    pointers.append(pointer)

                run_id = receipts[0]["run_id"]
                attempt = receipts[0]["run_attempt"]
                issue_id = pointers[0]["issue_number"]
                prefix = "repos/yohi/agent-compass"
                jobs_path = (
                    f"{prefix}/actions/runs/{run_id}/attempts/{attempt}/"
                    "jobs?per_page=100&page=1"
                )
                comment_paths = [
                    f"{prefix}/issues/comments/{pointer['comment_id']}"
                    for pointer in pointers
                ]
                log = (
                    f"KNOWLEDGE_STEP_LOG_BEGIN {knowledge_state.DECISION_STEP}\n"
                    + "\n".join(
                        attestation_line(receipt, pointer["comment_id"])
                        for receipt, pointer in zip(receipts, pointers)
                    )
                    + f"\nKNOWLEDGE_STEP_LOG_END {knowledge_state.DECISION_STEP}\n"
                )
                log_response = [
                    RuntimeError("synthetic log read failure")
                    if bad_log == "raise" else
                    log.replace(attestation_line(receipts[0], pointers[0]["comment_id"]), "")
                ]
                api = RecordingAPI({
                    **{
                        path: fixture.get_comment(issue_id, pointer["comment_id"])
                        for path, pointer in zip(comment_paths, pointers)
                    },
                    f"{prefix}/issues/{issue_id}": {
                        **fixture.get_issue(issue_id),
                        "repository_url": (
                            "https://api.github.com/repos/yohi/agent-compass"
                        ),
                    },
                    f"{prefix}/actions/runs/{run_id}": fixture.get_run(run_id),
                    jobs_path: fixture.get_attempt_jobs(run_id, attempt),
                })
                endpoint = self.require_endpoint()(
                    api=api, env={}, log_fetcher=lambda _, response=log_response: response[0],
                )
                with self.assertRaisesRegex(
                    ValueError,
                    "receipt_log_unavailable|receipt_attestation",
                ):
                    knowledge_state.authenticate_receipt(
                        pointers[0], candidates[0], context_for(candidates[0]),
                        endpoint, authority(),
                    )

                log_response[0] = log
                self.assertEqual(
                    knowledge_state.authenticate_receipt(
                        pointers[1], candidates[1], context_for(candidates[1]),
                        endpoint, authority(),
                    ),
                    receipts[1],
                )
                self.assertEqual(
                    sum(path == jobs_path for _, path, _ in api.calls), 2,
                )

    def test_receipt_attempt_cache_separates_run_and_attempt_identity(self):
        prefix = "repos/yohi/agent-compass/actions/runs"
        responses = {
            f"{prefix}/11/attempts/1/jobs?per_page=100&page=1": {
                "total_count": 0, "jobs": [],
            },
            f"{prefix}/11/attempts/2/jobs?per_page=100&page=1": {
                "total_count": 0, "jobs": [],
            },
            f"{prefix}/12/attempts/1/jobs?per_page=100&page=1": {
                "total_count": 0, "jobs": [],
            },
        }
        api = RecordingAPI(responses)
        endpoint = self.require_endpoint()(api=api, env={})
        for run_id, attempt in ((11, 1), (11, 1), (11, 2), (12, 1)):
            run = {"id": run_id, "status": "completed", "run_attempt": attempt}
            jobs_page = endpoint.get_receipt_attempt_jobs(run_id, attempt, run)
            self.assertEqual(jobs_page, {"total_count": 0, "jobs": []})
            endpoint.cache_authenticated_receipt_attempt_jobs(
                run_id, attempt, run, jobs_page,
            )
        self.assertEqual(len(api.calls), 3)

        for run_id, attempt, run in (
            (11, 1, {"id": 11, "status": "in_progress", "run_attempt": 1}),
            (11, 1, {"id": 11, "status": "completed", "run_attempt": 2}),
        ):
            with self.assertRaisesRegex(ValueError, "github_receipt_attempt"):
                endpoint.get_receipt_attempt_jobs(run_id, attempt, run)
        self.assertEqual(len(api.calls), 3)

    def test_receipt_attempt_cache_does_not_store_failed_or_incomplete_reads(self):
        path = (
            "repos/yohi/agent-compass/actions/runs/11/attempts/1/"
            "jobs?per_page=100&page=1"
        )
        api = RecordingAPI({path: knowledge_github.GitHubAPIError(503)})
        endpoint = self.require_endpoint()(api=api, env={})
        run = {"id": 11, "status": "completed", "run_attempt": 1}
        with self.assertRaises(knowledge_github.GitHubAPIError):
            endpoint.get_receipt_attempt_jobs(11, 1, run)
        api.responses[path] = {"total_count": 0, "jobs": []}
        self.assertEqual(
            endpoint.get_receipt_attempt_jobs(11, 1, run),
            {"total_count": 0, "jobs": []},
        )
        self.assertEqual(len(api.calls), 2)

    def test_authenticated_receipt_caches_are_bounded_and_copy_jobs(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})
        step = knowledge_state.DECISION_STEP
        for run_id in range(1, 18):
            run = {"id": run_id, "status": "completed", "run_attempt": 1}
            page = {"total_count": 1, "jobs": [{"id": run_id, "steps": []}]}
            endpoint.cache_authenticated_receipt_attempt_jobs(
                run_id, 1, run, page,
            )
            page["jobs"][0]["id"] = -1
        self.assertEqual(len(endpoint._receipt_jobs_cache), 16)
        self.assertIsNone(endpoint.get_cached_receipt_step_log(1, 1, 1, step))
        cached = endpoint._receipt_jobs_cache[(knowledge_github.REPOSITORY, 2, 1)]
        self.assertEqual(cached["jobs"][0]["id"], 2)
        returned = endpoint.get_receipt_attempt_jobs(
            2, 1, {"id": 2, "status": "completed", "run_attempt": 1},
        )
        returned["jobs"][0]["id"] = -2
        self.assertEqual(cached["jobs"][0]["id"], 2)

        for job_id in range(1, 10):
            log = f"marker-{job_id}"
            endpoint.cache_authenticated_receipt_step_log(
                99, 1, job_id, step, log, log,
            )
        self.assertEqual(len(endpoint._receipt_log_cache), 8)
        self.assertIsNone(endpoint.get_cached_receipt_step_log(99, 1, 1, step))
        self.assertEqual(endpoint.get_cached_receipt_step_log(99, 1, 9, step), "marker-9")

    def test_receipt_log_cache_requires_marker_and_keeps_exact_identity(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})
        step = knowledge_state.DECISION_STEP
        log = "KNOWLEDGE_DECISION_ATTESTED candidate revision reservation 1 digest 11 1 12"
        endpoint.cache_authenticated_receipt_step_log(
            11, 1, 12, step, log, "not-the-marker",
        )
        self.assertIsNone(endpoint.get_cached_receipt_step_log(11, 1, 12, step))
        endpoint.cache_authenticated_receipt_step_log(11, 1, 12, step, log, log)
        self.assertEqual(endpoint.get_cached_receipt_step_log(11, 1, 12, step), log)
        self.assertIsNone(endpoint.get_cached_receipt_step_log(11, 2, 12, step))
        self.assertIsNone(endpoint.get_cached_receipt_step_log(12, 1, 12, step))
        self.assertIsNone(endpoint.get_cached_receipt_step_log(
            11, 1, 13, knowledge_state.MAINTENANCE_STEP,
        ))

    def test_api_rate_limit_metrics_and_stage_local_deferral(self):
        prefix = "repos/yohi/agent-compass"
        path = f"{prefix}/issues/77/comments?per_page=100&page=1"
        for error, kind in (
            (knowledge_github.GitHubAPIError(403, rate_limited=True,
                 rate_limit_remaining=0, rate_limit_reset=1796900000), "PRIMARY"),
            (knowledge_github.GitHubAPIError(429, rate_limited=True,
                 rate_limit_remaining=4500, retry_after=30), "SECONDARY"),
            (knowledge_github.GitHubAPIError(429), "RATE_LIMIT_UNKNOWN"),
        ):
            with self.subTest(kind=kind):
                api = RecordingAPI({path: error})
                endpoint = self.require_endpoint()(api=api, env={})
                with self.assertRaises(knowledge_github.GitHubAPIError):
                    endpoint._request("GET", path)
                with self.assertRaises(knowledge_github.GitHubAPIError):
                    endpoint._request("POST", f"{prefix}/issues/77/comments", {"body": "secret"})
                with self.assertRaises(knowledge_github.GitHubAPIError):
                    endpoint._read_job_log(123)
                self.assertEqual(len(api.calls), 1)
                metrics = endpoint.api_metrics()
                self.assertEqual(metrics["attempted"], 1)
                self.assertEqual(metrics["deferred"], 2)
                self.assertEqual(metrics["rate_limit"]["kind"], kind)
                self.assertNotIn("secret", json.dumps(metrics))
                self.assertNotIn(path, json.dumps(metrics))
        # Ordinary API unavailability is not proof of rate exhaustion.
        api = RecordingAPI({path: knowledge_github.GitHubAPIError(503)})
        endpoint = self.require_endpoint()(api=api, env={})
        with self.assertRaises(knowledge_github.GitHubAPIError):
            endpoint._request("GET", path)
        self.assertIsNone(endpoint.api_metrics()["rate_limit"])
        api.responses[path] = []
        self.assertEqual(endpoint._request("GET", path), [])
        self.assertEqual(endpoint.api_metrics()["attempted"], 2)

    def test_api_last_successful_quota_headers_are_observed_without_probe(self):
        endpoint = self.require_endpoint()(env={})
        success = subprocess.CompletedProcess(
            ["gh"], 0, stdout="HTTP/2.0 200 OK\nX-RateLimit-Remaining: 0\n"
            "X-RateLimit-Reset: 1796900000\n\n{\"ok\":true}", stderr="",
        )
        path = "repos/yohi/agent-compass/issues/77"
        with mock.patch.object(knowledge_github.subprocess, "run", return_value=success) as run:
            self.assertEqual(endpoint._request("GET", path), {"ok": True})
            with self.assertRaises(knowledge_github.GitHubAPIError):
                endpoint._request("GET", path)
            self.assertEqual(run.call_count, 1)
            self.assertIn("--include", run.call_args.args[0])
        self.assertEqual(endpoint.api_metrics()["rate_limit"]["kind"], "PRIMARY")
        self.assertEqual(endpoint.api_metrics()["deferred"], 1)

    def _binary_request(self, endpoint, kind):
        if kind == "job_log":
            return endpoint._read_job_log(123)
        return endpoint._counted_api(
            "manifest_archive", "GET", lambda: endpoint._download_manifest_archive(456),
        )

    def test_binary_direct_success_observes_quota_and_defers_next_operation(self):
        for kind in ("job_log", "manifest_archive"):
            with self.subTest(kind=kind):
                api = RecordingAPI({})
                endpoint = self.require_endpoint()(api=api, env={"GH_TOKEN": "secret-token"})
                response = mock.MagicMock()
                response.__enter__.return_value = response
                response.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1796900000",
                                    "X-Other": "secret-header"}
                response.read.return_value = b"valid"
                opener = mock.Mock()
                opener.open.return_value = response
                with mock.patch.object(knowledge_github, "build_opener", return_value=opener) as build:
                    self.assertEqual(self._binary_request(endpoint, kind),
                                     "valid" if kind == "job_log" else b"valid")
                    with self.assertRaises(knowledge_github.GitHubAPIError):
                        endpoint._request("GET", "repos/yohi/agent-compass/issues/77")
                    with self.assertRaises(knowledge_github.GitHubAPIError):
                        self._binary_request(endpoint, kind)
                self.assertEqual(build.call_count, 1)
                self.assertEqual(opener.open.call_count, 1)
                self.assertEqual(response.read.call_args.args,
                                 (1024 * 1024 + 1 if kind == "job_log" else 16 * 1024 * 1024 + 1,))
                self.assertEqual(api.calls, [])
                metrics = endpoint.api_metrics()
                self.assertEqual(metrics["attempted"], 1)
                self.assertEqual(metrics["deferred"], 2)
                self.assertEqual(metrics["rate_limit"], {
                    "kind": "PRIMARY", "rate_limit_remaining": 0,
                    "rate_limit_reset": 1796900000,
                })
                self.assertEqual(metrics["categories"][kind + "_GET"]["returned"], 1)
                self.assertNotIn("secret", json.dumps(metrics))

    def test_binary_redirect_observes_api_only_and_strips_token(self):
        for kind in ("job_log", "manifest_archive"):
            with self.subTest(kind=kind):
                api = RecordingAPI({})
                endpoint = self.require_endpoint()(api=api, env={"GH_TOKEN": "secret-token"})
                signed = "https://storage.example/opaque?signature=secret-signature"
                response = mock.MagicMock()
                response.__enter__.return_value = response
                response.headers = {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "999"}
                response.read.return_value = b"valid"
                def build(redirect):
                    opener = mock.Mock()
                    def open_request(request, timeout):
                        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
                        redirected = redirect.redirect_request(
                            request, None, 302, "Found",
                            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1796900000"},
                            signed,
                        )
                        self.assertEqual(redirected.full_url, signed)
                        self.assertIsNone(redirected.get_header("Authorization"))
                        self.assertNotIn("secret-token", str(redirected.header_items()))
                        return response
                    opener.open.side_effect = open_request
                    return opener
                with mock.patch.object(knowledge_github, "build_opener", side_effect=build) as opened:
                    self.assertEqual(self._binary_request(endpoint, kind),
                                     "valid" if kind == "job_log" else b"valid")
                    with self.assertRaises(knowledge_github.GitHubAPIError):
                        self._binary_request(endpoint, kind)
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(api.calls, [])
                metrics = endpoint.api_metrics()
                self.assertEqual(metrics["attempted"], 1)
                self.assertEqual(metrics["deferred"], 1)
                self.assertEqual(metrics["last_primary_headers"], {
                    "rate_limit_remaining": 0, "rate_limit_reset": 1796900000,
                })
                self.assertEqual(metrics["rate_limit"]["kind"], "PRIMARY")
                self.assertNotIn("secret", json.dumps(metrics))

    def test_binary_http_errors_classify_only_api_rate_limit_evidence(self):
        api_url = "https://api.github.com/repos/yohi/agent-compass/actions/jobs/123/logs"
        signed = "https://storage.example/opaque?signature=secret-signature"
        cases = (
            (403, {"X-RateLimit-Remaining": "0"}, b"secret-body", "PRIMARY"),
            (403, {"X-RateLimit-Remaining": "4990", "Retry-After": "30"}, b"secret-body", "SECONDARY"),
            (403, {"X-RateLimit-Remaining": "4990"}, b'{"message":"You have exceeded a secondary rate limit. secret-body"}', "SECONDARY"),
            (403, {}, b'{"message":"API rate limit exceeded. secret-body"}', "RATE_LIMIT_UNKNOWN"),
            (429, {}, b"secret-body", "RATE_LIMIT_UNKNOWN"),
            (403, {"X-RateLimit-Remaining": "4990"}, b'{"message":"Resource not accessible. secret-body"}', None),
            (403, {}, b'{"message":"API rate limit exceeded"}' + b" " * 8193, None),
            (503, {}, b"secret-body", None),
        )
        for code, headers, body, expected in cases:
            for kind in ("job_log", "manifest_archive"):
                with self.subTest(code=code, expected=expected, kind=kind):
                    endpoint = self.require_endpoint()(api=RecordingAPI({}), env={"GH_TOKEN": "secret-token"})
                    stream = io.BytesIO(body)
                    error = HTTPError(api_url, code, "secret-reason", headers, stream)
                    opener = mock.Mock()
                    opener.open.side_effect = error
                    with mock.patch.object(knowledge_github, "build_opener", return_value=opener) as opened:
                        with self.assertRaises(knowledge_github.GitHubAPIError) as raised:
                            self._binary_request(endpoint, kind)
                    self.assertEqual(opened.call_count, 1)
                    self.assertEqual(opener.open.call_count, 1)
                    self.assertLessEqual(stream.tell(), 8193)
                    metrics = endpoint.api_metrics()
                    self.assertEqual(metrics["attempted"], 1)
                    self.assertEqual((metrics["rate_limit"] or {}).get("kind"), expected)
                    self.assertEqual(metrics["categories"][kind + "_GET"]["failed"], 1)
                    self.assertNotIn("secret", json.dumps(metrics))
                    self.assertNotIn("secret", json.dumps(raised.exception.diagnostic()))
                    self.assertNotIn("secret", str(raised.exception))
        # A signed-storage error (even 429/403) is not GitHub quota evidence.
        for code in (403, 429):
            endpoint = self.require_endpoint()(api=RecordingAPI({}), env={"GH_TOKEN": "secret-token"})
            def build(redirect):
                opener = mock.Mock()
                def open_request(request, timeout):
                    redirect.redirect_request(request, None, 302, "Found",
                                              {"X-RateLimit-Remaining": "4990"}, signed)
                    raise HTTPError(signed, code, "secret-reason",
                                    {"X-RateLimit-Remaining": "0", "Retry-After": "30"},
                                    io.BytesIO(b'{"message":"API rate limit exceeded"}'))
                opener.open.side_effect = open_request
                return opener
            with mock.patch.object(knowledge_github, "build_opener", side_effect=build) as opened:
                with self.assertRaises(knowledge_github.GitHubAPIError) as raised:
                    self._binary_request(endpoint, "manifest_archive")
            self.assertEqual(opened.call_count, 1)
            self.assertIsNone(endpoint.api_metrics()["rate_limit"])
            self.assertEqual(endpoint.api_metrics()["last_primary_headers"], {"rate_limit_remaining": 4990})
            self.assertNotIn("secret", str(raised.exception))
            self.assertNotIn("secret", json.dumps(endpoint.api_metrics()))

    def test_receipt_issue_and_comment_methods_normalize_github_rest_shapes(self):
        endpoint_type = self.require_endpoint()
        issue_number, comment_id = 42, 99
        api = RecordingAPI({
            "repos/yohi/agent-compass/issues/42": {
                "number": 42,
                "url": "https://api.github.com/repos/yohi/agent-compass/issues/42",
                "repository_url": "https://api.github.com/repos/yohi/agent-compass",
            },
            "repos/yohi/agent-compass/issues/42/comments": {
                "id": comment_id,
                "issue_url": "https://api.github.com/repos/yohi/agent-compass/issues/42",
            },
            "repos/yohi/agent-compass/issues/comments/99": {
                "id": comment_id,
                "issue_url": "https://api.github.com/repos/yohi/agent-compass/issues/42",
                "user": {
                    "login": "github-actions[bot]",
                    "id": 41898282,
                    "type": "Bot",
                },
                "performed_via_github_app": {
                    "id": 15368,
                    "slug": "github-actions",
                },
                "created_at": "2026-12-06T00:00:00Z",
                "updated_at": "2026-12-06T00:00:00Z",
                "body": "receipt",
            },
        })
        endpoint = endpoint_type(api=api, env={})

        issue = endpoint.get_issue(issue_number)
        created = endpoint.create_comment(issue_number, "receipt")
        comment = endpoint.get_comment(issue_number, comment_id)

        self.assertEqual(issue, {
            "number": issue_number,
            "repository": "yohi/agent-compass",
            "url": "https://api.github.com/repos/yohi/agent-compass/issues/42",
        })
        self.assertEqual(created["id"], comment_id)
        self.assertEqual(comment["body"], "receipt")
        self.assertEqual(len(api.calls), 3)

    def _state_read_fixture(self, contents, commits=("a" * 40,)):
        repo = "repos/yohi/agent-compass/git"
        responses = {}
        for index, (commit, content) in enumerate(zip(commits, contents)):
            tree = format(index + 11, "040x")
            sha = state_blob_sha(content)
            responses[f"{repo}/commits/{commit}"] = {"tree": {"sha": tree}}
            responses[f"{repo}/trees/{tree}?recursive=1"] = {
                "truncated": False, "tree": [{
                    "path": "state/meta.json", "mode": "100644", "type": "blob",
                    "sha": sha, "size": len(content)}]}
            responses[f"{repo}/blobs/{sha}"] = {
                "sha": sha, "encoding": "base64", "size": len(content),
                "content": base64.b64encode(content).decode("ascii")}
        return RecordingAPI(responses)

    def test_same_commit_state_tree_is_reused_and_new_commit_is_read(self):
        commits = ("a" * 40, "b" * 40)
        api = self._state_read_fixture((b"first", b"second"), commits)
        endpoint = self.require_endpoint()(api=api, env={})
        first = endpoint.get_tree(commits[0])
        first["state/meta.json"] = b"mutated by caller"
        api.calls.clear()
        self.assertEqual(endpoint.get_tree(commits[0]), {"state/meta.json": b"first"})
        self.assertEqual(api.calls, [])
        self.assertEqual(endpoint.get_tree(commits[1]), {"state/meta.json": b"second"})
        self.assertEqual(len(api.calls), 3)

    def test_local_state_blob_is_used_only_when_its_digest_matches(self):
        commit = "a" * 40
        content = b"local state blob"
        for local, expected_calls in ((content, 2), (b"tampered", 3), (None, 3)):
            with self.subTest(local=local):
                api = self._state_read_fixture((content,), (commit,))
                endpoint = self.require_endpoint()(
                    api=api, env={}, local_blob_reader=lambda _sha: local,
                )
                self.assertEqual(endpoint.get_tree(commit), {"state/meta.json": content})
                self.assertEqual(len(api.calls), expected_calls)

    def test_default_local_blob_reader_reads_checkout_objects(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            sha = subprocess.run(
                ["git", "-C", directory, "hash-object", "-w", "--stdin"],
                input=b"checked out", capture_output=True, check=True,
            ).stdout.decode("ascii").strip()
            endpoint = self.require_endpoint()(env={}, root=directory)
            self.assertEqual(endpoint._local_blob_reader(sha), b"checked out")
            self.assertIsNone(endpoint._local_blob_reader("0" * 40))

    def test_only_successful_receipt_authority_is_reused(self):
        workflow_path = "repos/yohi/agent-compass/actions/workflows/123"
        api = RecordingAPI({
            workflow_path: knowledge_github.GitHubAPIError(503),
            "repos/yohi/agent-compass/issues/42": {
                "number": 42,
                "url": "https://api.github.com/repos/yohi/agent-compass/issues/42",
                "repository_url": "https://api.github.com/repos/yohi/agent-compass",
            },
        })
        endpoint = self.require_endpoint()(api=api, env={
            "KNOWLEDGE_RECEIPT_ISSUE_NUMBER": "42",
            "KNOWLEDGE_PIPELINE_WORKFLOW_ID": "123",
        })
        self.assertIsNone(endpoint.receipt_authority())
        api.responses[workflow_path] = {
            "id": 123, "path": ".github/workflows/knowledge-pipeline.yml",
        }
        first = endpoint.receipt_authority()
        first["issue_number"] = 999
        api.calls.clear()
        self.assertEqual(endpoint.receipt_authority()["issue_number"], 42)
        self.assertEqual(api.calls, [])

    def test_receipt_authority_requires_exact_configured_workflow_and_issue(self):
        endpoint_type = self.require_endpoint()
        workflow_id = 123
        api = RecordingAPI({
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}": {
                "id": workflow_id,
                "path": ".github/workflows/other.yml",
            },
        })
        endpoint = endpoint_type(
            api=api,
            env={
                "KNOWLEDGE_RECEIPT_ISSUE_NUMBER": "42",
                "KNOWLEDGE_PIPELINE_WORKFLOW_ID": str(workflow_id),
            },
        )

        authority = endpoint.receipt_authority()

        self.assertIsNone(authority)
        self.assertEqual(len(api.calls), 1)

    def test_receipt_authority_validates_repository_issue_and_workflow_path(self):
        endpoint_type = self.require_endpoint()
        workflow_id = 123
        issue_number = 42
        api = RecordingAPI({
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}": {
                "id": workflow_id,
                "path": ".github/workflows/knowledge-pipeline.yml",
            },
            "repos/yohi/agent-compass/issues/42": {
                "number": issue_number,
                "state": "open",
                "url": "https://api.github.com/repos/yohi/agent-compass/issues/42",
                "repository_url": "https://api.github.com/repos/yohi/agent-compass",
            },
        })
        endpoint = endpoint_type(
            api=api,
            env={
                "KNOWLEDGE_RECEIPT_ISSUE_NUMBER": str(issue_number),
                "KNOWLEDGE_PIPELINE_WORKFLOW_ID": str(workflow_id),
            },
        )

        authority = endpoint.receipt_authority()

        self.assertEqual(authority["issue_number"], issue_number)
        self.assertEqual(authority["workflow_id"], workflow_id)
        self.assertEqual(authority["repository"], "yohi/agent-compass")
        self.assertEqual(authority["job_name"], "curate")

    def test_run_attempt_jobs_and_step_log_are_exactly_scoped(self):
        endpoint_type = self.require_endpoint()
        run_id, attempt, job_id = 101, 2, 303
        jobs_path = (
            f"repos/yohi/agent-compass/actions/runs/{run_id}/attempts/{attempt}"
            "/jobs?per_page=100&page=1"
        )
        api = RecordingAPI({
            jobs_path: {
                "total_count": 1,
                "jobs": [{
                    "id": job_id,
                    "name": "curate",
                    "steps": [{
                        "name": "Maintain and attest evidence",
                        "status": "completed",
                        "conclusion": "success",
                    }],
                }],
            },
        })
        raw_log = "\n".join([
            "2026-12-06T00:00:00.000Z KNOWLEDGE_STEP_LOG_BEGIN Maintain and attest evidence",
            "2026-12-06T00:00:01.000Z KNOWLEDGE_MAINTENANCE_ATTESTED c r o 1 d 101 2 303",
            "2026-12-06T00:00:02.000Z KNOWLEDGE_STEP_LOG_END Maintain and attest evidence",
        ])
        endpoint = endpoint_type(
            api=api,
            env={},
            log_fetcher=lambda requested_job_id: (
                raw_log if requested_job_id == job_id else self.fail("wrong job log")
            ),
        )

        result = endpoint.get_step_log(
            run_id, attempt, job_id, "Maintain and attest evidence",
        )

        self.assertEqual(
            result,
            "KNOWLEDGE_MAINTENANCE_ATTESTED c r o 1 d 101 2 303",
        )

    def test_receipt_attestation_prints_only_the_bound_fixed_line(self):
        import io

        endpoint_type = self.require_endpoint()
        stdout = io.StringIO()
        receipt = decision_receipt(receipt_candidate())
        pointer = {
            "issue_number": 17,
            "comment_id": 29,
            "receipt_sha256": __import__("hashlib").sha256(
                knowledge_github.knowledge_state._canonical_bytes(receipt)
            ).hexdigest(),
        }
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={
                "KNOWLEDGE_RECEIPT_ISSUE_NUMBER": "17",
                "KNOWLEDGE_ATTESTATION_STEP": "Curate and attest decision",
            },
            stdout=stdout,
        )

        endpoint.attest_receipt(receipt, pointer)

        self.assertEqual(
            stdout.getvalue(),
            knowledge_github.knowledge_state._expected_attestation(
                receipt, pointer["comment_id"],
            ) + "\n",
        )

    def test_runtime_context_rejects_untrusted_repository_before_api_access(self):
        endpoint_type = self.require_endpoint()
        api = RecordingAPI({})
        endpoint = endpoint_type(
            api=api,
            env={
                "GITHUB_REPOSITORY": "attacker/other",
                "GITHUB_REF": "refs/heads/master",
                "GITHUB_SHA": "a" * 40,
            },
        )

        runtime = endpoint.runtime_context()

        self.assertEqual(runtime, {})
        self.assertEqual(api.calls, [])

    def test_owner_manual_runtime_remains_available_after_circleci_source_selection(self):
        endpoint = knowledge_github.GitHubPipelineEndpoint(
            api=RecordingAPI({}),
            env={
                "GITHUB_REPOSITORY": "yohi/agent-compass",
                "GITHUB_REF": "refs/heads/master",
                "GITHUB_SHA": "a" * 40,
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_RUN_ID": "101",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_ACTOR": "yohi",
                "KNOWLEDGE_PIPELINE_SCHEDULER": "circleci",
                "KNOWLEDGE_PIPELINE_MODE": "autonomous",
                "KNOWLEDGE_PIPELINE_WORKFLOW_ID": "44",
            },
        )
        endpoint._local_head = mock.Mock(return_value="a" * 40)
        endpoint._git_output = mock.Mock(return_value="")
        endpoint._git_blob = mock.Mock(return_value="c" * 40)
        endpoint.get_run = mock.Mock(return_value={
            "workflow_id": 44,
            "path": ".github/workflows/knowledge-pipeline.yml",
            "head_branch": "master",
            "head_sha": "a" * 40,
            "event": "workflow_dispatch",
            "run_attempt": 1,
            "status": "in_progress",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
            "actor": {"login": "yohi"},
            "triggering_actor": {"login": "yohi"},
        })
        endpoint.get_attempt_jobs = mock.Mock(return_value={
            "jobs": [{"id": 303, "name": "curate", "status": "in_progress"}],
            "total_count": 1,
        })
        endpoint._scheduler_slot_has_prior_run = mock.Mock(return_value=False)
        control = {
            "master_sha": "a" * 40,
            "epoch": 3,
            "writer_authority": "pipeline",
            "pipeline_mode": "autonomous",
        }

        with mock.patch.object(
            knowledge_github.knowledge_pipeline, "load_live_control",
            return_value=control,
        ):
            runtime = endpoint.runtime_context()

        self.assertEqual(runtime.get("actor"), "yohi")
        self.assertEqual(runtime.get("workflow_id"), 44)
        self.assertIsNone(runtime.get("scheduler_slot"))
        self.assertEqual(runtime.get("scheduler_source"), "circleci")
        self.assertFalse(runtime.get("scheduler_slot_valid"))
        self.assertFalse(endpoint._scheduler_slot_has_prior_run.called)

    def test_semantic_recovery_runtime_requires_exact_running_job_and_readable_evidence(self):
        endpoint_type = self.require_endpoint()
        master_sha = "a" * 40
        jobs_path = (
            "repos/yohi/agent-compass/actions/runs/101/attempts/2/jobs"
            "?per_page=100&page=1"
        )
        run_path = "repos/yohi/agent-compass/actions/runs/101"
        run = {
            "id": 101,
            "workflow_id": 44,
            "path": ".github/workflows/knowledge-pipeline.yml",
            "head_branch": "master",
            "head_sha": master_sha,
            "event": "workflow_dispatch",
            "run_attempt": 2,
            "status": "in_progress",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
            "actor": {"login": "yohi"},
            "triggering_actor": {"login": "yohi"},
        }
        environment = {
            "GITHUB_REPOSITORY": "yohi/agent-compass",
            "GITHUB_REF": "refs/heads/master",
            "GITHUB_SHA": master_sha,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_RUN_ID": "101",
            "GITHUB_RUN_ATTEMPT": "2",
            "KNOWLEDGE_PIPELINE_WORKFLOW_ID": "44",
            "KNOWLEDGE_PIPELINE_MODE": "assisted",
        }
        control = {
            "master_sha": master_sha,
            "epoch": 3,
            "writer_authority": "pipeline",
            "pipeline_mode": "assisted",
            "control_blob_sha": "b" * 40,
        }

        def make_endpoint(job_name="semantic-recovery", status="in_progress",
                          read_error=None):
            response = {"total_count": 1, "jobs": [{
                "id": 303, "name": job_name, "status": status,
            }]}
            api = RecordingAPI({
                run_path: run,
                jobs_path: read_error or response,
            })
            endpoint = endpoint_type(api=api, env=environment)
            endpoint._local_head = mock.Mock(return_value=master_sha)
            endpoint._git_blob = mock.Mock(return_value="c" * 40)
            endpoint._git_output = mock.Mock(return_value="")
            return endpoint, api

        endpoint, api = make_endpoint()
        with mock.patch.object(
            knowledge_github.knowledge_pipeline, "load_live_control",
            return_value=control,
        ):
            runtime = endpoint.runtime_context(job_name="semantic-recovery")
        self.assertEqual(runtime.get("job_id"), 303, endpoint._runtime_denial_reason)
        self.assertIn(("GET", jobs_path, None), api.calls)

        for job_name, status in (
            ("curate", "in_progress"),
            ("semantic-recovery", "skipped"),
        ):
            with self.subTest(job_name=job_name, status=status):
                endpoint, _api = make_endpoint(job_name, status)
                with mock.patch.object(
                    knowledge_github.knowledge_pipeline, "load_live_control",
                    return_value=control,
                ):
                    self.assertEqual(
                        endpoint.runtime_context(job_name="semantic-recovery"), {},
                    )

        endpoint, _api = make_endpoint(read_error=RuntimeError("job read failed"))
        with mock.patch.object(
            knowledge_github.knowledge_pipeline, "load_live_control",
            return_value=control,
        ):
            self.assertEqual(
                endpoint.runtime_context(job_name="semantic-recovery"), {},
            )

    def test_semantic_recovery_reservation_uses_authenticated_batch_item_receipt(self):
        endpoint_type = self.require_endpoint()
        candidate = receipt_candidate()
        historical_authority = receipt_authority()
        context = {
            "evidence_digest": hashlib.sha256(
                canonical(candidate["evidence"]),
            ).hexdigest(),
            "context_digest": "c" * 64,
            "policy_identity": "d" * 64,
            "reservation_id": "b" * 64,
            "master_sha": "e" * 40,
            "workflow_blob_sha": "f" * 40,
            "control_epoch": 7,
        }
        receipt = decision_receipt(candidate)
        receipt_endpoint, pointer = publish_and_attest(
            receipt, ReceiptEndpoint(),
        )
        receipt_endpoint.committed_maintenance_bindings["e" * 40] = {
            "control_epoch": 7,
            "writer_authority": "pipeline",
            "pipeline_mode": "assisted",
            "workflow_blob_sha": "f" * 40,
            "policy_identity": "d" * 64,
        }
        runtime = {
            "master_sha": "a" * 40,
            "workflow_blob_sha": "c" * 40,
            "control_epoch": 7,
        }
        endpoint = endpoint_type(api=RecordingAPI({}), env={})
        endpoint._runtime_context = runtime
        endpoint.receipt_authority = mock.Mock(return_value=historical_authority)
        for name in (
            "get_comment", "get_issue", "find_comments", "get_run",
            "get_attempt_jobs", "committed_maintenance_issuer_binding",
        ):
            setattr(endpoint, name, getattr(receipt_endpoint, name))
        endpoint.get_receipt_step_log = (
            lambda run_id, attempt, job_id, step_name, _jobs:
            receipt_endpoint.get_step_log(run_id, attempt, job_id, step_name)
        )
        batch = {
            "control_epoch": 7,
            "items": [{
                "candidate_id": candidate["candidate_id"],
                "receipt_pointer": pointer,
                "receipt_sha256": pointer["receipt_sha256"],
                "revision_digest": revision_digest(candidate),
                "evidence_digest": context["evidence_digest"],
                "context_digest": context["context_digest"],
                "policy_identity": context["policy_identity"],
                "decision_kind": "CURATOR",
                "receipt_master_sha": receipt["master_sha"],
                "receipt_workflow_blob_sha": receipt["workflow_blob_sha"],
            }],
        }
        state_candidates = {candidate["candidate_id"]: candidate}
        unrelated_id = "1" * 64
        state = {
            "candidates": state_candidates,
            "attempts": {
                "b" * 64: {
                    "reservation_id": "b" * 64,
                    "candidate_id": candidate["candidate_id"],
                    "kind": "curator",
                    "status": "CONSUMED",
                    "provider": receipt["provider"],
                    "model": receipt["model"],
                },
                unrelated_id: {
                    "reservation_id": unrelated_id,
                    "candidate_id": candidate["candidate_id"],
                    "kind": "curator",
                    "status": "CONSUMED",
                    "provider": receipt["provider"],
                    "model": receipt["model"],
                },
            },
        }

        reservations = endpoint.semantic_recovery_reservations(
            batch, state, runtime["master_sha"], runtime["control_epoch"],
        )

        self.assertEqual(
            reservations,
            {candidate["candidate_id"]: ["b" * 64]},
        )

    def test_pipeline_snapshot_rejects_checkout_sha_mismatch_before_api_access(self):
        endpoint_type = self.require_endpoint()
        api = RecordingAPI({})
        endpoint = endpoint_type(
            api=api,
            env={
                "GITHUB_REPOSITORY": "yohi/agent-compass",
                "GITHUB_REF": "refs/heads/master",
                "GITHUB_SHA": "0" * 40,
            },
        )
        endpoint._runtime_context = {
            "repository": "yohi/agent-compass",
            "ref": "refs/heads/master",
            "master_sha": "0" * 40,
        }

        with self.assertRaisesRegex(ValueError, "pipeline_checkout_identity"):
            endpoint.pipeline_snapshot()

        self.assertEqual(api.calls, [])

    def test_curate_snapshot_restores_run_bound_candidate_evidence(self):
        endpoint_type = self.require_endpoint()
        endpoint = endpoint_type(api=RecordingAPI({}), env={})
        master_sha = endpoint._local_head()
        endpoint._runtime_context = {
            "master_sha": master_sha,
            "workflow_blob_sha": hashlib.sha1(b"workflow").hexdigest(),
            "control_epoch": 1,
            "run_id": 101,
            "run_attempt": 2,
        }
        git_blob = lambda _commit, path: hashlib.sha1(path.encode()).hexdigest()
        with mock.patch.object(endpoint, "_git_blob", side_effect=git_blob):
            base_context = endpoint.pipeline_snapshot()["context"]
        candidate = make_candidate()
        binding = make_context(candidate)
        binding["candidate_revision_digest"] = revision_digest(candidate)
        for field in (
            "context_digest", "policy_identity", "master_sha",
            "workflow_blob_sha", "control_epoch",
        ):
            binding[field] = base_context[field]
        source_row = binding["sources"][candidate["source_id"]]
        binding["source_context"] = [{
            "source_id": candidate["source_id"],
            "url": source_row["url"],
            "publisher": source_row["publisher"],
            "source_sha256": candidate["source_sha256"],
            "complete": True,
            "excerpt": (
                "Require signed requests and reject unauthenticated access "
                "in each workflow. Use least-privilege credentials and preserve "
                "the established approval boundary."
            ),
            "preceding_context": "",
            "following_context": "",
            "excerpt_truncated": False,
        }]
        payload = {
            "schema_version": 1,
            "repository": knowledge_github.REPOSITORY,
            "run_id": 101,
            "run_attempt": 2,
            "master_sha": base_context["master_sha"],
            "workflow_blob_sha": base_context["workflow_blob_sha"],
            "control_epoch": base_context["control_epoch"],
            "context_digest": base_context["context_digest"],
            "policy_identity": base_context["policy_identity"],
            "candidate_contexts": {candidate["candidate_id"]: binding},
        }

        with tempfile.TemporaryDirectory() as temporary:
            endpoint.stage = "curate"
            endpoint.candidate_handoff_path = Path(temporary) / "handoff.json"
            knowledge_github._write_candidate_handoff(
                endpoint.candidate_handoff_path, payload,
            )

            with mock.patch.object(endpoint, "_git_blob", side_effect=git_blob):
                restored = endpoint.pipeline_snapshot()["context"]

        self.assertEqual(
            restored["candidate_contexts"].get(candidate["candidate_id"]),
            binding,
        )

    def test_provider_bundle_wires_existing_curator_and_typed_callbacks(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})

        providers = knowledge_github.build_providers(endpoint, env={})

        self.assertIs(providers["curate"], knowledge_curator.curate)
        self.assertIs(providers["fetch_source"].__self__, endpoint)
        self.assertIs(
            providers["fetch_source"].__func__,
            endpoint.fetch_source.__func__,
        )
        self.assertEqual(providers["curator_provider"].routes, [])
        self.assertTrue(callable(providers["maintain"]))
        self.assertTrue(callable(providers["discover_candidates"]))

    def test_policy_identity_binds_extractor_and_applicability_implementation(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})
        endpoint._runtime_context = {
            "master_sha": endpoint._local_head(), "workflow_blob_sha": "f" * 40,
            "control_epoch": 7, "run_id": 101, "run_attempt": 1,
        }
        def blobs(changed):
            return lambda _commit, path: hashlib.sha256(
                (path + ("-changed" if path == changed else "")).encode(),
            ).hexdigest()[:40]
        with mock.patch.object(endpoint, "_git_blob", side_effect=blobs(None)):
            initial = endpoint.pipeline_snapshot()["context"]["policy_identity"]
        for name in ("knowledge_extractor.py", "knowledge_applicability.py", "maintenance.py",
                     "registry/maintenance.json"):
            with self.subTest(name=name), mock.patch.object(endpoint, "_git_blob", side_effect=blobs(name)):
                self.assertNotEqual(initial, endpoint.pipeline_snapshot()["context"]["policy_identity"])

    def test_historical_policy_binding_uses_same_committed_paths_and_fails_closed(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})
        master = endpoint._local_head()
        blobs = {
            path: hashlib.sha256(path.encode()).hexdigest()[:40]
            for path in knowledge_github._POLICY_PATHS
        }
        endpoint._runtime_context = {
            "master_sha": master,
            "workflow_blob_sha": blobs[".github/workflows/knowledge-pipeline.yml"],
            "control_epoch": 7, "run_id": 101, "run_attempt": 1,
        }
        entries = {path: ("100644", "blob", sha) for path, sha in blobs.items()}
        with mock.patch.object(endpoint, "_git_tree_entries", return_value=entries) as tree:
            binding = endpoint.committed_receipt_policy_binding(master)
            self.assertEqual(binding, {
                "workflow_blob_sha": blobs[".github/workflows/knowledge-pipeline.yml"],
                "policy_identity": hashlib.sha256(canonical(blobs)).hexdigest(),
            })
            self.assertEqual(endpoint.committed_receipt_policy_binding(master), binding)
            tree.assert_called_once_with(master)
        def committed_blob(commit, path):
            self.assertEqual(commit, master)
            return blobs.get(path, hashlib.sha256(path.encode()).hexdigest()[:40])
        with mock.patch.object(endpoint, "_git_blob", side_effect=committed_blob):
            current = endpoint.pipeline_snapshot()["context"]
        self.assertEqual(current["policy_identity"], binding["policy_identity"])
        self.assertEqual(current["workflow_blob_sha"], binding["workflow_blob_sha"])
        bad_entries = dict(entries)
        del bad_entries["knowledge_curator.py"]
        with mock.patch.object(endpoint, "_git_tree_entries", return_value=bad_entries):
            with self.assertRaisesRegex(ValueError, "historical_policy_unavailable"):
                endpoint.committed_receipt_policy_binding("b" * 40)

    def test_extractor_provider_requires_free_flag_valid_key_and_non_pr_event(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})
        for env in (
            {"GEMINI_API_KEY": "fixture"},
            {"GEMINI_API_KEY": "bad\nkey", "GEMINI_FREE_TIER_CONFIRMED": "true"},
            {"GEMINI_API_KEY": "fixture", "GEMINI_FREE_TIER_CONFIRMED": "true",
             "GITHUB_EVENT_NAME": "pull_request"},
        ):
            with self.subTest(env=env):
                self.assertIsNone(knowledge_github.build_providers(endpoint, env=env).get("extract"))
        providers = knowledge_github.build_providers(endpoint, env={
            "GEMINI_API_KEY": "fixture", "GEMINI_FREE_TIER_CONFIRMED": "true",
            "GITHUB_EVENT_NAME": "schedule",
        })
        self.assertTrue(callable(providers.get("extract")))

    def test_maintenance_provider_publishes_only_a_canonical_typed_receipt(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})
        providers = knowledge_github.build_providers(endpoint, env={})
        candidate = {"candidate_id": "1" * 64}
        observation = {"observation_id": "2" * 64}
        context = {"context_digest": "3" * 64}
        authority = {"issue_number": 42}
        expected_receipt = {"kind": "MAINTENANCE"}
        expected_pointer = {"issue_number": 42, "comment_id": 99}

        with (
            mock.patch(
                "knowledge_domains.maintenance_receipt",
                return_value=expected_receipt,
            ) as make_receipt,
            mock.patch(
                "knowledge_state.publish_receipt",
                return_value=expected_pointer,
            ) as publish_receipt,
        ):
            result = providers["maintain"](
                candidate, observation, context, object(), endpoint, None, authority,
            )

        self.assertEqual(result, {
            "candidate": candidate,
            "pointer": expected_pointer,
        })
        make_receipt.assert_called_once_with(
            candidate, observation, context, authority,
        )
        publish_receipt.assert_called_once_with(
            expected_receipt, endpoint, authority,
        )

    def test_discovery_provider_supplies_verified_excerpt_to_curator_context(self):
        endpoint_type = self.require_endpoint()
        candidate = make_candidate()
        candidate["state"] = "DISCOVERED"
        index = {
            "id": "fixture-index",
            "url": "https://fixture.example/docs",
            "format": "text",
            "publisher": "Fixture",
            "target": "codex",
            "prefixes": ["/"],
            "model_prefixes": ["gpt"],
        }
        candidate["proposed"].update({
            "index": index["id"],
            "source_url": index["url"],
        })
        context = make_context(candidate)
        context["candidate_contexts"] = {}
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={},
            source_fetcher=lambda source, hosts: (
                "Require signed requests and reject unauthenticated access "
                "in each workflow. Use least-privilege credentials and preserve "
                "the established approval boundary.",
                "text",
                source["url"],
            ),
        )
        providers = knowledge_github.build_providers(endpoint, env={})

        with (
            mock.patch.object(discovery, "load_indexes", return_value={
                index["id"]: index,
            }),
            mock.patch.object(discovery, "extract", return_value={
                "one": ("model-mention", "gpt-7"),
            }),
            mock.patch.object(
                knowledge_domains, "discover_candidates",
                return_value=[candidate],
            ),
        ):
            discovered = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
            )

        self.assertEqual(len(discovered), 1)
        self.assertEqual(discovered[0]["state"], "VALIDATED")
        bound = context["candidate_contexts"][candidate["candidate_id"]]
        self.assertEqual(
            bound["observed_candidates"][index["id"]][
                discovery.identity("model-mention", "gpt-7")
            ],
            ["model-mention", "gpt-7"],
        )
        canonical(bound["observed_candidates"])
        self.assertEqual(bound["verified_evidence"], candidate["evidence"])
        self.assertEqual(
            bound["evidence_digest"],
            hashlib.sha256(canonical(candidate["evidence"])).hexdigest(),
        )
        self.assertIn("source_context", bound)
        self.assertIn(
            candidate["provenance"]["source_snapshot"]["sha256"],
            json.dumps(bound["source_context"]),
        )
        mismatched = json.loads(json.dumps(candidate))
        mismatched["evidence"][0]["source_sha256"] = "0" * 64
        with (
            mock.patch.object(discovery, "load_indexes", return_value={index["id"]: index}),
            mock.patch.object(discovery, "extract", return_value={}),
            mock.patch.object(knowledge_domains, "discover_candidates", return_value=[mismatched]),
        ):
            self.assertEqual(
                providers["discover_candidates"]({"context": context}, "2026-12-05"),
                [],
            )

    def test_saved_registration_without_current_index_never_fetches_proposed_url(self):
        endpoint_type = self.require_endpoint()
        saved = make_candidate(candidate_id="d" * 64)
        saved.update({
            "type": "SOURCE_REGISTER",
            "state": "VALIDATED",
        })
        saved["proposed"].update({
            "index": "removed-index",
            "candidate_kind": "link",
            "candidate_value": "https://fixture.example/old-link",
            "source_url": "https://fixture.example/old-link",
            "source_id": "discovered-source",
        })
        context = make_context(saved)
        context["candidate_contexts"] = {}
        fetched = []
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={},
            source_fetcher=lambda source, _hosts: (
                fetched.append(source["url"]) or ("old content", "text", source["url"])
            ),
        )
        providers = knowledge_github.build_providers(endpoint, env={})

        with mock.patch.object(discovery, "load_indexes", return_value={}):
            resumed = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[(1, saved)],
            )

        self.assertEqual(resumed, [])
        self.assertEqual(fetched, [])
        self.assertNotIn(saved["candidate_id"], context["candidate_contexts"])

    def test_saved_registration_rebinds_exact_current_index_without_rewrite(self):
        endpoint_type = self.require_endpoint()
        seed = make_candidate()
        context = make_context(seed)
        index_id = seed["source_id"]
        index_url = context["sources"][index_id]["url"]
        linked_url = index_url.rstrip("/") + "/guide"
        index_text = context["source_snapshots"][index_id]["normalized_content"]
        index = {
            "id": index_id,
            "url": index_url,
            "format": "text",
            "publisher": context["sources"][index_id]["publisher"],
            "target": seed["target"],
            "prefixes": ["/"],
            "model_prefixes": ["gpt"],
        }
        saved = knowledge_domains._registration_candidate(
            index=index,
            observation={
                "id": index_id,
                "normalized_content": index_text,
                "complete": True,
                "final_url": index_url,
                "sha256": knowledge_github.compass.digest(index_text),
                "checked_at": "2026-12-05T00:00:00Z",
            },
            text=index_text,
            kind="SOURCE_REGISTER",
            value=linked_url,
            target_id=seed["target"],
            target_name=context["targets"][seed["target"]]["name"],
            source_id="discovered-saved-source",
            source_url=linked_url,
            registry_digest="1" * 64,
        )
        saved["state"] = "VALIDATED"
        saved = knowledge_github.validate_candidate(saved)
        before = json.dumps(saved, sort_keys=True)
        revision = revision_digest(saved)
        context["candidate_contexts"] = {}
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={},
            source_fetcher=lambda source, _hosts: (
                index_text, "text", source["url"],
            ),
        )
        providers = knowledge_github.build_providers(endpoint, env={})

        with (
            mock.patch.object(discovery, "load_indexes", return_value={index_id: index}),
            mock.patch.object(
                discovery, "extract",
                return_value={discovery.identity("link", linked_url): ("link", linked_url)},
            ),
            mock.patch.object(knowledge_domains, "discover_candidates", return_value=[]),
        ):
            admitted = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[(1, saved)],
            )

        self.assertEqual(admitted, [])
        self.assertEqual(json.dumps(saved, sort_keys=True), before)
        self.assertEqual(revision_digest(saved), revision)
        binding = context["candidate_contexts"][saved["candidate_id"]]
        self.assertEqual(binding["verified_evidence"], saved["evidence"])
        self.assertEqual(
            binding["candidate_revision_digest"], revision,
        )
        changed_evidence = json.loads(json.dumps(saved))
        changed_evidence["evidence"][0]["source_sha256"] = "0" * 64
        with (
            mock.patch.object(discovery, "load_indexes", return_value={index_id: index}),
            mock.patch.object(
                discovery, "extract",
                return_value={discovery.identity("link", linked_url): ("link", linked_url)},
            ),
            mock.patch.object(knowledge_domains, "discover_candidates", return_value=[]),
        ):
            providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[(1, changed_evidence)],
            )
        self.assertNotIn(saved["candidate_id"], context["candidate_contexts"])

    def test_saved_registration_rejects_changed_target_scope(self):
        endpoint_type = self.require_endpoint()
        seed = make_candidate()
        context = make_context(seed)
        index_id = seed["source_id"]
        index_url = context["sources"][index_id]["url"]
        linked_url = index_url.rstrip("/") + "/guide"
        index_text = context["source_snapshots"][index_id]["normalized_content"]
        index = {
            "id": index_id, "url": index_url, "format": "text",
            "publisher": context["sources"][index_id]["publisher"],
            "target": seed["target"], "prefixes": ["/"],
            "model_prefixes": ["gpt"],
        }
        saved = knowledge_domains._registration_candidate(
            index=index,
            observation={
                "id": index_id, "normalized_content": index_text,
                "complete": True, "final_url": index_url,
                "sha256": knowledge_github.compass.digest(index_text),
                "checked_at": "2026-12-05T00:00:00Z",
            },
            text=index_text, kind="SOURCE_REGISTER", value=linked_url,
            target_id=seed["target"],
            target_name=context["targets"][seed["target"]]["name"],
            source_id="discovered-saved-source", source_url=linked_url,
            registry_digest="1" * 64,
        )
        saved["state"] = "VALIDATED"
        saved["proposed"]["target_id"] = "different-target"
        saved["proposed"]["target_name"] = "Different target"
        saved = knowledge_github.validate_candidate(saved)
        context["candidate_contexts"] = {}
        endpoint = endpoint_type(
            api=RecordingAPI({}), env={},
            source_fetcher=lambda source, _hosts: (
                index_text, "text", source["url"],
            ),
        )
        providers = knowledge_github.build_providers(endpoint, env={})

        with (
            mock.patch.object(discovery, "load_indexes", return_value={index_id: index}),
            mock.patch.object(
                discovery, "extract",
                return_value={discovery.identity("link", linked_url): ("link", linked_url)},
            ),
            mock.patch.object(knowledge_domains, "discover_candidates", return_value=[]),
        ):
            providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[(1, saved)],
            )

        self.assertNotIn(saved["candidate_id"], context["candidate_contexts"])

    def test_saved_registration_component_publishes_no_partial_binding(self):
        endpoint_type = self.require_endpoint()
        seed = make_candidate()
        context = make_context(seed)
        index_id = seed["source_id"]
        index_url = context["sources"][index_id]["url"]
        linked_url = index_url.rstrip("/") + "/guide"
        text = "The official docs list gpt-7 and link to this guide."
        index, observation = self._registration_index_observation(
            seed, context, index_id, index_url, text,
        )
        parent = knowledge_domains._registration_candidate(
            index=index, observation=observation, text=text,
            kind="SOURCE_REGISTER", value=linked_url,
            target_id=seed["target"],
            target_name=context["targets"][seed["target"]]["name"],
            source_id="discovered-parent-source", source_url=linked_url,
            registry_digest="1" * 64,
        )
        child = knowledge_domains._registration_candidate(
            index=index, observation=observation, text=text,
            kind="MODEL_REGISTER", value="gpt-7",
            target_id=seed["target"], target_name="wrong-current-name",
            source_id="discovered-child-source", source_url=linked_url,
            source_candidate_id=parent["candidate_id"],
            registry_digest="1" * 64,
        )
        for candidate in (parent, child):
            candidate["state"] = "VALIDATED"
            knowledge_github.validate_candidate(candidate)
        endpoint = endpoint_type(
            api=RecordingAPI({}), env={},
            source_fetcher=lambda source, _hosts: (
                text, "text", source["url"],
            ),
        )
        providers = knowledge_github.build_providers(endpoint, env={})
        pairs = {
            discovery.identity("link", linked_url): ("link", linked_url),
            discovery.identity("model-mention", "gpt-7"): ("model-mention", "gpt-7"),
        }

        with (
            mock.patch.object(discovery, "load_indexes", return_value={index_id: index}),
            mock.patch.object(discovery, "extract", return_value=pairs),
            mock.patch.object(knowledge_domains, "discover_candidates", return_value=[]),
        ):
            admitted = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[(1, parent), (1, child)],
            )

        self.assertEqual(admitted, [])
        self.assertNotIn(parent["candidate_id"], context["candidate_contexts"])
        self.assertNotIn(child["candidate_id"], context["candidate_contexts"])

    def test_discovery_resumes_all_registration_candidate_types(self):
        endpoint_type = self.require_endpoint()
        seed = make_candidate()
        context = make_context(seed)
        index_id = seed["source_id"]
        index_url = context["sources"][index_id]["url"]
        linked_url = index_url.rstrip("/") + "/guide"
        text = (
            "The guide lists gpt-7 and states that gpt-8 is generally available. "
            "This synthetic official documentation provides enough surrounding "
            "content to verify the exact excerpt and linked registration evidence."
        )
        index, observation = self._registration_index_observation(
            seed, context, index_id, index_url, text,
        )
        parent = knowledge_domains._registration_candidate(
            index=index, observation=observation, text=text,
            kind="SOURCE_REGISTER", value=linked_url,
            target_id=seed["target"],
            target_name=context["targets"][seed["target"]]["name"],
            source_id="discovered-source", source_url=linked_url,
            registry_digest="1" * 64,
        )
        registered_model = knowledge_domains._registration_candidate(
            index=index, observation=observation, text=text,
            kind="MODEL_REGISTER", value="gpt-7",
            target_id="gpt-7",
            target_name="gpt-7",
            source_id="discovered-model", source_url=linked_url,
            registry_digest="1" * 64,
        )
        context["targets"]["gpt-8"] = {
            "id": "gpt-8", "kind": "model", "name": "GPT-8",
            "lifecycle": {"status": "preview"},
        }
        lifecycle_target = context["targets"]["gpt-8"]
        lifecycle = knowledge_domains._registration_candidate(
            index=index, observation=observation, text=text,
            kind="MODEL_LIFECYCLE_UPDATE", value="gpt-8",
            target_id="gpt-8", target_name=lifecycle_target["name"],
            source_id="discovered-lifecycle", source_url=linked_url,
            registry_digest="1" * 64,
            assessment_target="gpt-8",
            expected_record_digest=hashlib.sha256(
                canonical(lifecycle_target),
            ).hexdigest(),
            lifecycle="stable", evidence_quote="gpt-8 is generally available",
        )
        candidates = (parent, registered_model, lifecycle)
        states = ("READY", "RECOVERABLE", "VALIDATED")
        serialized_before = {}
        for candidate, state in zip(candidates, states):
            candidate["state"] = state
            knowledge_github.validate_candidate(candidate)
            serialized_before[candidate["candidate_id"]] = json.dumps(
                candidate, sort_keys=True,
            )
        fetched = []

        def fetch(source, _hosts):
            fetched.append(source["url"])
            if source["url"] == index_url:
                return text, "text", index_url
            return text, "text", source["url"]

        endpoint = endpoint_type(api=RecordingAPI({}), env={}, source_fetcher=fetch)
        providers = knowledge_github.build_providers(endpoint, env={})
        pairs = {
            discovery.identity("link", linked_url): ("link", linked_url),
            discovery.identity("model-mention", "gpt-7"): ("model-mention", "gpt-7"),
            discovery.identity("model-mention", "gpt-8"): ("model-mention", "gpt-8"),
        }
        with (
            mock.patch.object(discovery, "load_indexes", return_value={index_id: index}),
            mock.patch.object(discovery, "extract", return_value=pairs),
            mock.patch.object(knowledge_domains, "discover_candidates", return_value=[]),
        ):
            admitted = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[
                    (0, parent), (1, registered_model), (2, lifecycle),
                ],
            )

        self.assertEqual(admitted, [])
        self.assertEqual(fetched, [index_url, linked_url])
        for candidate in candidates:
            self.assertEqual(
                json.dumps(candidate, sort_keys=True),
                serialized_before[candidate["candidate_id"]],
            )
            self.assertEqual(
                context["candidate_contexts"][candidate["candidate_id"]][
                    "verified_evidence"
                ],
                candidate["evidence"],
            )

    def test_discovery_materializes_and_resumes_generated_model_registration(self):
        endpoint_type = self.require_endpoint()
        context = make_shared_context()
        index_id = "codex-harness"
        index_url = context["sources"][index_id]["url"]
        linked_url = index_url.rstrip("/") + "/gpt-7-guide"
        text = (
            "The official documentation identifies gpt-7 as an available "
            "model and links to the official guide for current registration "
            "details. Additional context verifies its model identity."
        )
        raw_html = (
            "<html><body><p>The official documentation identifies gpt-7 "
            "as an available model and links to the "
            f"<a href=\"{linked_url}\">official guide</a> for current "
            "registration details. Additional context verifies its model "
            "identity.</p></body></html>"
        )
        index = {
            "id": index_id,
            "url": index_url,
            "format": "html",
            "publisher": context["sources"][index_id]["publisher"],
            "target": "codex",
            "prefixes": ["/"],
            "model_prefixes": ["gpt-"],
        }
        context["candidate_contexts"] = {}
        fetched = []

        def fetch(source, _hosts):
            fetched.append(source["url"])
            return raw_html, "html", source["url"]

        endpoint = endpoint_type(
            api=RecordingAPI({}), env={}, source_fetcher=fetch,
        )
        providers = knowledge_github.build_providers(endpoint, env={})

        def discover_once(resume_candidates=()):
            with (
                mock.patch.object(discovery, "load_indexes", return_value={
                    index_id: index,
                }),
            ):
                return providers["discover_candidates"](
                    {"context": context}, "2026-12-05",
                    resume_candidates=resume_candidates,
                )

        generated = discover_once()
        by_type = {candidate["type"]: candidate for candidate in generated}
        self.assertEqual(
            set(by_type), {"SOURCE_REGISTER", "MODEL_REGISTER"},
        )
        source_candidate = by_type["SOURCE_REGISTER"]
        model_candidate = by_type["MODEL_REGISTER"]
        self.assertEqual(model_candidate["target"], "codex")
        self.assertEqual(model_candidate["proposed"]["target_id"], "gpt-7")
        self.assertEqual(model_candidate["proposed"]["target_name"], "gpt-7")
        self.assertEqual(
            model_candidate["dependencies"], [source_candidate["candidate_id"]],
        )
        self.assertEqual(
            set(context["candidate_contexts"]),
            {source_candidate["candidate_id"], model_candidate["candidate_id"]},
        )
        self.assertEqual(fetched, [index_url, linked_url])

        saved = [json.loads(json.dumps(candidate)) for candidate in generated]
        for candidate in saved:
            candidate["state"] = "RECOVERABLE"
            knowledge_github.validate_candidate(candidate)
        saved_before = {
            candidate["candidate_id"]: json.dumps(candidate, sort_keys=True)
            for candidate in saved
        }
        context["candidate_contexts"].clear()
        context.pop("source_snapshots", None)
        context.pop("registration_snapshots", None)
        fetched.clear()
        resumed = discover_once([(1, candidate) for candidate in saved])

        self.assertEqual(resumed, [])
        self.assertEqual(fetched, [index_url, linked_url])
        self.assertEqual(
            set(context["candidate_contexts"]),
            {candidate["candidate_id"] for candidate in saved},
        )
        for candidate in saved:
            self.assertEqual(
                json.dumps(candidate, sort_keys=True),
                saved_before[candidate["candidate_id"]],
            )
            self.assertEqual(
                context["candidate_contexts"][candidate["candidate_id"]][
                    "verified_evidence"
                ],
                candidate["evidence"],
            )

    def test_saved_registration_requires_currently_observed_link(self):
        endpoint_type = self.require_endpoint()
        context = make_shared_context()
        index_id = "codex-harness"
        index_url = context["sources"][index_id]["url"]
        unobserved_link = index_url.rstrip("/") + "/gpt-7-unseen"
        text = (
            "The official documentation confirms gpt-7 is now generally "
            "available and provides current lifecycle evidence for this model."
        )
        context["targets"]["gpt-7"] = {
            "id": "gpt-7", "kind": "model", "name": "GPT-7",
            "lifecycle": {"status": "preview"},
        }
        index = {
            "id": index_id,
            "url": index_url,
            "format": "text",
            "publisher": context["sources"][index_id]["publisher"],
            "target": "codex",
            "prefixes": ["/"],
            "model_prefixes": ["gpt-"],
        }
        observation = {
            "id": index_id,
            "normalized_content": text,
            "complete": True,
            "final_url": index_url,
            "sha256": knowledge_github.compass.digest(text),
            "checked_at": "2026-12-05T00:00:00Z",
            "candidates": [("model-mention", "gpt-7")],
        }
        with mock.patch.object(discovery, "load_indexes", return_value={
            index_id: index,
        }):
            generated = knowledge_domains.discover_candidates(
                {index_id: index}, [observation], {
                    "sources": context["sources"],
                    "targets": context["targets"],
                    "practices": context["practices"],
                },
            )
        saved = next(
            candidate for candidate in generated
            if candidate["type"] == "MODEL_LIFECYCLE_UPDATE"
        )
        saved["state"] = "RECOVERABLE"
        saved["proposed"]["source_url"] = unobserved_link
        knowledge_github.validate_candidate(saved)
        context["candidate_contexts"] = {}
        fetched = []
        endpoint = endpoint_type(
            api=RecordingAPI({}), env={},
            source_fetcher=lambda source, _hosts: (
                fetched.append(source["url"]) or
                (text, "text", source["url"])
            ),
        )
        providers = knowledge_github.build_providers(endpoint, env={})
        with (
            mock.patch.object(discovery, "load_indexes", return_value={
                index_id: index,
            }),
        ):
            providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[(1, saved)],
            )

        self.assertEqual(fetched, [index_url])
        self.assertNotIn(saved["candidate_id"], context["candidate_contexts"])

    def test_cli_handoff_isolates_invalid_component_from_independent_groups(self):
        candidate_a = make_candidate(
            candidate_id="a" * 64,
            kind="PRACTICE_UPDATE",
            practice_id="BP-003",
            expected_record_digest="8" * 64,
        )
        invalid = make_candidate(candidate_id="b" * 64)
        candidate_c = make_candidate(candidate_id="c" * 64)
        candidates = [candidate_a, invalid, candidate_c]
        invalid["dependencies"] = ["d" * 64]
        terminal_same_record = make_candidate(
            candidate_id="9" * 64,
            kind="PRACTICE_UPDATE",
            practice_id="BP-003",
            expected_record_digest="7" * 64,
        )
        terminal_same_record["state"] = "MERGED"
        incomplete_parent = make_candidate(candidate_id="d" * 64)
        incomplete_child = make_candidate(
            candidate_id="e" * 64,
            dependencies=[incomplete_parent["candidate_id"]],
        )
        historical_cycle = make_candidate(candidate_id="f" * 64)
        historical_cycle["dependencies"] = [historical_cycle["candidate_id"]]
        state_candidates = candidates + [terminal_same_record,
            incomplete_parent, incomplete_child, historical_cycle,
        ]
        shared = make_shared_context()
        bindings = {}
        for candidate in candidates + [incomplete_child]:
            binding = make_context(candidate)
            binding.update({
                key: shared[key] for key in (
                    "context_digest", "policy_identity", "master_sha",
                    "workflow_blob_sha", "control_epoch",
                )
            })
            binding["candidate_revision_digest"] = revision_digest(candidate)
            binding["candidate_reobservation_digest"] = (
                knowledge_pipeline._reobservation_digest(candidate)
            )
            source = binding["sources"][candidate["source_id"]]
            snapshot = binding["source_snapshots"][candidate["source_id"]]
            locator = candidate["evidence"][0]["locator"]
            binding["source_context"] = [{
                "source_id": candidate["source_id"],
                "url": source["url"],
                "publisher": source["publisher"],
                "source_sha256": candidate["source_sha256"],
                "complete": True,
                "excerpt": snapshot["normalized_content"][
                    locator["start"]:locator["end"]
                ],
                "preceding_context": "",
                "following_context": "",
                "excerpt_truncated": False,
            }]
            bindings[candidate["candidate_id"]] = binding

        state = {"candidates": {
            candidate["candidate_id"]: candidate for candidate in state_candidates
        }}
        runtime = {"run_id": 101, "run_attempt": 2}
        endpoint = mock.Mock()
        endpoint.root = None
        endpoint._discovery_group_order = ()
        endpoint.runtime_context.return_value = runtime
        endpoint._pipeline_context = None
        store = mock.Mock()
        store.load.return_value = ("a" * 40, state)
        pipeline_result = {"status": "MAINTENANCE_STAGED"}
        environment = {
            "KNOWLEDGE_PIPELINE_MODE": "assisted",
            "KNOWLEDGE_PIPELINE_DEADLINE_MONOTONIC": "9999999999",
            "GITHUB_RUN_ID": "101",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        output = io.StringIO()

        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            runner_temp = Path(temporary) / "runner-temp"
            checkout.mkdir()
            runner_temp.mkdir()
            environment["RUNNER_TEMP"] = str(runner_temp)
            endpoint.root = checkout

            def run_pipeline(*args, **kwargs):
                endpoint._pipeline_context = {
                    **shared, "candidate_contexts": bindings,
                }
                return pipeline_result

            payload = {
                "schema_version": 1,
                "repository": knowledge_github.REPOSITORY,
                "run_id": runtime["run_id"],
                "run_attempt": runtime["run_attempt"],
                **{key: shared[key] for key in (
                    "master_sha", "workflow_blob_sha", "control_epoch",
                    "context_digest", "policy_identity",
                )},
                "candidate_contexts": {
                    candidate_a["candidate_id"]: bindings[
                        candidate_a["candidate_id"]
                    ],
                    candidate_c["candidate_id"]: bindings[
                        candidate_c["candidate_id"]
                    ],
                },
            }
            capacity = len(canonical(payload)) + 1
            output_path = runner_temp / "agent-compass-knowledge-101-2.json"

            with (
                mock.patch.dict(os.environ, environment, clear=False),
                mock.patch.object(
                    knowledge_github, "GitHubPipelineEndpoint",
                    return_value=endpoint,
                ),
                mock.patch.object(
                    knowledge_github.knowledge_state, "GitStateBackend",
                    return_value=store,
                ),
                mock.patch.object(
                    knowledge_github, "build_providers", return_value={},
                ),
                mock.patch.object(
                    knowledge_github.knowledge_pipeline, "run",
                    side_effect=run_pipeline,
                ),
                mock.patch.object(
                    knowledge_github, "_HANDOFF_MAX_BYTES", capacity,
                ),
                redirect_stdout(output),
            ):
                result = knowledge_github.main(["--stage", "maintenance"])

            self.assertEqual(result, 0, output.getvalue())
            restored = knowledge_github._read_candidate_handoff(
                output_path, shared, runtime,
            )

        self.assertEqual(
            set(restored),
            {candidate_a["candidate_id"], candidate_c["candidate_id"]},
        )
        self.assertEqual(
            set(pipeline_result["handoff_held_candidate_ids"]),
            {invalid["candidate_id"], incomplete_child["candidate_id"]},
        )
        self.assertEqual(
            {row["candidate_id"]: row["reason"]
             for row in pipeline_result["handoff_holds"]},
            {
                invalid["candidate_id"]: "handoff_dependency_invalid",
                incomplete_child["candidate_id"]: "handoff_dependency_invalid",
            },
        )

    def test_discovery_caches_failed_link_fetch_for_same_run(self):
        endpoint_type = self.require_endpoint()
        seed = make_candidate()
        context = make_context(seed)
        index_id = seed["source_id"]
        index_url = context["sources"][index_id]["url"]
        linked_url = index_url.rstrip("/") + "/guide"
        text = (
            "Official documentation identifies gpt-7 and gpt-8 as separate "
            "models and describes their supported registration and lifecycle "
            "details for developers using these products."
        )
        digest = knowledge_github.compass.digest(text)
        index = {
            "id": index_id, "url": index_url, "format": "text",
            "publisher": context["sources"][index_id]["publisher"],
            "target": seed["target"], "prefixes": ["/"],
            "model_prefixes": ["gpt"],
        }
        candidates = [
            knowledge_domains._registration_candidate(
                index=index,
                observation={
                    "id": index_id, "normalized_content": text,
                    "complete": True, "final_url": index_url,
                    "sha256": digest, "checked_at": "2026-12-05T00:00:00Z",
                },
                text=text, kind="MODEL_REGISTER", value=model,
                target_id=model,
                target_name=model,
                source_id=f"discovered-{model}",
                source_url=linked_url,
                registry_digest="1" * 64,
            )
            for model in ("gpt-7", "gpt-8")
        ]
        for candidate in candidates:
            candidate["state"] = "DISCOVERED"
            knowledge_github.validate_candidate(candidate)
        fetched = []

        def fetch(source, _hosts):
            fetched.append(source["url"])
            if source["url"] == index_url:
                return text, "text", index_url
            raise ValueError("synthetic unavailable linked page")

        endpoint = endpoint_type(api=RecordingAPI({}), env={}, source_fetcher=fetch)
        providers = knowledge_github.build_providers(endpoint, env={})
        pairs = {
            discovery.identity("link", linked_url): ("link", linked_url),
            **{
                discovery.identity("model-mention", model): (
                    "model-mention", model,
                )
                for model in ("gpt-7", "gpt-8")
            },
        }
        with (
            mock.patch.object(discovery, "load_indexes", return_value={index_id: index}),
            mock.patch.object(discovery, "extract", return_value=pairs),
            mock.patch.object(
                knowledge_domains, "discover_candidates", return_value=candidates,
            ),
        ):
            admitted = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
            )

        self.assertEqual(admitted, [])
        self.assertEqual(fetched, [index_url, linked_url])

    def test_discovery_stops_link_fetches_after_shared_byte_cap_is_exceeded(self):
        endpoint_type = self.require_endpoint()
        seed = make_candidate()
        context = make_context(seed)
        index_id = seed["source_id"]
        index_url = context["sources"][index_id]["url"]
        linked_urls = [
            index_url.rstrip("/") + "/guide-a",
            index_url.rstrip("/") + "/guide-b",
        ]
        text = (
            "Official documentation lists gpt-7 and provides enough surrounding "
            "synthetic content to validate registration evidence."
        )
        digest = knowledge_github.compass.digest(text)
        index = {
            "id": index_id, "url": index_url, "format": "text",
            "publisher": context["sources"][index_id]["publisher"],
            "target": seed["target"], "prefixes": ["/"],
            "model_prefixes": ["gpt"],
        }
        observation = {
            "id": index_id, "normalized_content": text, "complete": True,
            "final_url": index_url, "sha256": digest,
            "checked_at": "2026-12-05T00:00:00Z",
        }
        candidates = []
        for position, linked_url in enumerate(linked_urls):
            candidate = knowledge_domains._registration_candidate(
                index=index, observation=observation, text=text,
                kind="SOURCE_REGISTER", value=linked_url,
                target_id=seed["target"],
                target_name=context["targets"][seed["target"]]["name"],
                source_id=f"oversize-source-{position}",
                source_url=linked_url, registry_digest="1" * 64,
            )
            candidate["state"] = "VALIDATED"
            knowledge_github.validate_candidate(candidate)
            candidates.append(candidate)
        fetched = []

        def fetch(source, _hosts):
            fetched.append(source["url"])
            if source["url"] == index_url:
                return text, "text", index_url
            return b"x" * (32 * 1024 * 1024 + 1), "text", source["url"]

        endpoint = endpoint_type(api=RecordingAPI({}), env={}, source_fetcher=fetch)
        providers = knowledge_github.build_providers(endpoint, env={})
        pairs = {
            discovery.identity("link", linked_url): ("link", linked_url)
            for linked_url in linked_urls
        }
        with (
            mock.patch.object(discovery, "load_indexes", return_value={index_id: index}),
            mock.patch.object(discovery, "extract", return_value=pairs),
            mock.patch.object(knowledge_domains, "discover_candidates", return_value=[]),
        ):
            admitted = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
                resume_candidates=[(1, candidate) for candidate in candidates],
            )

        self.assertEqual(admitted, [])
        self.assertEqual(len(fetched), 2)
        self.assertEqual(fetched[0], index_url)
        self.assertIn(fetched[1], linked_urls)
        self.assertNotIn(
            candidates[0]["candidate_id"], context["candidate_contexts"],
        )
        self.assertNotIn(
            candidates[1]["candidate_id"], context["candidate_contexts"],
        )

    def test_discovery_provider_binds_linked_document_as_separate_evidence(self):
        endpoint_type = self.require_endpoint()
        candidate = make_candidate()
        index = {
            "id": "fixture-index",
            "url": "https://fixture.example/docs",
            "format": "text",
            "publisher": "Fixture",
            "target": "codex",
            "prefixes": ["/"],
            "model_prefixes": ["gpt"],
        }
        linked_url = "https://fixture.example/docs/new-guide"
        candidate["proposed"].update({
            "index": index["id"],
            "source_url": linked_url,
            "source_id": "discovered-source",
        })
        context = make_context(candidate)
        context["candidate_contexts"] = {}
        index_text = (
            "Require signed requests and reject unauthenticated access "
            "in each workflow. Use least-privilege credentials and preserve "
            "the established approval boundary."
        )
        linked_text = (
            "A distinct official guide describes authenticated service calls, "
            "scoped credentials, and request verification. "
        ) * 3

        def fetch(source, _hosts):
            if source["url"] == index["url"]:
                return index_text, "text", index["url"]
            return linked_text, "text", source["url"]

        endpoint = endpoint_type(
            api=RecordingAPI({}), env={}, source_fetcher=fetch,
        )
        providers = knowledge_github.build_providers(endpoint, env={})

        with (
            mock.patch.object(discovery, "load_indexes", return_value={
                index["id"]: index,
            }),
            mock.patch.object(discovery, "extract", return_value={}),
            mock.patch.object(
                knowledge_domains, "discover_candidates",
                return_value=[candidate],
            ),
        ):
            discovered = providers["discover_candidates"](
                {"context": context}, "2026-12-05",
            )

        self.assertEqual(len(discovered), 1)
        linked_evidence = next(
            item for item in discovered[0]["evidence"]
            if item["source_id"] == "discovered-source"
        )
        self.assertEqual(
            linked_evidence["source_sha256"],
            knowledge_github.compass.digest(
                knowledge_github.compass.normalize(linked_text, "text"),
            ),
        )
        bound = context["candidate_contexts"][candidate["candidate_id"]]
        self.assertEqual(
            bound["registration_snapshots"][linked_url]["normalized_content"],
            knowledge_github.compass.normalize(linked_text, "text"),
        )
        self.assertIn("source_context", bound)

    def test_evidence_provider_expands_only_from_current_trusted_snapshots(self):
        endpoint = self.require_endpoint()(api=RecordingAPI({}), env={})
        providers = knowledge_github.build_providers(endpoint, env={})
        candidate = make_candidate()
        context = make_context(candidate)
        original_source = context["sources"][candidate["source_id"]]
        context["source_context"] = [{
            "source_id": candidate["source_id"],
            "url": original_source["url"],
            "publisher": original_source["publisher"],
            "source_sha256": candidate["source_sha256"],
            "complete": True,
            "excerpt": (
                "Require signed requests and reject unauthenticated access "
                "in each workflow. Use least-privilege credentials and preserve "
                "the established approval boundary."
            ),
            "preceding_context": "",
            "following_context": "",
            "excerpt_truncated": False,
        }]
        independent_content = (
            "Independent guidance requires signed service requests and rejects "
            "unauthenticated access."
        )
        independent_id = "independent-doc"
        independent_url = "https://official.example/guide"
        context["sources"][independent_id] = {
            "id": independent_id,
            "publisher": "Official",
            "url": independent_url,
            "target": candidate["target"],
            "kind": "official",
        }
        context["source_snapshots"][independent_id] = {
            "final_url": independent_url,
            "normalized_content": independent_content,
            "complete": True,
            "sha256": hashlib.sha256(
                independent_content.encode("utf-8"),
            ).hexdigest(),
        }
        endpoint._pipeline_context = {
            "context_digest": context["context_digest"],
            "policy_identity": context["policy_identity"],
            "candidate_contexts": {
                candidate["candidate_id"]: context,
            },
        }
        fetch_evidence = providers.get("fetch_evidence")
        self.assertTrue(
            callable(fetch_evidence),
            "provider bundle must expose bounded evidence expansion",
        )

        # The mandatory-only handoff previously made this expansion impossible.
        scoped = knowledge_github._scope_handoff_binding(candidate, context)
        self.assertEqual(set(scoped["source_snapshots"]), {candidate["source_id"]})
        optional = knowledge_github._expansion_snapshots(candidate, context, {})
        self.assertEqual(set(optional), {independent_id})
        payload = {
            "schema_version": 1,
            "repository": knowledge_github.REPOSITORY,
            "run_id": 101,
            "run_attempt": 2,
            **{field: context[field] for field in (
                "master_sha", "workflow_blob_sha", "control_epoch",
                "context_digest", "policy_identity",
            )},
            "candidate_contexts": {candidate["candidate_id"]: scoped},
        }
        fitted = knowledge_github._fit_handoff_payload(
            payload, {candidate["candidate_id"]: optional},
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "handoff.json"
            knowledge_github._write_candidate_handoff(path, fitted)
            restored = knowledge_github._read_candidate_handoff(
                path, context, {"run_id": 101, "run_attempt": 2},
            )
        endpoint._pipeline_context["candidate_contexts"] = restored
        self.assertEqual(
            restored[candidate["candidate_id"]]["verified_evidence"], candidate["evidence"],
        )
        expanded = fetch_evidence(
            candidate, ["independent signed service requests"],
        )

        self.assertEqual(len(expanded["evidence"]), 2)
        additional = expanded["evidence"][1]
        self.assertEqual(additional["source_id"], independent_id)
        locator = additional["locator"]
        excerpt = independent_content[locator["start"]:locator["end"]]
        self.assertEqual(
            locator["excerpt_sha256"],
            hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            expanded["context"]["verified_evidence"],
            expanded["evidence"],
        )
        self.assertEqual(
            expanded["context"]["source_context"][1]["url"],
            independent_url,
        )
        self.assertEqual(endpoint._api.calls, [])

    def test_handoff_expansion_selection_respects_scope_integrity_and_capacity(self):
        candidate = make_candidate()
        binding = make_context(candidate)
        original = candidate["source_id"]
        snapshot = binding["source_snapshots"][original]
        binding["source_context"] = [{
            "source_id": original, "source_sha256": candidate["source_sha256"],
            "complete": True, "url": snapshot["final_url"],
            "excerpt": snapshot["normalized_content"][
                candidate["evidence"][0]["locator"]["start"]:
                candidate["evidence"][0]["locator"]["end"]
            ][:2000],
        }]
        observed = {}
        def add(ident, target, **changes):
            url = f"https://official.example/{ident}"
            binding["sources"][ident] = {
                "id": ident, "target": target, "publisher": "Official", "url": url,
            }
            observed[ident] = {**snapshot, "final_url": url, **changes}
        for index in range(40):
            add(f"optional-{index:02d}", candidate["target"])
        add("bad-hash", candidate["target"], sha256="0" * 64)
        add("incomplete", candidate["target"], complete=False)
        add("bad-url", candidate["target"], final_url="https://wrong.example/")
        add("wrong-target", "unrelated")
        scoped = knowledge_github._scope_handoff_binding(candidate, binding)
        options = knowledge_github._expansion_snapshots(candidate, binding, observed)
        self.assertEqual(set(options), {f"optional-{index:02d}" for index in range(40)})
        self.assertEqual(
            knowledge_github._expansion_snapshots(candidate, binding, {}),
            {},
        )
        ident = candidate["candidate_id"]
        payload = {"candidate_contexts": {ident: scoped}}
        fitted = knowledge_github._fit_handoff_payload(payload, {ident: options})
        expected = {original} | {f"optional-{index:02d}" for index in range(31)}
        self.assertEqual(set(fitted["candidate_contexts"][ident]["source_snapshots"]), expected)
        knowledge_github._validate_handoff_binding(ident, fitted["candidate_contexts"][ident], binding)
        reversed_options = dict(reversed(list(options.items())))
        self.assertEqual(fitted, knowledge_github._fit_handoff_payload(
            payload, {ident: reversed_options},
        ))
        self.assertEqual(set(scoped["source_snapshots"]), {original})
        self.assertEqual(scoped["verified_evidence"], candidate["evidence"])

        # A later candidate's mandatory snapshot must fit before any optional one.
        second = "f" * 64 if ident != "f" * 64 else "e" * 64
        pair = {"candidate_contexts": {ident: scoped, second: scoped}}
        required_bytes = len(canonical(
            pair, max_text_chars=knowledge_github.compass.MAX_BYTES,
        )) + 1
        with mock.patch.object(knowledge_github, "_HANDOFF_MAX_BYTES", required_bytes):
            limited = knowledge_github._fit_handoff_payload(
                pair, {ident: options, second: options},
            )
            self.assertEqual(limited, pair)
            self.assertEqual(set(limited["candidate_contexts"]), {ident, second})

    def test_normalize_handoff_groups_rejects_overlap_and_missing_ids(self):
        contexts = {"a": {"value": 1}, "b": {"value": 2}, "c": {"value": 3}}

        self.assertEqual(
            knowledge_github._normalize_handoff_groups(None, contexts),
            [("a",), ("b",), ("c",)],
        )
        self.assertEqual(
            knowledge_github._normalize_handoff_groups(
                [("a", "b"), ("b", "c"), ("missing",), ("c",)],
                contexts,
            ),
            [("a", "b"), ("c",)],
        )

    def test_fit_groups_keeps_dependency_groups_whole(self):
        contexts = {"a": {"value": "a"}, "b": {"value": "b"}}
        fitted = {"candidate_contexts": {}}

        result = knowledge_github._fit_groups(
            fitted, contexts, [("a", "b")],
        )

        self.assertIs(result, fitted)
        self.assertEqual(result["candidate_contexts"], contexts)

    def test_expand_optional_snapshots_adds_only_fitting_entries(self):
        fitted = {
            "candidate_contexts": {
                "a": {"source_snapshots": {}},
            },
        }
        snapshots = {"a": {"optional": {"sha256": "a" * 64}}}

        result = knowledge_github._expand_optional_snapshots(fitted, snapshots)

        self.assertIs(result, fitted)
        self.assertEqual(
            result["candidate_contexts"]["a"]["source_snapshots"],
            snapshots["a"],
        )

    def test_collect_resume_priorities_validates_and_keeps_best_priority(self):
        saved = make_candidate(candidate_id="a" * 64)
        later_revision = {**saved, "revision": 2}

        valid_by_id, priority_by_id = knowledge_github._collect_resume_priorities(
            [(2, saved), (1, later_revision), ("1", make_candidate()), (0, None)],
        )

        self.assertEqual(set(valid_by_id), {saved["candidate_id"]})
        self.assertEqual(valid_by_id[saved["candidate_id"]]["revision"], 2)
        self.assertEqual(priority_by_id, {saved["candidate_id"]: 1})

    def test_rotate_groups_without_date_preserves_priority_order(self):
        grouped = {
            2: [(("c",), ["c"])],
            0: [(("a",), ["a"]), (("b",), ["b"])],
        }

        self.assertEqual(
            knowledge_github._rotate_groups(grouped, None),
            [(("a",), ["a"]), (("b",), ["b"]), (("c",), ["c"])],
        )

    def test_handoff_capacity_defers_incomplete_component_without_starving_independent(self):
        parent_id, child_id, independent_id = "a" * 64, "b" * 64, "c" * 64
        contexts = {
            parent_id: {"required": "p" * 120},
            child_id: {"required": "c" * 120},
            independent_id: {"required": "i"},
        }
        payload = {
            "schema_version": 1,
            "repository": knowledge_github.REPOSITORY,
            "run_id": 101,
            "run_attempt": 1,
            "master_sha": "d" * 40,
            "workflow_blob_sha": "e" * 40,
            "control_epoch": 1,
            "context_digest": "f" * 64,
            "policy_identity": "0" * 64,
            "candidate_contexts": contexts,
        }
        independent_only = {
            **payload, "candidate_contexts": {independent_id: contexts[independent_id]},
        }
        capacity = len(canonical(independent_only)) + 1
        with mock.patch.object(knowledge_github, "_HANDOFF_MAX_BYTES", capacity):
            fitted = knowledge_github._fit_handoff_payload(
                payload,
                candidate_groups=[
                    (parent_id, child_id), (independent_id,),
                ],
            )

        self.assertEqual(
            set(fitted["candidate_contexts"]), {independent_id},
        )
        first_group_only = {
            **payload, "candidate_contexts": {independent_id: contexts[independent_id]},
        }
        with mock.patch.object(
            knowledge_github, "_HANDOFF_MAX_BYTES",
            len(canonical(first_group_only)) + 1,
        ):
            priority_fitted = knowledge_github._fit_handoff_payload(
                payload,
                candidate_groups=[
                    (independent_id,), (parent_id, child_id),
                ],
            )
        self.assertEqual(
            set(priority_fitted["candidate_contexts"]), {independent_id},
        )

    def test_handoff_expansion_preserves_required_registration_snapshot(self):
        candidate = make_candidate()
        binding = make_context(candidate)
        candidate["type"] = "SOURCE_REGISTER"
        url = "https://official.example/registration"
        candidate["proposed"]["source_url"] = url
        snapshot = {**binding["source_snapshots"][candidate["source_id"]], "final_url": url}
        binding["registration_snapshots"] = {
            url: snapshot, "https://official.example/irrelevant": snapshot,
        }
        scoped = knowledge_github._scope_handoff_binding(candidate, binding)
        self.assertEqual(scoped["registration_snapshots"], {url: snapshot})
        self.assertEqual(scoped["verified_evidence"], candidate["evidence"])

    def test_registration_handoff_keeps_mandatory_target_snapshots(self):
        candidate = make_candidate()
        binding = make_context(candidate)
        index_url = binding["sources"][candidate["source_id"]]["url"]
        urls = {
            "SOURCE_REGISTER": index_url.rstrip("/") + "/source",
            "MODEL_REGISTER": index_url.rstrip("/") + "/model",
            "MODEL_LIFECYCLE_UPDATE": index_url.rstrip("/") + "/lifecycle",
        }
        snapshots = {}
        for url in urls.values():
            content = f"Exact synthetic registration snapshot at {url}."
            snapshots[url] = {
                "final_url": url,
                "normalized_content": content,
                "complete": True,
                "sha256": knowledge_github.compass.digest(content),
            }
        binding["registration_snapshots"] = {
            **snapshots, "https://official.example/unrelated": snapshots[
                next(iter(snapshots))
            ],
        }

        for candidate_type, url in urls.items():
            candidate_copy = json.loads(json.dumps(candidate))
            candidate_copy["type"] = candidate_type
            candidate_copy["proposed"]["source_url"] = url
            scoped = knowledge_github._scope_handoff_binding(
                candidate_copy, binding,
            )
            self.assertEqual(scoped["registration_snapshots"], {url: snapshots[url]})
            self.assertEqual(scoped["source_snapshots"], {
                candidate["source_id"]: binding["source_snapshots"][candidate["source_id"]],
            })
            self.assertEqual(
                scoped["registration_snapshots"][url]["sha256"],
                snapshots[url]["sha256"],
            )

    def test_cli_manual_mode_does_not_initialize_live_adapter(self):
        environment = dict(os.environ)
        environment["KNOWLEDGE_PIPELINE_MODE"] = "manual"
        result = subprocess.run(
            [
                sys.executable,
                str(Path(knowledge_github.__file__)),
                "--stage",
                "maintenance",
            ],
            cwd=Path(knowledge_github.__file__).resolve().parent,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '{"status": "DISABLED"}')
        self.assertEqual(
            json.loads(result.stdout), {"status": "DISABLED"},
        )

    def test_cli_semantic_recovery_uses_exact_inputs_without_building_providers(self):
        identity = {
            "batch_id": "d" * 64,
            "base": "a" * 40,
            "head": "b" * 40,
            "pr_number": 78,
            "control_epoch": 4,
            "master_sha": "c" * 40,
        }
        environment = {
            "KNOWLEDGE_PIPELINE_MODE": "assisted",
            "KNOWLEDGE_RECOVERY_BATCH_ID": identity["batch_id"],
            "KNOWLEDGE_RECOVERY_BASE_SHA": identity["base"],
            "KNOWLEDGE_RECOVERY_HEAD_SHA": identity["head"],
            "KNOWLEDGE_RECOVERY_PR_NUMBER": str(identity["pr_number"]),
            "KNOWLEDGE_RECOVERY_CONTROL_EPOCH": str(identity["control_epoch"]),
            "KNOWLEDGE_RECOVERY_MASTER_SHA": identity["master_sha"],
        }
        runtime = {
            "repository": "yohi/agent-compass",
            "ref": "refs/heads/master",
            "event": "workflow_dispatch",
            "actor": "yohi",
            "triggering_actor": "yohi",
            "pipeline_mode": "assisted",
        }
        endpoint = mock.Mock(root=Path.cwd())
        endpoint.runtime_context.return_value = runtime
        store = mock.Mock()
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(
                knowledge_github, "GitHubPipelineEndpoint", return_value=endpoint,
            ),
            mock.patch.object(
                knowledge_github.knowledge_state, "GitStateBackend", return_value=store,
            ),
            mock.patch.object(
                knowledge_github, "build_providers",
            ) as build_providers,
            mock.patch.object(
                knowledge_github.knowledge_pipeline,
                "recover_stale_semantic_batch",
                return_value={"status": "RETIRED", "batch_id": identity["batch_id"]},
            ) as recover,
            redirect_stdout(output),
        ):
            result = knowledge_github.main(["--stage", "recover-semantic"])

        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue()), {
            "status": "RETIRED", "batch_id": identity["batch_id"],
        })
        endpoint.runtime_context.assert_called_once_with(
            job_name="semantic-recovery",
        )
        recover.assert_called_once_with(identity, store, endpoint, runtime)
        build_providers.assert_not_called()

    def test_cli_semantic_recovery_rejects_missing_or_malformed_inputs(self):
        valid_inputs = {
            "KNOWLEDGE_RECOVERY_BATCH_ID": "d" * 64,
            "KNOWLEDGE_RECOVERY_BASE_SHA": "a" * 40,
            "KNOWLEDGE_RECOVERY_HEAD_SHA": "b" * 40,
            "KNOWLEDGE_RECOVERY_PR_NUMBER": "78",
            "KNOWLEDGE_RECOVERY_CONTROL_EPOCH": "4",
            "KNOWLEDGE_RECOVERY_MASTER_SHA": "c" * 40,
        }
        for field, value in (
            ("KNOWLEDGE_RECOVERY_BATCH_ID", None),
            ("KNOWLEDGE_RECOVERY_PR_NUMBER", "78x"),
            ("KNOWLEDGE_RECOVERY_CONTROL_EPOCH", "0"),
        ):
            with self.subTest(field=field):
                environment = {
                    "KNOWLEDGE_PIPELINE_MODE": "assisted",
                    **valid_inputs,
                }
                environment.pop(field)
                if value is not None:
                    environment[field] = value
                endpoint = mock.Mock(root=Path.cwd())
                endpoint.runtime_context.return_value = {
                    "event": "workflow_dispatch",
                    "actor": "yohi",
                    "triggering_actor": "yohi",
                    "pipeline_mode": "assisted",
                }
                output = io.StringIO()
                with (
                    mock.patch.dict(os.environ, environment, clear=True),
                    mock.patch.object(
                        knowledge_github, "GitHubPipelineEndpoint",
                        return_value=endpoint,
                    ),
                    mock.patch.object(
                        knowledge_github.knowledge_state, "GitStateBackend",
                    ),
                    mock.patch.object(
                        knowledge_github.knowledge_pipeline,
                        "recover_stale_semantic_batch",
                    ) as recover,
                    redirect_stdout(output),
                ):
                    result = knowledge_github.main(["--stage", "recover-semantic"])
                self.assertEqual(result, 1)
                self.assertEqual(json.loads(output.getvalue())["status"], "DENIED")
                recover.assert_not_called()

    def test_cli_reports_scheduler_slot_runtime_denial_reason(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            runner_temp = root / "runner-temp"
            checkout.mkdir()
            runner_temp.mkdir()
            endpoint = mock.Mock(root=checkout)
            endpoint.runtime_context.return_value = {}
            endpoint._runtime_denial_reason = "RUNTIME_SCHEDULER_SLOT"
            environment = {
                "KNOWLEDGE_PIPELINE_MODE": "assisted",
                "GITHUB_RUN_ID": "101",
                "GITHUB_RUN_ATTEMPT": "2",
                "RUNNER_TEMP": str(runner_temp),
            }
            output = io.StringIO()

            with (
                mock.patch.dict(os.environ, environment, clear=True),
                mock.patch.object(
                    knowledge_github, "GitHubPipelineEndpoint",
                    return_value=endpoint,
                ),
                redirect_stdout(output),
            ):
                result = knowledge_github.main(["--stage", "maintenance"])

        self.assertEqual(result, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "status": "DENIED",
            "reason": "RUNTIME_SCHEDULER_SLOT",
        })

    def test_cli_failure_diagnostic_is_bounded_and_fails_closed(self):
        secret = "super-secret-token-do-not-log"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            runner_temp = root / "runner-temp"
            checkout.mkdir()
            runner_temp.mkdir()
            endpoint = mock.Mock(root=checkout)
            endpoint.runtime_context.return_value = {"run_id": 101, "run_attempt": 2}
            environment = {
                "KNOWLEDGE_PIPELINE_MODE": "assisted",
                "KNOWLEDGE_PIPELINE_DEADLINE_MONOTONIC": "9999999999",
                "GITHUB_RUN_ID": "101",
                "GITHUB_RUN_ATTEMPT": "2",
                "RUNNER_TEMP": str(runner_temp),
            }
            output = io.StringIO()

            def fail(*args, **kwargs):
                raise ValueError(secret)

            with (
                mock.patch.dict(os.environ, environment),
                mock.patch.object(
                    knowledge_github, "GitHubPipelineEndpoint", return_value=endpoint,
                ),
                mock.patch.object(
                    knowledge_github.knowledge_state, "GitStateBackend",
                ),
                mock.patch.object(
                    knowledge_github, "build_providers", return_value={},
                ),
                mock.patch.object(
                    knowledge_github.knowledge_pipeline, "run", side_effect=fail,
                ),
                redirect_stdout(output),
            ):
                result = knowledge_github.main(["--stage", "maintenance"])

            self.assertNotEqual(result, 0)
            diagnostic = json.loads(output.getvalue())
            self.assertEqual(diagnostic["status"], "ADAPTER_UNAVAILABLE")
            self.assertEqual(diagnostic["stage"], "maintenance")
            self.assertEqual(diagnostic["operation"], "pipeline_run")
            self.assertEqual(diagnostic["error_code"], "VALUE_ERROR")
            self.assertEqual(diagnostic["exception_type"], "ValueError")
            self.assertEqual(diagnostic["run_id"], 101)
            self.assertEqual(diagnostic["run_attempt"], 2)
            self.assertNotIn(secret, output.getvalue())

    def test_cli_github_actions_without_deadline_fails_closed_before_pipeline(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            checkout.mkdir()
            endpoint = mock.Mock(root=checkout)
            endpoint.runtime_context.return_value = {"run_id": 101, "run_attempt": 2}
            environment = {
                "KNOWLEDGE_PIPELINE_MODE": "assisted",
                "GITHUB_ACTIONS": "true",
                "GITHUB_RUN_ID": "101",
                "GITHUB_RUN_ATTEMPT": "2",
                "RUNNER_TEMP": temporary,
            }
            output = io.StringIO()
            with (
                mock.patch.dict(os.environ, environment, clear=True),
                mock.patch.object(
                    knowledge_github, "GitHubPipelineEndpoint",
                    return_value=endpoint,
                ),
                mock.patch.object(
                    knowledge_github.knowledge_state, "GitStateBackend",
                ),
                mock.patch.object(
                    knowledge_github, "build_providers", return_value={},
                ),
                mock.patch.object(
                    knowledge_github.knowledge_pipeline, "run",
                ) as pipeline_run,
                redirect_stdout(output),
            ):
                result = knowledge_github.main(["--stage", "curate"])

        self.assertEqual(result, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "status": "ADAPTER_UNAVAILABLE",
            "stage": "curate",
            "operation": "runtime_budget",
            "error_code": "VALUE_ERROR",
            "exception_type": "ValueError",
            "run_id": 101,
            "run_attempt": 2,
        })
        pipeline_run.assert_not_called()

    def test_curate_snapshot_failure_retains_handoff_and_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            checkout.mkdir()
            handoff = root / "agent-compass-knowledge-101-2.json"
            handoff.write_text("pending", encoding="utf-8")
            endpoint = mock.Mock(root=checkout)
            endpoint.runtime_context.return_value = {"run_id": 101, "run_attempt": 2}
            environment = {
                "KNOWLEDGE_PIPELINE_MODE": "assisted",
                "KNOWLEDGE_PIPELINE_DEADLINE_MONOTONIC": "9999999999",
                "GITHUB_RUN_ID": "101",
                "GITHUB_RUN_ATTEMPT": "2",
                "RUNNER_TEMP": temporary,
            }
            with (
                mock.patch.dict(os.environ, environment),
                mock.patch.object(knowledge_github, "GitHubPipelineEndpoint", return_value=endpoint),
                mock.patch.object(knowledge_github.knowledge_state, "GitStateBackend"),
                mock.patch.object(knowledge_github, "build_providers", return_value={}),
                mock.patch.object(knowledge_github.knowledge_pipeline, "run",
                                  return_value={"status": "SNAPSHOT_UNAVAILABLE"}),
                redirect_stdout(io.StringIO()),
            ):
                result = knowledge_github.main(["--stage", "curate"])
            self.assertNotEqual(result, 0)
            self.assertEqual(handoff.read_text(encoding="utf-8"), "pending")

    def test_cli_maintenance_last_state_read_zero_quota_holds_before_handoff(self):
        # Exercise the real REST response-header observer and stage boundary,
        # using the final State load's API read rather than setting a flag.
        for remaining in (0, 10):
            with self.subTest(remaining=remaining), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                checkout = root / "checkout"
                runner_temp = root / "runner-temp"
                checkout.mkdir()
                runner_temp.mkdir()
                environment = {"KNOWLEDGE_PIPELINE_MODE": "assisted", "GITHUB_RUN_ID": "101",
                               "GITHUB_RUN_ATTEMPT": "2", "RUNNER_TEMP": str(runner_temp),
                               "KNOWLEDGE_PIPELINE_DEADLINE_MONOTONIC": "9999999999"}
                context = make_shared_context()
                endpoint = self.require_endpoint()(root=checkout, env=environment)
                endpoint.runtime_context = mock.Mock(return_value={"run_id": 101, "run_attempt": 2})
                endpoint._pipeline_context = context
                state = knowledge_state.empty_state()
                path = "repos/yohi/agent-compass/git/trees/" + "a" * 40 + "?recursive=1"
                store = mock.Mock()
                def load():
                    endpoint._request("GET", path)
                    return "b" * 40, state
                store.load.side_effect = load
                pipeline = {"status": "MAINTENANCE_STAGED", "fetches": 1}
                def run_pipeline(*args, **kwargs):
                    self.assertIsNone(endpoint.api_metrics()["rate_limit"])
                    return dict(pipeline)
                success = subprocess.CompletedProcess(
                    ["gh"], 0, stdout=f"HTTP/2.0 200 OK\nX-RateLimit-Remaining: {remaining}\n"
                    "X-RateLimit-Reset: 1796900000\n\n{\"tree\":[]}", stderr="",
                )
                output, metrics_output = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, environment),
                    mock.patch.object(knowledge_github, "GitHubPipelineEndpoint", return_value=endpoint),
                    mock.patch.object(knowledge_github.knowledge_state, "GitStateBackend", return_value=store),
                    mock.patch.object(knowledge_github, "build_providers", return_value={}),
                    mock.patch.object(knowledge_github.knowledge_pipeline, "run", side_effect=run_pipeline),
                    mock.patch.object(knowledge_github.subprocess, "run", return_value=success) as api,
                    mock.patch.object(knowledge_github, "_fit_handoff_payload",
                                      wraps=knowledge_github._fit_handoff_payload) as fit,
                    mock.patch.object(knowledge_github, "_write_candidate_handoff",
                                      wraps=knowledge_github._write_candidate_handoff) as write,
                    redirect_stdout(output), redirect_stderr(metrics_output),
                ):
                    result = knowledge_github.main(["--stage", "maintenance"])
                observed = json.loads(output.getvalue())
                self.assertEqual(api.call_count, 1)
                store.load.assert_called_once_with()
                self.assertEqual(observed["fetches"], 1)
                self.assertEqual(metrics_output.getvalue().count("KNOWLEDGE_GITHUB_API_METRICS "), 1)
                metrics = json.loads(metrics_output.getvalue().split("KNOWLEDGE_GITHUB_API_METRICS ", 1)[1])
                self.assertEqual(metrics["attempted"], 1)
                self.assertEqual(metrics["categories"]["git_tree_GET"]["returned"], 1)
                if remaining == 0:
                    self.assertEqual(result, 1)
                    self.assertEqual(observed["status"], "GITHUB_API_RATE_LIMIT_HOLD")
                    self.assertEqual(observed["pipeline_status"], "MAINTENANCE_STAGED")
                    fit.assert_not_called()
                    write.assert_not_called()
                    self.assertFalse(endpoint.candidate_handoff_path.exists())
                    self.assertEqual(metrics["rate_limit"]["kind"], "PRIMARY")
                else:
                    self.assertEqual(result, 0, output.getvalue())
                    self.assertEqual(observed, pipeline)
                    fit.assert_called_once()
                    write.assert_called_once()
                    self.assertTrue(endpoint.candidate_handoff_path.is_file())
                    self.assertIsNone(metrics["rate_limit"])

    def test_cli_maintenance_stage_writes_candidate_context_handoff(self):
        candidate = make_candidate()
        base_context = make_shared_context()
        binding = make_context(candidate)
        reobserved = json.loads(json.dumps(candidate))
        reobserved["provenance"]["checked_at"] = "2026-12-05T00:00:00Z"
        binding["candidate_revision_digest"] = revision_digest(reobserved)
        binding["candidate_reobservation_digest"] = knowledge_pipeline._reobservation_digest(reobserved)
        for field in (
            "context_digest", "policy_identity", "master_sha",
            "workflow_blob_sha", "control_epoch",
        ):
            binding[field] = base_context[field]
        source_row = binding["sources"][candidate["source_id"]]
        binding["source_context"] = [{
            "source_id": candidate["source_id"],
            "url": source_row["url"],
            "publisher": source_row["publisher"],
            "source_sha256": candidate["source_sha256"],
            "complete": True,
            "excerpt": (
                "Require signed requests and reject unauthenticated access "
                "in each workflow. Use least-privilege credentials and preserve "
                "the established approval boundary."
            ),
            "preceding_context": "",
            "following_context": "",
            "excerpt_truncated": False,
        }]
        invalid_candidate = json.loads(json.dumps(candidate))
        invalid_candidate["candidate_id"] = "f" * 64
        invalid_binding = json.loads(json.dumps(binding))
        invalid_binding["candidate_revision_digest"] = revision_digest(invalid_candidate)
        invalid_binding["source_context"][0]["excerpt"] = "incorrect"
        expanded_binding = json.loads(json.dumps(binding))
        for index in range(40):
            expanded_binding["source_snapshots"][f"unrelated-{index}"] = next(
                iter(binding["source_snapshots"].values())
            )
        runtime = {"run_id": 101, "run_attempt": 2}
        endpoint = mock.Mock()
        endpoint.root = None
        endpoint._discovery_group_order = ()
        endpoint.runtime_context.return_value = runtime
        endpoint._pipeline_context = None
        store = mock.Mock()
        store.load.return_value = (
            "a" * 40,
            {"candidates": {
                candidate["candidate_id"]: candidate,
                invalid_candidate["candidate_id"]: invalid_candidate,
            }},
        )
        pipeline_result = {"status": "MAINTENANCE_STAGED"}
        environment = {
            "KNOWLEDGE_PIPELINE_MODE": "assisted",
            "KNOWLEDGE_PIPELINE_DEADLINE_MONOTONIC": "9999999999",
            "GITHUB_RUN_ID": "101",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        output = io.StringIO()

        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            runner_temp = Path(temporary) / "runner-temp"
            checkout.mkdir()
            runner_temp.mkdir()
            environment["RUNNER_TEMP"] = str(runner_temp)
            endpoint.root = checkout

            def run_pipeline(*args, **kwargs):
                endpoint._pipeline_context = {
                    **base_context,
                    "candidate_contexts": {
                        candidate["candidate_id"]: expanded_binding,
                        invalid_candidate["candidate_id"]: invalid_binding,
                    },
                }
                self.assertEqual(kwargs.get("stage"), "maintenance")
                return pipeline_result

            with (
                mock.patch.dict(os.environ, environment, clear=False),
                mock.patch.object(
                    knowledge_github, "GitHubPipelineEndpoint",
                    return_value=endpoint,
                ),
                mock.patch.object(
                    knowledge_github.knowledge_state, "GitStateBackend",
                    return_value=store,
                ),
                mock.patch.object(
                    knowledge_github, "build_providers", return_value={},
                ),
                mock.patch.object(
                    knowledge_github.knowledge_pipeline, "run",
                    side_effect=run_pipeline,
                ),
                redirect_stdout(output),
            ):
                result = knowledge_github.main(["--stage", "maintenance"])

            self.assertEqual(result, 0, output.getvalue())
            self.assertEqual(json.loads(output.getvalue()), pipeline_result)
            self.assertEqual(pipeline_result["handoff_holds"], [{
                "candidate_id": invalid_candidate["candidate_id"],
                "reason": "handoff_candidate_excerpt",
            }])
            handoff_path = (
                runner_temp / "agent-compass-knowledge-101-2.json"
            )
            restored = knowledge_github._read_candidate_handoff(
                handoff_path, base_context, runtime,
            )
            self.assertEqual(
                restored.get(candidate["candidate_id"]),
                binding,
            )
            self.assertNotIn(invalid_candidate["candidate_id"], restored)

    def test_candidate_handoff_is_temp_scoped_and_bound_to_exact_run(self):
        path_for = getattr(
            knowledge_github, "_candidate_handoff_path", None,
        )
        write_handoff = getattr(
            knowledge_github, "_write_candidate_handoff", None,
        )
        read_handoff = getattr(
            knowledge_github, "_read_candidate_handoff", None,
        )
        self.assertTrue(
            all(callable(value) for value in (
                path_for, write_handoff, read_handoff,
            )),
            "the adapter must provide its run-bound candidate handoff",
        )
        candidate = make_candidate()
        context = make_context(candidate)
        context.update(make_shared_context())
        binding = make_context(candidate)
        binding.update({
            "source_context": [{
                "source_id": candidate["source_id"],
                "url": context["sources"][candidate["source_id"]]["url"],
                "source_sha256": candidate["source_sha256"],
                "complete": True,
                "excerpt": (
                    "Require signed requests and reject unauthenticated access "
                    "in each workflow. Use least-privilege credentials and preserve "
                    "the established approval boundary."
                ),
                "preceding_context": "",
                "following_context": "",
                "excerpt_truncated": False,
            }],
            "registration_snapshots": {},
            "current_records": {},
            "omissions": [],
            "conflicts": [],
            "evidence_qualifiers": [],
        })
        payload = {
            "schema_version": 1,
            "repository": knowledge_github.REPOSITORY,
            "run_id": 101,
            "run_attempt": 2,
            "master_sha": context["master_sha"],
            "workflow_blob_sha": context["workflow_blob_sha"],
            "control_epoch": context["control_epoch"],
            "context_digest": context["context_digest"],
            "policy_identity": context["policy_identity"],
            "candidate_contexts": {candidate["candidate_id"]: binding},
        }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "checkout"
            runner_temp = Path(temporary) / "runner-temp"
            root.mkdir()
            runner_temp.mkdir()
            path = path_for(
                {
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_RUN_ID": "101",
                    "GITHUB_RUN_ATTEMPT": "2",
                },
                root,
            )
            self.assertEqual(path.parent, runner_temp)
            write_handoff(path, payload)
            restored = read_handoff(
                path, context, {"run_id": 101, "run_attempt": 2},
            )

            self.assertEqual(
                restored[candidate["candidate_id"]]["source_context"],
                binding["source_context"],
            )
            expanded = json.loads(json.dumps(binding))
            for index in range(40):
                expanded["source_snapshots"][f"unrelated-{index}"] = next(
                    iter(binding["source_snapshots"].values())
                )
            with self.assertRaisesRegex(ValueError, "handoff_candidate_snapshots"):
                knowledge_github._validate_handoff_binding(
                    candidate["candidate_id"], expanded, context,
                )
            scoped = knowledge_github._scope_handoff_binding(candidate, expanded)
            self.assertEqual(set(scoped["source_snapshots"]), {
                item["source_id"] for item in candidate["evidence"]
            })
            self.assertEqual(scoped["verified_evidence"], binding["verified_evidence"])
            self.assertEqual(scoped["source_snapshots"], binding["source_snapshots"])
            knowledge_github._validate_handoff_binding(
                candidate["candidate_id"], scoped, context,
            )
            self.assertEqual(knowledge_github._adapter_error_code(
                ValueError("handoff_candidate_snapshots")
            ), "HANDOFF_CANDIDATE_SNAPSHOTS")
            self.assertEqual(knowledge_github._adapter_error_code(
                ValueError("arbitrary provider secret")
            ), "VALUE_ERROR")

            oversized = json.loads(json.dumps(payload))
            oversized["candidate_contexts"] = {
                "0" * 64: {**binding, "padding": "x" * 16000},
                "f" * 64: binding,
            }
            single = {**payload, "candidate_contexts": {"f" * 64: binding}}
            capacity = len(canonical(single, max_text_chars=knowledge_github.compass.MAX_BYTES)) + 100
            with mock.patch.object(knowledge_github, "_HANDOFF_MAX_BYTES", capacity):
                fitted = knowledge_github._fit_handoff_payload(oversized)
                self.assertEqual(set(fitted["candidate_contexts"]), {"f" * 64})
                write_handoff(path, fitted)
                self.assertEqual(
                    set(read_handoff(path, context, {"run_id": 101, "run_attempt": 2})),
                    {"f" * 64},
                )
            long_payload = json.loads(json.dumps(payload))
            long_binding = long_payload["candidate_contexts"][candidate["candidate_id"]]
            snapshot = long_binding["source_snapshots"][candidate["source_id"]]
            snapshot["normalized_content"] += "x" * 20000
            digest = knowledge_github.compass.digest(snapshot["normalized_content"])
            snapshot["sha256"] = digest
            long_binding["verified_evidence"][0]["source_sha256"] = digest
            long_binding["source_context"][0]["source_sha256"] = digest
            long_binding["evidence_digest"] = hashlib.sha256(
                canonical(long_binding["verified_evidence"]),
            ).hexdigest()
            write_handoff(path, long_payload)
            restored_long = read_handoff(
                path, context, {"run_id": 101, "run_attempt": 2},
            )
            self.assertEqual(
                restored_long[candidate["candidate_id"]]["source_snapshots"][
                    candidate["source_id"]
                ]["normalized_content"],
                snapshot["normalized_content"],
            )
            snapshot["normalized_content"] += "tampered"
            write_handoff(path, long_payload)
            with self.assertRaisesRegex(ValueError, "handoff_candidate_snapshot"):
                read_handoff(path, context, {"run_id": 101, "run_attempt": 2})
            write_handoff(path, payload)
            with self.assertRaisesRegex(ValueError, "handoff_identity"):
                read_handoff(
                    path, context, {"run_id": 101, "run_attempt": 3},
                )
            malformed = json.loads(json.dumps(payload))
            bad_binding = malformed["candidate_contexts"][candidate["candidate_id"]]
            bad_binding["verified_evidence"][0]["source_id"] = []
            bad_binding["source_context"][0]["source_id"] = []
            bad_binding["evidence_digest"] = hashlib.sha256(
                canonical(bad_binding["verified_evidence"]),
            ).hexdigest()
            write_handoff(path, malformed)
            with self.assertRaises(ValueError):
                read_handoff(path, context, {"run_id": 101, "run_attempt": 2})

            inside_temp = root / "runner-temp"
            inside_temp.mkdir()
            with self.assertRaisesRegex(ValueError, "handoff_path_in_checkout"):
                path_for(
                    {
                        "RUNNER_TEMP": str(inside_temp),
                        "GITHUB_RUN_ID": "101",
                        "GITHUB_RUN_ATTEMPT": "2",
                    },
                    root,
                )

    def test_source_fetch_normalizes_trusted_document_and_reports_hash_change(self):
        endpoint_type = self.require_endpoint()
        fetched_content = "<html><main><h1>Updated source</h1><p>" + ("evidence " * 20) + "</p></main></html>"
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={},
            source_fetcher=lambda source, hosts: (
                fetched_content, "html", source["url"],
            ),
        )

        result = endpoint.fetch_source(
            {
                "id": "official-guide",
                "url": "https://docs.example.org/guide",
                "content_sha256": "0" * 64,
            },
            "2026-12-06",
        )

        normalized = "Updated source\n" + " ".join(["evidence"] * 20)
        self.assertEqual(result, {
            "status": "VERIFIED_CHANGED",
            "normalized_content": normalized,
            "sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
            "final_url": "https://docs.example.org/guide",
            "complete": True,
            "error": None,
        })

    def test_validation_authority_binds_exact_successful_pull_request_run(self):
        endpoint_type = self.require_endpoint()
        batch_id = "c" * 64
        base, head = "a" * 40, "b" * 40
        branch = f"knowledge-batches/{batch_id}"
        workflow_id, run_id, attempt, job_id = 123, 501, 2, 808
        run_path = (
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/runs"
            f"?event=pull_request&branch=knowledge-batches%2F{batch_id}"
            f"&head_sha={head}"
            "&per_page=100&page=1"
        )
        run = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": ".github/workflows/validate.yml",
            "head_branch": branch,
            "head_sha": head,
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": attempt,
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
            "pull_requests": [{
                "number": 71,
                "head": {"ref": branch, "sha": head},
                "base": {"ref": "master", "sha": base},
            }],
        }
        jobs_path = (
            f"repos/yohi/agent-compass/actions/runs/{run_id}/attempts/"
            f"{attempt}/jobs?per_page=100&page=1"
        )
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/validate.yml": {
                "id": workflow_id,
                "path": ".github/workflows/validate.yml",
            },
            run_path: {"total_count": 1, "workflow_runs": [run]},
            f"repos/yohi/agent-compass/actions/runs/{run_id}": run,
            jobs_path: {
                "total_count": 1,
                "jobs": [{
                    "id": job_id,
                    "name": "test",
                    "status": "completed",
                    "conclusion": "success",
                }],
            },
        })
        endpoint = endpoint_type(api=api, env={})
        endpoint._git_blob = mock.Mock(return_value="d" * 40)
        endpoint._pull_for_batch = mock.Mock(return_value={
            "number": 71,
            "state": "open",
            "draft": False,
            "head": {
                "ref": branch,
                "sha": head,
                "repo": {"full_name": "yohi/agent-compass"},
            },
            "base": {
                "ref": "master",
                "sha": base,
                "repo": {"full_name": "yohi/agent-compass"},
            },
        })
        receipt_authority = {
            "repository": "yohi/agent-compass",
            "issue_number": 17,
            "workflow_id": 900,
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "workflow_blob_sha": "d" * 40,
            "job_name": "curate",
            "owner_login": "yohi",
            "bot_login": "github-actions[bot]",
            "bot_id": 41898282,
            "github_app_id": 15368,
            "github_app_slug": "github-actions",
            "control_epoch": 1,
            "master_sha": base,
        }

        with (
            mock.patch.object(
                endpoint, "receipt_authority", return_value=receipt_authority,
            ),
            mock.patch.object(
                endpoint, "current_ref", side_effect=[base, head],
            ),
        ):
            authority = endpoint.validation_authority({
                "batch_id": batch_id,
                "base": base,
                "control_epoch": 1,
            })

        self.assertEqual(authority, {
            "receipt": receipt_authority,
            "validation": {
                "repository": "yohi/agent-compass",
                "workflow_path": ".github/workflows/validate.yml",
                "workflow_blob_sha": "d" * 40,
                "run_id": run_id,
                "run_attempt": attempt,
                "job_id": job_id,
                "control_epoch": 1,
                "master_sha": base,
            },
        })
        self.assertTrue(all(method == "GET" for method, _path, _body in api.calls))

        plan = {"batch_id": batch_id, "base": base, "control_epoch": 1}
        for status, conclusion, reason in (
            ("queued", None, "CI_WAIT"),
            ("completed", "action_required", "CI_APPROVAL_REQUIRED"),
            ("completed", "failure", "CI_FAILURE"),
            ("completed", "cancelled", "CI_TERMINAL_NON_SUCCESS"),
        ):
            run.update(status=status, conclusion=conclusion)
            api.responses[run_path] = {"total_count": 1, "workflow_runs": [run]}
            api.responses[f"repos/yohi/agent-compass/actions/runs/{run_id}"] = run
            self.assertIsNone(endpoint.validation_authority(plan))
            self.assertEqual(endpoint._validation_denial_reason, reason)
        api.responses[run_path] = {"total_count": 0, "workflow_runs": []}
        self.assertIsNone(endpoint.validation_authority(plan))
        self.assertEqual(endpoint._validation_denial_reason, "CI_NOT_OBSERVED")
        run.update(status="completed", conclusion="success", head_sha="f" * 40)
        api.responses[run_path] = {"total_count": 1, "workflow_runs": [run]}
        api.responses[f"repos/yohi/agent-compass/actions/runs/{run_id}"] = run
        with mock.patch.object(
            endpoint, "receipt_authority", return_value=receipt_authority,
        ):
            self.assertIsNone(endpoint.validation_authority({
                "batch_id": batch_id,
                "base": base,
                "control_epoch": 1,
            }))

    def test_current_control_epoch_reads_the_live_control_epoch(self):
        endpoint_type = self.require_endpoint()
        endpoint = endpoint_type(api=RecordingAPI({}), env={})

        with mock.patch(
            "knowledge_pipeline.load_live_control",
            return_value={"epoch": 9},
        ):
            epoch = endpoint.current_control_epoch()

        self.assertEqual(epoch, 9)

    def test_validation_snapshot_binds_protection_checks_tree_and_context(self):
        endpoint_type = self.require_endpoint()
        base, head = "a" * 40, "b" * 40
        batch_id, files, expected_tree = receipt_batch_files(base)
        receipt = json.loads(files[f"adoptions/{batch_id}.json"])
        branch = f"knowledge-batches/{batch_id}"
        pull = {
            "number": 71,
            "state": "open",
            "draft": False,
            "head": {
                "ref": branch,
                "sha": head,
                "repo": {"full_name": "yohi/agent-compass"},
            },
            "base": {
                "ref": "master",
                "sha": base,
                "repo": {"full_name": "yohi/agent-compass"},
            },
        }
        workflow_id, run_id, attempt, job_id = 123, 501, 2, 808
        run = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": ".github/workflows/validate.yml",
            "head_branch": branch,
            "head_sha": head,
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": attempt,
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
            "pull_requests": [{
                "number": 71,
                "head": {"ref": branch, "sha": head},
                "base": {"ref": "master", "sha": base},
            }],
        }
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/validate.yml": {
                "id": workflow_id,
                "path": ".github/workflows/validate.yml",
            },
            f"repos/yohi/agent-compass/actions/runs/{run_id}": run,
            f"repos/yohi/agent-compass/actions/runs/{run_id}/attempts/"
            f"{attempt}/jobs?per_page=100&page=1": {
                "total_count": 1,
                "jobs": [{
                    "id": job_id,
                    "name": "test",
                    "status": "completed",
                    "conclusion": "success",
                }],
            },
            "repos/yohi/agent-compass/pulls/71": pull,
            "repos/yohi/agent-compass/rules/branches/master?per_page=100&page=1": [
                {"type": "pull_request", "ruleset_id": 1,
                 "ruleset_source_type": "Repository", "ruleset_source": "yohi/agent-compass"},
                {"type": "required_status_checks", "ruleset_id": 1,
                 "ruleset_source_type": "Repository", "ruleset_source": "yohi/agent-compass",
                 "parameters": {"strict_required_status_checks_policy": True,
                                "required_status_checks": [{"context": "test", "integration_id": 15368}]}},
            ],
            f"repos/yohi/agent-compass/commits/{head}/check-runs"
            "?per_page=100&page=1": {
                "total_count": 1,
                "check_runs": [{
                    "name": "test",
                    "head_sha": head,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"id": 15368},
                }],
            },
            f"repos/yohi/agent-compass/commits/{head}/status": {
                "sha": head,
                "state": "success",
                "total_count": 0,
                "statuses": [],
            },
        })
        endpoint = endpoint_type(api=api, env={})
        binding = make_context(receipt["items"][0]["candidate"])
        binding.update({
            "master_sha": base,
            "workflow_blob_sha": "7" * 40,
            "control_epoch": 1,
            "policy_identity": receipt["policy_identity"],
        })
        shared = make_shared_context(
            context_digest=binding["context_digest"],
            policy_identity=receipt["policy_identity"],
            master_sha=base,
            control_epoch=1,
        )
        shared["source_snapshots"] = binding["source_snapshots"]
        shared["candidate_contexts"] = {
            receipt["items"][0]["candidate_id"]: binding,
        }
        state = {
            "batches": {
                batch_id: {
                    "status": "PREPARED",
                    "base": base,
                    "branch": branch,
                    "head": head,
                    "pr_number": 71,
                    "expected_tree": expected_tree,
                    "policy_identity": receipt["policy_identity"],
                    "control_epoch": 1,
                },
            },
            "candidates": {
                receipt["items"][0]["candidate_id"]: {
                    **receipt["items"][0]["candidate"],
                    "state": "BATCHED",
                },
            },
        }
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("c" * 40, state)
        endpoint._pipeline_context = shared
        endpoint._pull_for_batch = mock.Mock(return_value=pull)
        endpoint.read_batch = mock.Mock(return_value={
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": head,
            "pr_number": 71,
            "expected_tree": expected_tree,
            "files": files,
        })
        endpoint.current_control_epoch = mock.Mock(return_value=1)
        endpoint.current_ref = mock.Mock(
            side_effect=lambda ref: base if ref == "master" else head,
        )
        base_tree = {"README.md": ("100644", "blob", "1" * 40)}
        head_tree = dict(base_tree)
        head_tree.update({
            path: (
                "100644", "blob",
                knowledge_batch.auto_adoption.blob_id(content),
            )
            for path, content in files.items()
        })
        endpoint._git_tree_entries = mock.Mock(
            side_effect=[base_tree, head_tree],
        )
        endpoint._git_blob = mock.Mock(return_value="d" * 40)
        authority = {
            "receipt": {
                "repository": "yohi/agent-compass",
                "issue_number": 17,
                "workflow_id": 900,
                "workflow_path": ".github/workflows/knowledge-pipeline.yml",
                "workflow_blob_sha": "e" * 40,
                "job_name": "curate",
                "owner_login": "yohi",
                "bot_login": "github-actions[bot]",
                "bot_id": 41898282,
                "github_app_id": 15368,
                "github_app_slug": "github-actions",
                "control_epoch": 1,
                "master_sha": base,
            },
            "validation": {
                "repository": "yohi/agent-compass",
                "workflow_path": ".github/workflows/validate.yml",
                "workflow_blob_sha": "d" * 40,
                "run_id": run_id,
                "run_attempt": attempt,
                "job_id": job_id,
                "control_epoch": 1,
                "master_sha": base,
            },
        }

        snapshot = endpoint.validation_snapshot(
            batch_id, base, head, (authority["receipt"], authority["validation"]),
        )

        self.assertEqual(snapshot["tree"], files)
        self.assertEqual(snapshot["checks"], {
            "head_sha": head,
            "required": ["test"],
            "runs": {"test": {"head_sha": head, "conclusion": "success"}},
        })
        self.assertEqual(snapshot["run"]["event"], "pull_request")
        self.assertEqual(snapshot["run"]["branch"], branch)
        self.assertEqual(
            snapshot["contexts"][receipt["items"][0]["candidate_id"]]
            ["candidate_state"],
            "BATCHED",
        )
        plan = receipt_batch_plan(base)
        candidate = plan["items"][0]["candidate"]
        decision = make_curator_result(candidate, binding)["decision"]
        endpoint._git_tree_entries.side_effect = [base_tree, head_tree] * 2
        with mock.patch.object(knowledge_batch, "authenticate_receipt", return_value=decision):
            validated = knowledge_batch.validate_batch(plan, base, head, endpoint, authority)
        self.assertTrue(validated["valid"])
        self.assertTrue(all(method == "GET" for method, _path, _body in api.calls))
        rules_url = "repos/yohi/agent-compass/rules/branches/master?per_page=100&page=1"
        rules = api.responses[rules_url]
        api.responses[rules_url] = rules[:1]
        with self.assertRaisesRegex(ValueError, "github_required_checks_empty"):
            endpoint.validation_snapshot(batch_id, base, head, authority)
        api.responses[rules_url] = rules
        checks_url = f"repos/yohi/agent-compass/commits/{head}/check-runs?per_page=100&page=1"
        original_checks = api.responses[checks_url]
        for conclusion in ("failure", "cancelled", "skipped", None):
            api.responses[checks_url] = {"total_count": 1, "check_runs": [
                {**original_checks["check_runs"][0], "conclusion": conclusion}]}
            with self.assertRaisesRegex(ValueError, "github_required_checks_pending"):
                endpoint.validation_snapshot(batch_id, base, head, authority)
        api.responses[checks_url] = original_checks
        api.responses["repos/yohi/agent-compass/pulls/71"] = []
        with self.assertRaisesRegex(ValueError, "github_validation_pull_identity"):
            endpoint.validation_snapshot(batch_id, base, head, authority)
        api.responses["repos/yohi/agent-compass/pulls/71"] = pull
        files[f"adoptions/{batch_id}.json"] = "[]\n"
        endpoint._git_tree_entries.side_effect = [base_tree, head_tree]
        with self.assertRaisesRegex(ValueError, "github_validation_receipt_identity"):
            endpoint.validation_snapshot(batch_id, base, head, authority)

    def test_merge_batch_uses_exact_validated_head_and_normal_merge(self):
        endpoint_type = self.require_endpoint()
        base, head = "a" * 40, "b" * 40
        batch_id, files, expected_tree = receipt_batch_files(base)
        receipt = json.loads(files[f"adoptions/{batch_id}.json"])
        branch = f"knowledge-batches/{batch_id}"
        validation = {
            "valid": True,
            "status": "VALIDATED",
            "batch_id": batch_id,
            "base": base,
            "head": head,
            "branch": branch,
            "expected_tree": expected_tree,
            "record_digests": receipt["record_digests"],
        }
        receipt_authority = {
            "repository": "yohi/agent-compass",
            "issue_number": 17,
            "workflow_id": 900,
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "workflow_blob_sha": "e" * 40,
            "job_name": "curate",
            "owner_login": "yohi",
            "bot_login": "github-actions[bot]",
            "bot_id": 41898282,
            "github_app_id": 15368,
            "github_app_slug": "github-actions",
            "control_epoch": 1,
            "master_sha": base,
        }
        validation_authority = {
            "repository": "yohi/agent-compass",
            "workflow_path": ".github/workflows/validate.yml",
            "workflow_blob_sha": "d" * 40,
            "run_id": 501,
            "run_attempt": 1,
            "job_id": 808,
            "control_epoch": 1,
            "master_sha": base,
        }
        pull = {
            "number": 71,
            "state": "open",
            "draft": False,
            "head": {
                "ref": branch,
                "sha": head,
                "repo": {"full_name": "yohi/agent-compass"},
            },
            "base": {
                "ref": "master",
                "sha": base,
                "repo": {"full_name": "yohi/agent-compass"},
            },
        }
        merge_sha = "c" * 40
        api = RecordingAPI({
            f"repos/yohi/agent-compass/pulls/71/merge": {
                "sha": merge_sha,
                "merged": True,
                "message": "Pull Request successfully merged",
            },
        })
        endpoint = endpoint_type(api=api, env={})
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {
                batch_id: {
                    "status": "PREPARED",
                    "base": base,
                    "branch": branch,
                    "head": head,
                    "pr_number": 71,
                    "expected_tree": expected_tree,
                    "file_digests": receipt["file_digests"],
                    "record_digests": receipt["record_digests"],
                    "policy_identity": receipt["policy_identity"],
                    "control_epoch": 1,
                },
            },
        })
        endpoint._validation_authorities[batch_id] = {
            "receipt": receipt_authority,
            "validation": validation_authority,
        }
        endpoint._pull_for_batch = mock.Mock(return_value=pull)
        endpoint.read_batch = mock.Mock(return_value={
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": head,
            "pr_number": 71,
            "expected_tree": expected_tree,
            "files": files,
        })
        endpoint.validation_snapshot = mock.Mock(return_value={
            "base": base,
            "head": head,
            "branch": branch,
            "protected": True,
        })
        endpoint.current_control_epoch = mock.Mock(return_value=1)
        endpoint.current_ref = mock.Mock(
            side_effect=[base, head, base, head],
        )

        result = endpoint.merge_batch(batch_id, base, head, validation)

        self.assertEqual(result, {"merged": True, "merge_sha": merge_sha})
        self.assertEqual(api.calls, [
            (
                "PUT",
                "repos/yohi/agent-compass/pulls/71/merge",
                {"sha": head, "merge_method": "merge"},
            ),
        ])

    def test_merge_batch_rejects_validation_tree_mismatch_before_write(self):
        endpoint_type = self.require_endpoint()
        base, head = "a" * 40, "b" * 40
        batch_id, files, expected_tree = receipt_batch_files(base)
        receipt = json.loads(files[f"adoptions/{batch_id}.json"])
        endpoint = endpoint_type(api=RecordingAPI({}), env={})
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {
                batch_id: {
                    "status": "PREPARED",
                    "base": base,
                    "branch": f"knowledge-batches/{batch_id}",
                    "head": head,
                    "pr_number": 71,
                    "expected_tree": expected_tree,
                    "file_digests": receipt["file_digests"],
                    "record_digests": receipt["record_digests"],
                    "policy_identity": receipt["policy_identity"],
                    "control_epoch": 1,
                },
            },
        })
        endpoint._validation_authorities[batch_id] = {
            "receipt": {
                "repository": "yohi/agent-compass",
                "issue_number": 17,
                "workflow_id": 900,
                "workflow_path": ".github/workflows/knowledge-pipeline.yml",
                "workflow_blob_sha": "e" * 40,
                "job_name": "curate",
                "owner_login": "yohi",
                "bot_login": "github-actions[bot]",
                "bot_id": 41898282,
                "github_app_id": 15368,
                "github_app_slug": "github-actions",
                "control_epoch": 1,
                "master_sha": base,
            },
            "validation": {
                "repository": "yohi/agent-compass",
                "workflow_path": ".github/workflows/validate.yml",
                "workflow_blob_sha": "d" * 40,
                "run_id": 501,
                "run_attempt": 1,
                "job_id": 808,
                "control_epoch": 1,
                "master_sha": base,
            },
        }
        endpoint._pull_for_batch = mock.Mock()
        endpoint.read_batch = mock.Mock()
        endpoint.validation_snapshot = mock.Mock()
        invalid = {
            "valid": True,
            "status": "VALIDATED",
            "batch_id": batch_id,
            "base": base,
            "head": head,
            "branch": f"knowledge-batches/{batch_id}",
            "expected_tree": "0" * 64,
            "record_digests": receipt["record_digests"],
        }

        with self.assertRaisesRegex(ValueError, "github_merge"):
            endpoint.merge_batch(batch_id, base, head, invalid)

        endpoint._pull_for_batch.assert_not_called()
        endpoint.read_batch.assert_not_called()
        endpoint.validation_snapshot.assert_not_called()
        self.assertEqual(endpoint._api.calls, [])

    def test_owner_retirement_approval_requires_exact_fresh_owner_comment(self):
        batch = {"batch_id": "d" * 64, "base": "a" * 40, "head": "b" * 40,
                 "pr_number": 71, "control_epoch": 7}
        master = "c" * 40
        body = knowledge_state.retirement_approval_text(batch, master)
        url = "https://api.github.com/repos/yohi/agent-compass/issues/71"
        owner = {"login": "yohi", "id": 42, "type": "User"}
        row = {"id": 19, "body": body, "issue_url": url, "user": owner,
               "author_association": "OWNER", "performed_via_github_app": None,
               "created_at": "2026-12-10T00:00:00Z", "updated_at": "2026-12-10T00:00:00Z"}
        list_path = "repos/yohi/agent-compass/issues/71/comments?per_page=100&page=1"
        detail_path = "repos/yohi/agent-compass/issues/comments/19"
        responses = {"repos/yohi/agent-compass": {"full_name": "yohi/agent-compass", "owner": owner},
                     list_path: [row], detail_path: row}
        api = RecordingAPI(responses)
        endpoint = self.require_endpoint()(api=api, env={})
        self.assertEqual(endpoint.owner_retirement_approval(batch, master),
                         {"comment_id": 19, "sha256": hashlib.sha256(body.encode()).hexdigest()})
        for changed in (
            {"user": {**owner, "id": 99}}, {"author_association": "MEMBER"},
            {"performed_via_github_app": {"id": 1}}, {"updated_at": "2026-12-11T00:00:00Z"},
            {"body": body + " extra"}, {"id": 20},
        ):
            api.responses[detail_path] = {**row, **changed}
            self.assertIsNone(endpoint.owner_retirement_approval(batch, master))
        api.responses[detail_path] = row
        api.responses[list_path] = [row, {**row, "id": 20}]
        self.assertIsNone(endpoint.owner_retirement_approval(batch, master))
        api.responses[list_path] = [row]
        self.assertIsNone(endpoint.owner_retirement_approval(batch, "e" * 40))
        self.assertIsNone(endpoint.owner_retirement_approval({**batch, "control_epoch": 8}, master))
        api.responses[list_path] = knowledge_github.GitHubAPIError(503)
        self.assertIsNone(endpoint.owner_retirement_approval(batch, master))
        self.assertTrue(all(method == "GET" for method, _path, _body in api.calls))

    def test_owner_semantic_recovery_approval_requires_exact_fresh_owner_comment(self):
        batch = {"batch_id": "d" * 64, "base": "a" * 40, "head": "b" * 40,
                 "pr_number": 78, "control_epoch": 4}
        master = "c" * 40
        body = knowledge_state.semantic_recovery_approval_text(batch, master)
        url = "https://api.github.com/repos/yohi/agent-compass/issues/78"
        owner = {"login": "yohi", "id": 42, "type": "User"}
        row = {"id": 29, "body": body, "issue_url": url, "user": owner,
               "author_association": "OWNER", "performed_via_github_app": None,
               "created_at": "2026-12-21T00:00:00Z",
               "updated_at": "2026-12-21T00:00:00Z"}
        list_path = "repos/yohi/agent-compass/issues/78/comments?per_page=100&page=1"
        detail_path = "repos/yohi/agent-compass/issues/comments/29"
        responses = {
            "repos/yohi/agent-compass": {"full_name": "yohi/agent-compass", "owner": owner},
            list_path: [row],
            detail_path: row,
        }
        api = RecordingAPI(responses)
        endpoint = self.require_endpoint()(api=api, env={})

        self.assertEqual(endpoint.owner_semantic_recovery_approval(batch, master), {
            "comment_id": 29, "sha256": hashlib.sha256(body.encode()).hexdigest(),
        })
        api.responses[detail_path] = {**row, "body": body + " edited"}
        self.assertIsNone(endpoint.owner_semantic_recovery_approval(batch, master))
        api.responses[detail_path] = row
        self.assertIsNone(endpoint.owner_semantic_recovery_approval(
            {**batch, "head": "e" * 40}, master,
        ))
        self.assertTrue(all(method == "GET" for method, _path, _body in api.calls))

    def test_closed_unmerged_batch_proof_requires_exact_pr_deleted_ref_and_ancestry(self):
        base, head, current = "a" * 40, "b" * 40, "c" * 40
        batch_id = "d" * 64
        branch = f"knowledge-batches/{batch_id}"
        row = {"batch_id": batch_id, "base": base, "head": head, "pr_number": 71}
        pull = {
            "number": 71, "state": "closed", "merged": False, "merged_at": None,
            "head": {"ref": branch, "sha": head, "repo": {"full_name": "yohi/agent-compass"}},
            "base": {"ref": "master", "repo": {"full_name": "yohi/agent-compass"}},
        }
        responses = {
            f"repos/yohi/agent-compass/compare/{head}...{current}": {
                "status": "diverged", "merge_base_commit": {"sha": base},
            },
            "repos/yohi/agent-compass/pulls/71": pull,
        }
        endpoint = self.require_endpoint()(api=RecordingAPI(responses), env={})
        endpoint.canonical_merge = mock.Mock(return_value={"status": "NOT_MERGED"})
        endpoint._git_tree_entries = mock.Mock(return_value={})
        endpoint.current_ref = mock.Mock(side_effect=lambda ref: current if ref == "master" else None)
        self.assertEqual(endpoint.closed_unmerged_batch(row, current), {
            "master_sha": current, "pr_number": 71, "head": head,
            "reason": "owner_closed_unmerged_branch_deleted",
        })
        for change in ({"state": "open"}, {"merged": True}, {"merged_at": "2026-12-09T00:00:00Z"}):
            responses["repos/yohi/agent-compass/pulls/71"] = {**pull, **change}
            self.assertIsNone(endpoint.closed_unmerged_batch(row, current))
        responses["repos/yohi/agent-compass/pulls/71"] = pull
        endpoint.current_ref = mock.Mock(side_effect=lambda ref: current if ref == "master" else head)
        self.assertIsNone(endpoint.closed_unmerged_batch(row, current))
        endpoint.current_ref = mock.Mock(side_effect=lambda ref: current if ref == "master" else None)
        endpoint.canonical_merge.return_value = {"status": "RACE"}
        self.assertIsNone(endpoint.closed_unmerged_batch(row, current))
        endpoint.canonical_merge.return_value = {"status": "NOT_MERGED"}
        endpoint._git_tree_entries.return_value = {f"adoptions/{batch_id}.json": ("100644", "blob", head)}
        self.assertIsNone(endpoint.closed_unmerged_batch(row, current))

    def test_canonical_merge_proves_exact_first_parent_batch_tree(self):
        endpoint_type = self.require_endpoint()
        base, head, merge_sha = "a" * 40, "b" * 40, "c" * 40
        batch_id, files, expected_tree = receipt_batch_files(base)
        receipt_path = f"adoptions/{batch_id}.json"
        receipt = json.loads(files[receipt_path])
        file_digests = {
            path: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for path, content in files.items()
        }
        record_digests = receipt["record_digests"]
        base_tree = {"README.md": ("100644", "blob", "1" * 40)}
        content_by_blob = {}
        merge_tree = dict(base_tree)
        for path, content in files.items():
            blob = knowledge_batch.auto_adoption.blob_id(content)
            merge_tree[path] = ("100644", "blob", blob)
            content_by_blob[blob] = content.encode("utf-8")
        api = RecordingAPI({
            f"repos/yohi/agent-compass/git/commits/{merge_sha}": {
                "sha": merge_sha,
                "tree": {"sha": "2" * 40},
                "parents": [{"sha": base}, {"sha": head}],
            },
        })
        endpoint = endpoint_type(api=api, env={})
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {
                batch_id: {
                    "batch_id": batch_id,
                    "status": "PREPARED",
                    "base": base,
                    "branch": f"knowledge-batches/{batch_id}",
                    "head": head,
                    "expected_tree": expected_tree,
                    "file_digests": file_digests,
                    "record_digests": record_digests,
                    "policy_identity": receipt["policy_identity"],
                    "control_epoch": receipt["control_epoch"],
                    "receipt_path": receipt_path,
                },
            },
        })
        endpoint.current_ref = mock.Mock(side_effect=[merge_sha, merge_sha])
        endpoint._git_tree_entries = mock.Mock(
            side_effect=[merge_tree, base_tree],
        )
        endpoint._git_blob_bytes = mock.Mock(
            side_effect=lambda blob: content_by_blob[blob],
        )

        proof = endpoint.canonical_merge(batch_id)

        self.assertEqual(proof, {
            "status": "MERGED",
            "ancestor": True,
            "base": base,
            "batch_id": batch_id,
            "tree_digest": expected_tree,
            "receipt_digest": file_digests[receipt_path],
            "record_digests": record_digests,
            "merge_sha": merge_sha,
        })
        self.assertEqual(
            [method for method, _path, _payload in api.calls],
            ["GET"],
        )

    def _assert_refetched_pages_run_identity_changes_rejected(
        self, endpoint, run, batch_id, merge_sha, verifier, expected_event,
    ):
        valid_run = dict(run)
        wrong_event = (
            "workflow_dispatch" if expected_event == "push" else "push"
        )
        invalid_runs = (
            ("run_id", {"id": 90}),
            ("workflow_id", {"workflow_id": 49}),
            ("workflow_path", {"path": ".github/workflows/other.yml"}),
            ("repository", {"repository": {"full_name": "attacker/repo"}}),
            ("head_repository", {
                "head_repository": {"full_name": "attacker/repo"},
            }),
            ("head_branch", {"head_branch": "feature"}),
            ("head_sha", {"head_sha": "b" * 40}),
            ("event", {"event": wrong_event}),
            ("run_attempt", {"run_attempt": 2}),
            ("status", {"status": "in_progress"}),
            ("conclusion", {"conclusion": "failure"}),
        )
        for identity, changes in invalid_runs:
            with self.subTest(identity=identity, expected_event=expected_event):
                run.clear()
                run.update(valid_run)
                run.update(changes)
                reason = (
                    "github_publication_owner_identity"
                    if expected_event == "workflow_dispatch"
                    and identity in {"repository", "head_repository"}
                    else "github_publication_run_changed"
                )
                with self.assertRaisesRegex(
                    ValueError, reason,
                ):
                    verifier(batch_id, merge_sha)
        run.clear()
        run.update(valid_run)

    @mock.patch.object(knowledge_github, "datetime", wraps=datetime)
    def test_assisted_historical_publication_requires_exact_verified_artifact(
        self, datetime_mock,
    ):
        import check_portal

        datetime_mock.now.return_value = datetime(
            2026, 12, 20, 13, 11, 13, tzinfo=timezone.utc,
        )
        merge_sha, master = "c" * 40, "d" * 40
        batch_id, row, proof = publication_batch_fixture("a" * 40, merge_sha)
        manifest, raw, digest, name, repo, health_path, artifact = (
            historical_publication_artifact_fixture(owner_id=17)
        )
        run = {
            "id": 91,
            "workflow_id": 50,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "created_at": "2026-12-05T10:00:00Z",
            "updated_at": "2026-12-05T10:01:00Z",
            "event": "push",
            "head_sha": merge_sha,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "repository": repo,
            "head_repository": repo,
        }
        health = {"id": 92, "workflow_id": 51, "path": health_path,
                  "event": "workflow_run", "head_branch": "master", "head_sha": merge_sha,
                  "run_attempt": 1, "status": "completed", "conclusion": "success",
                  "created_at": "2026-12-05T10:02:00Z",
                  "repository": repo, "head_repository": repo}
        artifact["workflow_run"]["head_sha"] = merge_sha
        prefix = "repos/" + knowledge_github.REPOSITORY
        responses = historical_publication_api_responses(
            prefix, repo, artifact, health_path, merge_sha, health,
        )
        add_matching_publication_blobs(
            responses, prefix, merge_sha, master, health_path,
        )
        api = RecordingAPI(responses)
        endpoint = knowledge_github.GitHubPipelineEndpoint(api=api, env={})
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {"batches": {batch_id: row}})
        endpoint.canonical_merge = mock.Mock(return_value=proof)
        endpoint.current_ref = mock.Mock(return_value=master)
        endpoint._pages_run_status = mock.Mock(return_value={
            "status": "SUCCESS", "run_id": 91, "run_attempt": 1,
            "workflow_id": 50,
        })
        endpoint.get_run = mock.Mock(side_effect={91: run, 92: health}.__getitem__)
        endpoint._download_manifest_archive = mock.Mock(return_value=raw)
        endpoint.get_attempt_jobs = mock.Mock(return_value={"jobs": [{
            "id": 94, "name": "health", "status": "completed", "conclusion": "success",
            "steps": [{"name": step, "status": "completed", "conclusion": "success"}
                      for step in (
                          "Download manifest from the completed Pages run attempt",
                          "Verify published exact snapshot (deployment runs) and endpoint bytes",
                      )],
        }]})
        log = "\n".join((
            f"name: {name}", "run-id: 91",
            f"- {name} (ID: 93, Size: {len(raw)}, Expected Digest: {digest})",
            f"Published portal manifest and {len(check_portal.ENDPOINTS)} agent endpoints verified: "
            + "9" * 64,
        ))
        endpoint._log_fetcher = mock.Mock(return_value=log)
        assisted_result = endpoint.verify_assisted_publication(batch_id, merge_sha)
        self.assertEqual(assisted_result, {
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "build_date": "2026-12-05", "run_id": 91, "run_attempt": 1,
        })
        self._assert_refetched_pages_run_identity_changes_rejected(
            endpoint, run, batch_id, merge_sha,
            endpoint.verify_assisted_publication, "push",
        )
        # A successful health job for a different upstream attempt proves nothing.
        endpoint._log_fetcher.return_value = log.replace("run-id: 91", "run-id: 90")
        self.assertEqual(endpoint.verify_assisted_publication(batch_id, merge_sha),
                         {"status": "PUBLICATION_PENDING"})
        endpoint._log_fetcher.return_value = log
        endpoint._download_manifest_archive.return_value = raw + b"!"
        with self.assertRaisesRegex(ValueError, "github_manifest_archive_digest"):
            endpoint.verify_assisted_publication(batch_id, merge_sha)
        endpoint._download_manifest_archive.return_value = raw
        artifact["expired"] = True
        with self.assertRaisesRegex(ValueError, "github_publication_evidence_expired"):
            endpoint.verify_assisted_publication(batch_id, merge_sha)
        artifact["expired"] = False
        responses[f"{prefix}/contents/{health_path}?ref={master}"]["sha"] = "0" * 40
        with self.assertRaisesRegex(ValueError, "github_publication_verifier_changed"):
            endpoint.verify_assisted_publication(batch_id, merge_sha)
        self.assertTrue(all(method == "GET" for method, _, _ in api.calls))

    @mock.patch.object(knowledge_github, "datetime", wraps=datetime)
    def test_historical_owner_manual_publication_checks_numeric_owner_identity(
        self, datetime_mock,
    ):
        import check_portal

        datetime_mock.now.return_value = datetime(
            2026, 12, 20, 13, 11, 13, tzinfo=timezone.utc,
        )
        merge_sha, master = "c" * 40, "d" * 40
        batch_id, row, proof = publication_batch_fixture("a" * 40, merge_sha)
        manifest, raw, digest, name, repo, health_path, artifact = (
            historical_publication_artifact_fixture(owner_id=5344985)
        )
        run = {
            "id": 91, "workflow_id": 50,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master", "head_sha": merge_sha,
            "event": "workflow_dispatch", "run_attempt": 1,
            "status": "completed", "conclusion": "success",
            "created_at": "2026-12-05T10:00:00Z",
            "updated_at": "2026-12-05T10:01:00Z",
            "repository": repo, "head_repository": repo,
            "actor": {"id": 5344985, "login": "yohi"},
            "triggering_actor": {"id": 5344985, "login": "yohi"},
        }
        health = {
            "id": 92, "workflow_id": 51, "path": health_path,
            "event": "workflow_run", "head_branch": "master",
            "head_sha": merge_sha, "run_attempt": 1,
            "status": "completed", "conclusion": "success",
            "created_at": "2026-12-05T10:02:00Z",
            "updated_at": "2026-12-05T10:03:00Z",
            "repository": repo, "head_repository": repo,
        }
        artifact["workflow_run"]["head_sha"] = merge_sha
        prefix = "repos/" + knowledge_github.REPOSITORY
        responses = historical_publication_api_responses(
            prefix, repo, artifact, health_path, merge_sha, health,
        )
        responses[
            f"{prefix}/actions/workflows/50/runs?branch=master&head_sha={merge_sha}"
            "&per_page=100&page=1&event=workflow_dispatch"
        ] = {
            "total_count": 1,
            "workflow_runs": [{
                "id": 91, "workflow_id": 50,
                "path": ".github/workflows/pages.yml",
                "head_branch": "master", "head_sha": merge_sha,
                "event": "workflow_dispatch", "run_attempt": 1,
                "created_at": "2026-12-05T10:00:00Z",
                "status": "completed",
                "repository": repo, "head_repository": repo,
            }],
        }
        add_matching_publication_blobs(
            responses, prefix, merge_sha, master, health_path,
        )
        api = RecordingAPI(responses)
        endpoint = knowledge_github.GitHubPipelineEndpoint(api=api, env={})
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {"batches": {batch_id: row}})
        endpoint.canonical_merge = mock.Mock(return_value=proof)
        endpoint.current_ref = mock.Mock(return_value=master)
        endpoint._pages_run_status = mock.Mock(return_value={
            "status": "SUCCESS", "run_id": 91, "run_attempt": 1,
            "workflow_id": 50,
        })
        endpoint.get_run = mock.Mock(side_effect={91: run, 92: health}.__getitem__)
        endpoint._download_manifest_archive = mock.Mock(return_value=raw)
        endpoint.get_attempt_jobs = mock.Mock(return_value={"jobs": [{
            "id": 94, "name": "health", "status": "completed",
            "conclusion": "success",
            "steps": [{"name": step, "status": "completed", "conclusion": "success"}
                      for step in (
                          "Download manifest from the completed Pages run attempt",
                          "Verify published exact snapshot (deployment runs) and endpoint bytes",
                      )],
        }]})
        endpoint._log_fetcher = mock.Mock(return_value="\n".join((
            f"name: {name}", "run-id: 91",
            f"- {name} (ID: 93, Size: {len(raw)}, Expected Digest: {digest})",
            f"Published portal manifest and {len(check_portal.ENDPOINTS)} agent endpoints verified: "
            + "9" * 64,
        )))

        result = endpoint.verify_historical_publication(batch_id, merge_sha)

        self.assertEqual(result, {
            "kind": "OWNER_MANUAL_PAGES",
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "build_date": "2026-12-05",
            "run_id": 91, "run_attempt": 1,
            "health_run_id": 92, "health_run_attempt": 1,
            "artifact_id": 93, "artifact_sha256": hashlib.sha256(raw).hexdigest(),
            "pages_workflow_id": 50, "health_workflow_id": 51,
        })
        datetime_mock.now.return_value = datetime(
            2026, 12, 20, 13, 11, 14, tzinfo=timezone.utc,
        )
        with self.assertRaisesRegex(
            ValueError, "github_publication_evidence_expired",
        ):
            endpoint.verify_historical_publication(batch_id, merge_sha)
        datetime_mock.now.return_value = datetime(
            2026, 12, 20, 13, 11, 13, tzinfo=timezone.utc,
        )
        self._assert_refetched_pages_run_identity_changes_rejected(
            endpoint, run, batch_id, merge_sha,
            endpoint.verify_historical_publication, "workflow_dispatch",
        )
        run["actor"] = {"id": 999, "login": "yohi"}
        with self.assertRaisesRegex(ValueError, "github_publication_owner_identity"):
            endpoint.verify_historical_publication(batch_id, merge_sha)
        self.assertTrue(all(method == "GET" for method, _, _ in api.calls))

    def test_expected_publication_manifest_uses_pinned_date_across_utc_midnight(self):
        endpoint_type = self.require_endpoint()
        base, merge_sha = "a" * 40, "c" * 40
        batch_id, row, proof = publication_batch_fixture(base, merge_sha)
        row["publication_dispatch"] = {
            "merge_sha": merge_sha,
            "manifest_sha256": "e" * 64,
            "build_date": "2026-12-05",
            "attempt": 1,
            "run_id": None,
        }
        workflow_id, run_id = 44, 909
        run = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "created_at": "2026-12-06T00:01:00Z",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/pages.yml": {
                "id": workflow_id,
                "path": ".github/workflows/pages.yml",
            },
            f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
            f"?ref={merge_sha}": {
                "type": "file",
                "path": ".github/workflows/pages.yml",
                "sha": "d" * 40,
            },
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/runs"
            f"?branch=master&head_sha={merge_sha}&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [run],
            },
        })
        manifest = (
            b'{"schema_version":1,"base_url":"https://yohi.github.io/'
            b'agent-compass/","files":{}}'
        )
        builder = mock.Mock(return_value=manifest)
        endpoint = endpoint_type(
            api=api, env={}, publication_builder=builder,
        )
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {batch_id: row},
        })
        endpoint.canonical_merge = mock.Mock(return_value=proof)

        self.assertEqual(
            endpoint.publication_build_date(batch_id, merge_sha),
            "2026-12-05",
        )
        manifest_sha = endpoint.expected_publication_manifest(
            batch_id, merge_sha,
        )

        self.assertEqual(
            manifest_sha, hashlib.sha256(manifest).hexdigest(),
        )
        builder.assert_called_once_with(merge_sha, "2026-12-05")
        self.assertTrue(all(method == "GET" for method, _path, _body in api.calls))

        row.pop("publication_dispatch")
        endpoint._publication_manifests.clear()
        self.assertEqual(
            endpoint.publication_build_date(batch_id, merge_sha),
            "2026-12-06",
        )
        endpoint.expected_publication_manifest(batch_id, merge_sha)
        self.assertEqual(
            builder.call_args_list[-1].args,
            (merge_sha, "2026-12-06"),
        )
        row["status"] = "PUBLISHED"
        row["published_build_date"] = "2026-12-05"
        row["publication_manifest_sha256"] = manifest_sha
        self.assertEqual(
            endpoint.publication_build_date(batch_id, merge_sha), "2026-12-05",
        )

    def test_publication_manifest_build_fails_closed_on_shallow_repository(self):
        endpoint_type = self.require_endpoint()
        endpoint = endpoint_type(api=RecordingAPI({}), env={})
        shallow = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"true\n", stderr=b"",
        )
        with mock.patch(
            "knowledge_github.subprocess.run", return_value=shallow,
        ) as run:
            with self.assertRaisesRegex(
                ValueError, "github_publication_history_incomplete",
            ):
                endpoint._build_publication_manifest("c" * 40, "2026-12-05")
        run.assert_called_once()

    def test_verify_publication_uses_persisted_dispatch_run_and_date(self):
        endpoint_type = self.require_endpoint()
        base, merge_sha = "a" * 40, "c" * 40
        batch_id, row, proof = publication_batch_fixture(base, merge_sha)
        manifest = b'{"schema_version":1,"base_url":"https://yohi.github.io/agent-compass/","files":{}}'
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        row["publication_dispatch"] = {
            "merge_sha": merge_sha,
            "manifest_sha256": manifest_sha,
            "build_date": "2026-12-05",
            "attempt": 1,
            "run_id": 909,
        }
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={},
            portal_verifier=lambda expected: expected == manifest,
        )
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {batch_id: row},
        })
        endpoint.canonical_merge = mock.Mock(return_value=proof)
        endpoint.expected_publication_manifest = mock.Mock(
            return_value=manifest_sha,
        )
        endpoint._publication_manifests[(batch_id, merge_sha)] = {
            "bytes": manifest,
            "run_id": None,
            "build_date": "2026-12-05",
        }
        endpoint._pages_run_status = mock.Mock(return_value={
            "status": "SUCCESS",
            "run_id": 909,
            "run_attempt": 1,
        })

        observed = endpoint.verify_publication(batch_id)

        self.assertEqual(observed, {
            "manifest_sha256": manifest_sha, "run_id": 909, "run_attempt": 1,
        })
        endpoint.expected_publication_manifest.assert_called_once_with(
            batch_id, merge_sha, build_date="2026-12-05",
        )
        endpoint._pages_run_status.assert_called_once_with(
            merge_sha, run_id=909, expected_event="workflow_dispatch",
        )

    def test_verify_publication_rejects_push_run_for_dispatch_intent(self):
        endpoint_type = self.require_endpoint()
        base, merge_sha = "a" * 40, "c" * 40
        batch_id, row, _proof = publication_batch_fixture(base, merge_sha)
        manifest = b'{"schema_version":1,"base_url":"https://yohi.github.io/agent-compass/","files":{}}'
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        run_id, workflow_id = 808, 44
        row["publication_dispatch"] = {
            "merge_sha": merge_sha,
            "manifest_sha256": manifest_sha,
            "build_date": "2026-12-05",
            "attempt": 1,
            "run_id": run_id,
        }
        push_run = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "created_at": "2026-12-05T23:59:00Z",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/pages.yml": {
                "id": workflow_id,
                "path": ".github/workflows/pages.yml",
            },
            f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
            f"?ref={merge_sha}": {
                "type": "file",
                "path": ".github/workflows/pages.yml",
                "sha": "d" * 40,
            },
            f"repos/yohi/agent-compass/actions/runs/{run_id}": push_run,
            f"repos/yohi/agent-compass/actions/runs/{run_id}/attempts/1"
            "/jobs?per_page=100&page=1": {
                "total_count": 0,
                "jobs": [],
            },
        })
        endpoint = endpoint_type(
            api=api, env={}, portal_verifier=lambda _expected: True,
        )
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {batch_id: row},
        })
        endpoint.expected_publication_manifest = mock.Mock(
            return_value=manifest_sha,
        )

        with self.assertRaisesRegex(ValueError, "github_pages_run_changed"):
            endpoint.verify_publication(batch_id)

    def test_schedule_pages_run_is_not_a_normal_publication_success(self):
        endpoint_type = self.require_endpoint()
        merge_sha = "c" * 40
        run = {
            "id": 701,
            "workflow_id": 44,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "schedule",
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }

        with self.assertRaisesRegex(ValueError, "github_pages_run_changed"):
            endpoint_type._validate_pages_run_identity(
                run, 701, 1, 44, merge_sha, None,
                error_code="github_pages_run_changed",
                require_success=True,
            )
        endpoint_type._validate_pages_run_identity(
            run, 701, 1, 44, merge_sha, "schedule",
            error_code="github_pages_run_changed",
            require_success=True,
        )

    def test_normal_publication_verification_does_not_accept_schedule_only(self):
        endpoint_type = self.require_endpoint()
        merge_sha = "c" * 40
        batch_id, row, _proof = publication_batch_fixture("a" * 40, merge_sha)
        expected_manifest = "d" * 64
        schedule_run = {
            "id": 701,
            "workflow_id": 44,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "schedule",
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-12-30T00:00:00Z",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={},
            portal_verifier=lambda _expected: True,
        )
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("e" * 40, {
            "batches": {batch_id: row},
        })
        endpoint.publication_build_date = mock.Mock(return_value="2026-12-30")
        endpoint.expected_publication_manifest = mock.Mock(
            return_value=expected_manifest,
        )
        manifest = b'{"schema_version":1,"base_url":"https://yohi.github.io/agent-compass/","files":{}}'
        endpoint._publication_manifests[(batch_id, merge_sha)] = {
            "bytes": manifest,
            "run_id": None,
            "build_date": "2026-12-30",
        }
        endpoint._pages_workflow_info = mock.Mock(return_value={
            "workflow_id": 44,
        })
        endpoint._pages_workflow_runs = mock.Mock(return_value=[schedule_run])
        endpoint.get_run = mock.Mock(return_value=schedule_run)

        with self.assertRaisesRegex(ValueError, "github_pages_run_changed"):
            endpoint.verify_publication(batch_id)

    def test_verify_publication_ignores_old_push_failure_for_new_intent(self):
        endpoint_type = self.require_endpoint()
        base, merge_sha = "a" * 40, "c" * 40
        batch_id, row, proof = publication_batch_fixture(base, merge_sha)
        row["publication_dispatch"] = {
            "merge_sha": merge_sha,
            "manifest_sha256": "e" * 64,
            "build_date": "2026-12-05",
            "attempt": 1,
            "run_id": None,
        }
        workflow_id, run_id = 44, 808
        push_run = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "push",
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": 1,
            "created_at": "2026-12-05T23:59:00Z",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }
        run_prefix = (
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/runs?"
        )
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/pages.yml": {
                "id": workflow_id,
                "path": ".github/workflows/pages.yml",
            },
            f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
            f"?ref={merge_sha}": {
                "type": "file",
                "path": ".github/workflows/pages.yml",
                "sha": "d" * 40,
            },
            run_prefix
            + f"branch=master&head_sha={merge_sha}&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [push_run],
            },
            run_prefix
            + f"branch=master&head_sha={merge_sha}&per_page=100&page=1"
            + "&event=workflow_dispatch": {
                "total_count": 0,
                "workflow_runs": [],
            },
            f"repos/yohi/agent-compass/actions/runs/{run_id}": push_run,
        })
        endpoint = endpoint_type(api=api, env={})
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {batch_id: row},
        })
        endpoint.canonical_merge = mock.Mock(return_value=proof)
        endpoint.expected_publication_manifest = mock.Mock(
            return_value="e" * 64,
        )

        observed = endpoint.verify_publication(batch_id)

        self.assertEqual(observed, {"status": "NOT_FOUND"})
        self.assertFalse(any(
            path == f"repos/yohi/agent-compass/actions/runs/{run_id}"
            for method, path, _body in api.calls
            if method == "GET"
        ))

    def test_publication_dispatch_attempt_counts_exact_existing_dispatches(self):
        endpoint_type = self.require_endpoint()
        base, merge_sha = "a" * 40, "c" * 40
        batch_id, row, proof = publication_batch_fixture(base, merge_sha)
        workflow_id, run_id = 44, 909
        run = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": 1,
            "created_at": "2026-12-05T23:59:00Z",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }
        dispatch_runs_path = (
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/runs"
            f"?branch=master&head_sha={merge_sha}&per_page=100&page=1"
            "&event=workflow_dispatch"
        )
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/pages.yml": {
                "id": workflow_id,
                "path": ".github/workflows/pages.yml",
            },
            f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
            f"?ref={merge_sha}": {
                "type": "file",
                "path": ".github/workflows/pages.yml",
                "sha": "d" * 40,
            },
            dispatch_runs_path: {
                "total_count": 1,
                "workflow_runs": [run],
            },
        })
        endpoint = endpoint_type(api=api, env={})
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {batch_id: row},
        })
        endpoint.canonical_merge = mock.Mock(return_value=proof)

        self.assertEqual(
            endpoint.publication_dispatch_attempt(batch_id, merge_sha),
            2,
        )
        self.assertEqual(
            endpoint._pages_dispatch_run_status(merge_sha, 2),
            {"status": "NOT_FOUND"},
        )
        api.responses[dispatch_runs_path] = {
            "total_count": 0,
            "workflow_runs": [],
        }
        self.assertEqual(
            endpoint.publication_dispatch_attempt(batch_id, merge_sha),
            1,
        )

    def test_verify_publication_requires_successful_pages_run_and_exact_manifest(self):
        endpoint_type = self.require_endpoint()
        base, merge_sha = "a" * 40, "c" * 40
        batch_id, row, proof = publication_batch_fixture(base, merge_sha)
        manifest = b'{"schema_version":1,"base_url":"https://yohi.github.io/agent-compass/"}'
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        row["status"] = "PUBLISHED"
        row["publication_manifest_sha256"] = manifest_sha
        row["published_build_date"] = "2026-12-05"
        endpoint = endpoint_type(
            api=RecordingAPI({}),
            env={},
            portal_verifier=lambda expected: expected == manifest,
        )
        endpoint.store = mock.Mock()
        endpoint.store.load.return_value = ("f" * 40, {
            "batches": {batch_id: row},
        })
        endpoint.canonical_merge = mock.Mock(return_value=proof)
        endpoint.expected_publication_manifest = mock.Mock(
            return_value=manifest_sha,
        )
        endpoint._publication_manifests[(batch_id, merge_sha)] = {
            "bytes": manifest,
            "run_id": 909,
            "build_date": "2026-12-05",
        }
        endpoint._pages_run_status = mock.Mock(return_value={
            "status": "SUCCESS",
            "run_id": 909,
            "run_attempt": 2,
        })

        observed = endpoint.verify_publication(batch_id)

        self.assertEqual(observed, {
            "manifest_sha256": manifest_sha, "run_id": 909, "run_attempt": 2,
        })
        endpoint.expected_publication_manifest.assert_called_once_with(
            batch_id, merge_sha, build_date="2026-12-05",
        )
        row["published_run_id"] = 909
        row["published_run_attempt"] = 2
        endpoint.verify_publication(batch_id)
        endpoint._pages_run_status.assert_called_with(
            merge_sha, run_id=909, expected_attempt=2,
        )
        endpoint._publication_manifests[(batch_id, merge_sha)]["bytes"] = b"wrong"
        self.assertEqual(endpoint.verify_publication(batch_id), {"status": "IN_PROGRESS"})
        endpoint._publication_manifests[(batch_id, merge_sha)]["bytes"] = manifest

        endpoint._portal_verifier = lambda _expected: False
        self.assertEqual(
            endpoint.verify_publication(batch_id),
            {"status": "OUTDATED"},
        )
        endpoint._portal_verifier = mock.Mock(side_effect=OSError("temporary failure"))
        self.assertEqual(
            endpoint.verify_publication(batch_id),
            {"status": "IN_PROGRESS"},
        )
        import check_portal
        endpoint._portal_verifier = None
        with mock.patch.object(check_portal, "verify",
                               side_effect=check_portal.PublishedManifestMismatch("different")):
            self.assertEqual(endpoint.verify_publication(batch_id), {"status": "OUTDATED"})
        with mock.patch.object(check_portal, "verify", side_effect=OSError("offline")):
            self.assertEqual(endpoint.verify_publication(batch_id), {"status": "IN_PROGRESS"})

    def test_pages_run_status_binds_exact_commit_attempt_and_deploy_job(self):
        endpoint_type = self.require_endpoint()
        merge_sha = "c" * 40
        workflow_id, run_id = 44, 909
        run = {
            "id": run_id,
            "workflow_id": workflow_id,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 2,
            "created_at": "2026-12-05T23:59:00Z",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/pages.yml": {
                "id": workflow_id,
                "path": ".github/workflows/pages.yml",
            },
            f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
            f"?ref={merge_sha}": {
                "type": "file",
                "path": ".github/workflows/pages.yml",
                "sha": "d" * 40,
            },
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/runs"
            f"?branch=master&head_sha={merge_sha}&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [run],
            },
            f"repos/yohi/agent-compass/actions/runs/{run_id}": run,
            f"repos/yohi/agent-compass/actions/runs/{run_id}/attempts/2"
            "/jobs?per_page=100&page=1": {
                "total_count": 2,
                "jobs": [
                    {
                        "id": 1,
                        "name": "build",
                        "status": "completed",
                        "conclusion": "success",
                    },
                    {
                        "id": 2,
                        "name": "deploy",
                        "status": "completed",
                        "conclusion": "success",
                    },
                ],
            },
        })
        endpoint = endpoint_type(api=api, env={})

        self.assertEqual(endpoint._pages_run_status(merge_sha), {
            "status": "SUCCESS",
            "run_id": run_id,
            "run_attempt": 2,
            "workflow_id": workflow_id,
        })
        self.assertEqual(endpoint._pages_run_status(
            merge_sha, run_id=run_id,
        ), {
            "status": "SUCCESS",
            "run_id": run_id,
            "run_attempt": 2,
            "workflow_id": workflow_id,
        })

        run["head_sha"] = "f" * 40
        with self.assertRaisesRegex(ValueError, "github_pages_run_identity"):
            endpoint._pages_run_status(merge_sha)
        with self.assertRaisesRegex(ValueError, "github_pages_run_changed"):
            endpoint._pages_run_status(merge_sha, run_id=run_id)

    def test_pages_run_status_returns_not_found_for_unindexed_direct_run_id(self):
        endpoint_type = self.require_endpoint()
        merge_sha, workflow_id, run_id = "c" * 40, 44, 909
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/pages.yml": {
                "id": workflow_id,
                "path": ".github/workflows/pages.yml",
            },
            f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
            f"?ref={merge_sha}": {
                "type": "file",
                "path": ".github/workflows/pages.yml",
                "sha": "d" * 40,
            },
            f"repos/yohi/agent-compass/actions/runs/{run_id}":
                knowledge_github.GitHubAPIError(404),
        })
        endpoint = endpoint_type(api=api, env={})

        self.assertEqual(
            endpoint._pages_run_status(merge_sha, run_id=run_id),
            {"status": "NOT_FOUND", "run_id": run_id},
        )
        self.assertEqual(
            [path for method, path, _ in api.calls if method == "GET"],
            [
                "repos/yohi/agent-compass/actions/workflows/pages.yml",
                f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
                f"?ref={merge_sha}",
                f"repos/yohi/agent-compass/actions/runs/{run_id}",
            ],
        )

    def test_pages_run_status_rejects_boolean_run_identity_fields(self):
        endpoint_type = self.require_endpoint()
        merge_sha = "c" * 40
        workflow_id = run_id = 1
        run = {
            "id": True,
            "workflow_id": True,
            "path": ".github/workflows/pages.yml",
            "head_branch": "master",
            "head_sha": merge_sha,
            "event": "push",
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": 1,
            "created_at": "2026-12-05T23:59:00Z",
            "repository": {"full_name": "yohi/agent-compass"},
            "head_repository": {"full_name": "yohi/agent-compass"},
        }
        api = RecordingAPI({
            "repos/yohi/agent-compass/actions/workflows/pages.yml": {
                "id": workflow_id,
                "path": ".github/workflows/pages.yml",
            },
            f"repos/yohi/agent-compass/contents/.github/workflows/pages.yml"
            f"?ref={merge_sha}": {
                "type": "file",
                "path": ".github/workflows/pages.yml",
                "sha": "d" * 40,
            },
            f"repos/yohi/agent-compass/actions/runs/{run_id}": run,
        })
        endpoint = endpoint_type(api=api, env={})

        with self.assertRaisesRegex(ValueError, "github_pages_run_changed"):
            endpoint._pages_run_status(merge_sha, run_id=run_id)

    def test_dispatch_pages_is_bound_to_current_canonical_merge(self):
        endpoint, api, batch_id, dispatch_path, workflow_id, row, merge_sha = (
            _dispatch_pages_fixture({
                "workflow_run_id": 909,
                "run_url": (
                    "https://api.github.com/repos/yohi/agent-compass/"
                    "actions/runs/909"
                ),
                "html_url": (
                    "https://github.com/yohi/agent-compass/actions/runs/909"
                ),
            })
        )

        result = endpoint.dispatch_pages(batch_id)

        self.assertEqual(result, {"workflow_run_id": 909})
        self.assertEqual(api.calls[-1], (
            "POST",
            f"repos/yohi/agent-compass/actions/workflows/{workflow_id}/dispatches",
            {
                "ref": "master",
                "inputs": {"build_date": "2026-12-05"},
            },
        ))

        row["publication_dispatch"]["run_id"] = 909
        self.assertFalse(endpoint.dispatch_pages(batch_id))

        endpoint.current_ref = mock.Mock(return_value="f" * 40)
        with self.assertRaisesRegex(ValueError, "github_pages_master_changed"):
            endpoint.dispatch_pages(batch_id)
        self.assertEqual(
            len([call for call in api.calls if call[0] == "POST"]),
            1,
        )

    def test_dispatch_pages_accepts_no_body_response(self):
        endpoint, api, batch_id, dispatch_path, _, _, _ = (
            _dispatch_pages_fixture(None)
        )

        self.assertTrue(endpoint.dispatch_pages(batch_id))
        self.assertEqual(api.calls[-1], (
            "POST",
            dispatch_path,
            {
                "ref": "master",
                "inputs": {"build_date": "2026-12-05"},
            },
        ))
        self.assertEqual(
            len([call for call in api.calls if call[0] == "POST"]),
            1,
        )

    def test_create_batch_writes_only_allowlisted_commit_and_normal_pr(self):
        endpoint_type = self.require_endpoint()
        (
            endpoint, api, batch_id, base, branch, files, expected_tree,
            commit_sha,
        ) = self._existing_batch_fixture(
            pull_number=71, existing_ref_error=True, create_batch=True,
        )

        result = endpoint.create_batch(
            batch_id, base, branch, files, expected_tree,
        )

        self.assertEqual(result, {
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": commit_sha,
            "pr_number": 71,
            "expected_tree": expected_tree,
            "files": files,
        })
        self.assertEqual(
            [call[0:2] for call in api.calls],
            [
                ("GET", "repos/yohi/agent-compass/git/ref/heads/master"),
                ("GET", "repos/yohi/agent-compass/git/ref/heads/" + branch),
                ("GET", f"repos/yohi/agent-compass/git/commits/{base}"),
                ("POST", "repos/yohi/agent-compass/git/trees"),
                ("POST", "repos/yohi/agent-compass/git/commits"),
                ("POST", "repos/yohi/agent-compass/git/refs"),
                ("POST", "repos/yohi/agent-compass/pulls"),
            ],
        )
        self.assertEqual(api.calls[3][2]["base_tree"], "b" * 40)
        self.assertIs(api.calls[-1][2]["draft"], False)
        api.responses["repos/yohi/agent-compass/git/refs"] = []
        with self.assertRaisesRegex(ValueError, "github_batch_ref_readback"):
            endpoint.create_batch(batch_id, base, branch, files, expected_tree)

        api.responses["repos/yohi/agent-compass/git/refs"] = {
            "ref": "refs/heads/" + branch,
            "object": {"type": "commit", "sha": commit_sha},
        }
        paths = [
            "repos/yohi/agent-compass/git/trees",
            "repos/yohi/agent-compass/git/commits",
            "repos/yohi/agent-compass/git/refs",
            "repos/yohi/agent-compass/pulls",
        ]
        for stop_path in paths:
            with self.subTest(control_changes_after=stop_path):
                control = {
                    "epoch": 7, "master_sha": base, "control_blob_sha": "f" * 40,
                    "writer_authority": "pipeline", "pipeline_mode": "assisted",
                }

                class StopAfterPost(RecordingAPI):
                    def __call__(self, method, path, payload=None):
                        result = super().__call__(method, path, payload)
                        if method == "POST" and path == stop_path:
                            control["epoch"] = 8
                        return result

                test_api = StopAfterPost(api.responses)
                fenced = knowledge_pipeline._FencedEndpoint(
                    endpoint_type(api=test_api, env={}), 7, {"master_sha": base},
                )
                with (
                    mock.patch.object(knowledge_pipeline, "load_live_control",
                                      side_effect=lambda _endpoint: dict(control)),
                    mock.patch.object(knowledge_pipeline, "authorize_mutation",
                                      side_effect=lambda current, epoch, *_: current["epoch"] == epoch),
                ):
                    with self.assertRaises(ValueError):
                        fenced.create_batch(batch_id, base, branch, files, expected_tree)
                posts = [path for method, path, _ in test_api.calls if method == "POST"]
                self.assertEqual(posts, paths[:paths.index(stop_path) + 1])

    def test_create_batch_reuses_exact_existing_ref_after_interruption(self):
        (
            endpoint, api, batch_id, base, branch, files, expected_tree,
            commit_sha,
        ) = self._existing_batch_fixture()

        result = endpoint.create_batch(
            batch_id, base, branch, files, expected_tree,
        )

        self.assertEqual(result["head"], commit_sha)
        self.assertEqual(result["pr_number"], 72)
        self.assertEqual(
            [call[0:2] for call in api.calls],
            [
                ("GET", "repos/yohi/agent-compass/git/ref/heads/master"),
                ("GET", "repos/yohi/agent-compass/git/ref/heads/" + branch),
                ("GET", f"repos/yohi/agent-compass/git/commits/{base}"),
                ("POST", "repos/yohi/agent-compass/git/trees"),
                ("GET", f"repos/yohi/agent-compass/git/commits/{commit_sha}"),
                ("GET", "repos/yohi/agent-compass/git/ref/heads/" + branch),
                ("POST", "repos/yohi/agent-compass/pulls"),
            ],
        )
        self.assertNotIn(
            "repos/yohi/agent-compass/git/commits",
            [call[1] for call in api.calls if call[0] == "POST"],
        )
        self.assertNotIn(
            "repos/yohi/agent-compass/git/refs",
            [call[1] for call in api.calls if call[0] == "POST"],
        )

    def test_create_batch_rejects_unexpected_existing_ref(self):
        for mismatch in ("parent", "tree"):
            with self.subTest(mismatch=mismatch):
                options = {}
                if mismatch == "parent":
                    options["parents"] = [{"sha": "f" * 40}]
                else:
                    options["existing_tree_sha"] = "f" * 40
                (
                    endpoint, api, batch_id, base, branch, files, expected_tree,
                    _,
                ) = self._existing_batch_fixture(**options)

                with self.assertRaisesRegex(
                    ValueError,
                    "github_batch_existing_commit",
                ):
                    endpoint.create_batch(
                        batch_id, base, branch, files, expected_tree,
                    )

                self.assertFalse(
                    any(
                        method == "POST"
                        and path == "repos/yohi/agent-compass/pulls"
                        for method, path, _ in api.calls
                    )
                )

    def test_create_batch_rejects_existing_ref_that_moves_during_recovery(self):
        (
            endpoint, api, batch_id, base, branch, files, expected_tree, _,
        ) = self._existing_batch_fixture()
        ref_path = "repos/yohi/agent-compass/git/ref/heads/" + branch

        class MovingRefAPI(RecordingAPI):
            def __init__(self, responses):
                super().__init__(responses)
                self.branch_reads = 0

            def __call__(self, method, path, payload=None):
                if method == "GET" and path == ref_path:
                    self.calls.append((method, path, payload))
                    self.branch_reads += 1
                    if self.branch_reads == 2:
                        return {
                            "ref": "refs/heads/" + branch,
                            "object": {
                                "type": "commit",
                                "sha": "f" * 40,
                            },
                        }
                return super().__call__(method, path, payload)

        moving_api = MovingRefAPI(api.responses)
        endpoint._api = moving_api

        with self.assertRaisesRegex(
            ValueError,
            "github_batch_existing_commit",
        ):
            endpoint.create_batch(
                batch_id, base, branch, files, expected_tree,
            )

        self.assertEqual(moving_api.branch_reads, 2)
        self.assertFalse(
            any(
                method == "POST"
                and path == "repos/yohi/agent-compass/pulls"
                for method, path, _ in moving_api.calls
            )
        )

    def test_read_batch_reconstructs_only_exact_receipt_bound_diff(self):
        endpoint_type = self.require_endpoint()
        base, head = "a" * 40, "b" * 40
        batch_id, files, expected_tree = receipt_batch_files(base)
        branch = f"knowledge-batches/{batch_id}"
        encoded_branch = "yohi%3Aknowledge-batches%2F" + batch_id
        changed_entries = []
        blob_responses = {}
        for index, (path, content) in enumerate(sorted(files.items()), start=2):
            blob_sha = f"{index:040x}"
            body = content.encode("utf-8")
            changed_entries.append({
                "path": path,
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
            })
            blob_responses[
                f"repos/yohi/agent-compass/git/blobs/{blob_sha}"
            ] = {
                "sha": blob_sha,
                "encoding": "base64",
                "content": base64.b64encode(body).decode("ascii"),
                "size": len(body),
            }
        api = RecordingAPI({
            "repos/yohi/agent-compass/pulls?state=all&head=" + encoded_branch
            + "&base=master&per_page=100&page=1": [{
                "number": 71,
                "state": "open",
                "draft": False,
                "head": {
                    "ref": branch,
                    "sha": head,
                    "repo": {"full_name": "yohi/agent-compass"},
                },
                "base": {
                    "ref": "master",
                    "sha": base,
                    "repo": {"full_name": "yohi/agent-compass"},
                },
            }],
            f"repos/yohi/agent-compass/git/ref/heads/{branch}": {
                "ref": "refs/heads/" + branch,
                "object": {"type": "commit", "sha": head},
            },
            f"repos/yohi/agent-compass/git/commits/{base}": {
                "tree": {"sha": "4" * 40},
            },
            f"repos/yohi/agent-compass/git/commits/{head}": {
                "tree": {"sha": "5" * 40},
                "sha": head,
                "parents": [{"sha": base}],
            },
            f"repos/yohi/agent-compass/git/trees/{'4' * 40}?recursive=1": {
                "truncated": False,
                "tree": [{
                    "path": "README.md",
                    "mode": "100644",
                    "type": "blob",
                    "sha": "1" * 40,
                }],
            },
            f"repos/yohi/agent-compass/git/trees/{'5' * 40}?recursive=1": {
                "truncated": False,
                "tree": [{
                    "path": "README.md",
                    "mode": "100644",
                    "type": "blob",
                    "sha": "1" * 40,
                }, *changed_entries],
            },
            **blob_responses,
        })
        endpoint = endpoint_type(api=api, env={})

        result = endpoint.read_batch(batch_id)

        self.assertEqual(result, {
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": head,
            "pr_number": 71,
            "expected_tree": expected_tree,
            "files": files,
        })
        api.responses[f"repos/yohi/agent-compass/git/commits/{head}"]["parents"] = [
            {"sha": "d" * 40},
        ]
        with self.assertRaisesRegex(ValueError, "github_batch_parent"):
            endpoint.read_batch(batch_id)


if __name__ == "__main__":
    unittest.main()
