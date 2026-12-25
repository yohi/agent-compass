import contextlib
import io
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import circleci_knowledge_dispatch as dispatch


NOW = datetime(2026, 12, 24, 18, 50, tzinfo=timezone.utc)
BASE_ENV = {
    "CIRCLECI_TRIGGER_TYPE": "schedule",
    "CIRCLECI_GIT_BRANCH": "master",
    "GITHUB_APP_ID": "12345",
    "GITHUB_INSTALLATION_ID": "67890",
    "GITHUB_APP_PRIVATE_KEY": "fake-private-key",
}


class DispatchPreconditionsTests(unittest.TestCase):
    def test_schedule_derives_one_deterministic_utc_slot_inside_window(self):
        values = dispatch.validate_preconditions(BASE_ENV, NOW)

        self.assertEqual(values["slot_id"], "circleci-20261224-1847z")
        self.assertEqual(values["repository"], "yohi/agent-compass")
        self.assertEqual(values["workflow"], "knowledge-pipeline.yml")
        self.assertEqual(values["branch"], "master")
        self.assertEqual(values["mode"], "autonomous")

    def test_non_schedule_or_non_master_pipeline_is_rejected(self):
        for override in (
            {"CIRCLECI_TRIGGER_TYPE": "webhook"},
            {"CIRCLECI_GIT_BRANCH": "feature/untrusted"},
        ):
            with self.subTest(override=override):
                with self.assertRaises(dispatch.PreflightError):
                    dispatch.validate_preconditions({**BASE_ENV, **override}, NOW)

    def test_missing_or_malformed_app_configuration_is_rejected(self):
        for field, value in (
            ("GITHUB_APP_ID", ""),
            ("GITHUB_INSTALLATION_ID", "not-a-number"),
            ("GITHUB_APP_PRIVATE_KEY", ""),
        ):
            with self.subTest(field=field):
                with self.assertRaises(dispatch.PreflightError):
                    dispatch.validate_preconditions(
                        {**BASE_ENV, field: value}, NOW,
                    )

    def test_outside_window_and_naive_clock_are_rejected(self):
        for now in (
            datetime(2026, 12, 24, 18, 46, 59, tzinfo=timezone.utc),
            datetime(2026, 12, 24, 19, 17, tzinfo=timezone.utc),
            datetime(2026, 12, 24, 18, 50),
        ):
            with self.subTest(now=now):
                with self.assertRaises(dispatch.PreflightError):
                    dispatch.validate_preconditions(BASE_ENV, now)


class PriorSlotTests(unittest.TestCase):
    def test_exact_slot_title_is_a_prior_run_but_other_title_is_not(self):
        slot = "circleci-20261224-1847z"
        runs = [
            {"display_title": "Knowledge pipeline [circleci-20261223-1847z]"},
            {"display_title": f"Knowledge pipeline [{slot}]"},
        ]

        self.assertTrue(dispatch.has_prior_slot_run(runs, slot))
        self.assertFalse(dispatch.has_prior_slot_run(runs[:1], slot))

    def test_malformed_run_history_fails_closed(self):
        with self.assertRaises(dispatch.PreflightError):
            dispatch.has_prior_slot_run([None], "circleci-20261224-1847z")

    def test_paginated_run_history_rejects_changing_total_count(self):
        responses = iter((
            (200, {
                "total_count": 101,
                "workflow_runs": [
                    {"display_title": "other"} for _ in range(100)
                ],
            }),
            (200, {
                "total_count": 102,
                "workflow_runs": [{"display_title": "other"}],
            }),
        ))

        with self.assertRaises(dispatch.PreflightError):
            dispatch._all_slot_runs(
                lambda *_args: next(responses),
                "token",
                "2026-12-24T18:47:00Z",
                "2026-12-24T19:17:00Z",
            )


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def test_common_setup_responses_are_scoped_to_the_expected_repository(self):
        token_response = self.common_setup_response(
            "POST", "/app/installations/67890/access_tokens",
        )
        repository_response = self.common_setup_response(
            "GET", "/repos/yohi/agent-compass",
        )

        self.assertEqual(token_response[0], 201)
        self.assertEqual(token_response[1]["permissions"], {
            "actions": "write", "metadata": "read",
        })
        self.assertEqual(token_response[1]["repositories"][0]["full_name"],
                         "yohi/agent-compass")
        self.assertEqual(repository_response[0], 200)
        self.assertEqual(repository_response[1]["default_branch"], "master")

    def request(self, method, path, token, payload=None):
        self.calls.append((method, path, token, payload))
        setup_response = self.common_setup_response(method, path)
        if setup_response is not None:
            return setup_response
        if "/actions/workflows/knowledge-pipeline.yml/runs?" in path:
            return 200, {"total_count": 0, "workflow_runs": []}
        if method == "POST" and path.endswith("/dispatches"):
            return 200, {"workflow_run_id": 999, "html_url": "https://example.invalid/run/999"}
        self.fail(f"unexpected request: {method} {path}")

    @staticmethod
    def common_setup_response(method, path):
        if path == "/app/installations/67890/access_tokens":
            return 201, {
                "token": "installation-secret",
                "permissions": {"actions": "write", "metadata": "read"},
                "repositories": [{
                    "id": 1473339811,
                    "full_name": "yohi/agent-compass",
                }],
            }
        if method == "GET" and path == "/repos/yohi/agent-compass":
            return 200, {
                "id": 1473339811,
                "full_name": "yohi/agent-compass",
                "default_branch": "master",
            }
        return None

    def test_dispatch_scopes_token_and_sends_only_fixed_workflow_payload_once(self):
        with mock.patch.object(
            dispatch, "create_app_jwt", return_value="app-jwt",
        ) as jwt, mock.patch.object(
            dispatch, "log_event",
        ) as log:
            result = dispatch.dispatch(BASE_ENV, now=NOW, request=self.request)

        self.assertEqual(result["outcome"], "ACCEPTED")
        self.assertEqual(result["slot_id"], "circleci-20261224-1847z")
        jwt.assert_called_once()
        token_request = self.calls[0]
        self.assertEqual(token_request[0], "POST")
        self.assertEqual(
            token_request[3],
            {
                "repository_ids": [1473339811],
                "permissions": {"actions": "write"},
            },
        )
        dispatch_calls = [call for call in self.calls if call[0] == "POST" and call[1].endswith("/dispatches")]
        self.assertEqual(len(dispatch_calls), 1)
        self.assertEqual(
            dispatch_calls[0][3],
            {
                "ref": "master",
                "inputs": {
                    "mode": "autonomous",
                    "scheduler_slot": "circleci-20261224-1847z",
                },
            },
        )
        self.assertNotIn("installation-secret", repr(log.call_args_list))
        self.assertNotIn("fake-private-key", repr(log.call_args_list))

    def test_prior_same_slot_run_skips_dispatch(self):
        def prior_run_request(method, path, token, payload=None):
            setup_response = self.common_setup_response(method, path)
            if setup_response is not None:
                return setup_response
            if "/actions/workflows/knowledge-pipeline.yml/runs?" in path:
                return 200, {
                    "total_count": 1,
                    "workflow_runs": [{
                        "display_title": "Knowledge pipeline [circleci-20261224-1847z]",
                    }],
                }
            self.fail(f"unexpected request: {method} {path}")

        with mock.patch.object(dispatch, "create_app_jwt", return_value="app-jwt"):
            result = dispatch.dispatch(BASE_ENV, now=NOW, request=prior_run_request)

        self.assertEqual(result["outcome"], "SKIP_PRIOR_SLOT")

    def test_ambiguous_dispatch_is_not_retried_and_does_not_log_credentials(self):
        dispatch_posts = []

        def ambiguous_request(method, path, token, payload=None):
            setup_response = self.common_setup_response(method, path)
            if setup_response is not None:
                return setup_response
            if "/actions/workflows/knowledge-pipeline.yml/runs?" in path:
                return 200, {"total_count": 0, "workflow_runs": []}
            if method == "POST" and path.endswith("/dispatches"):
                dispatch_posts.append((method, path))
                raise TimeoutError("ambiguous timeout")
            self.fail(f"unexpected request: {method} {path}")

        output = io.StringIO()
        with mock.patch.object(
            dispatch, "create_app_jwt", return_value="app-jwt",
        ), mock.patch.object(
            dispatch, "log_event", side_effect=lambda event, **fields: print(
                json.dumps({"event": event, **fields}), file=output,
            ),
        ):
            result = dispatch.dispatch(BASE_ENV, now=NOW, request=ambiguous_request)

        self.assertEqual(result["outcome"], "UNKNOWN")
        self.assertEqual(dispatch_posts, [(
            "POST",
            "/repos/yohi/agent-compass/actions/workflows/"
            "knowledge-pipeline.yml/dispatches",
        )])
        self.assertEqual(output.getvalue().count("dispatch"), 1)
        self.assertNotIn("installation-secret", output.getvalue())
        self.assertNotIn("fake-private-key", output.getvalue())

    def test_wrong_repository_identity_in_token_response_stops_before_dispatch(self):
        def wrong_repository_request(method, path, token, payload=None):
            if path == "/app/installations/67890/access_tokens":
                return 201, {
                    "token": "installation-secret",
                    "permissions": {"actions": "write"},
                    "repositories": [{
                        "id": 9,
                        "full_name": "yohi/another-repository",
                    }],
                }
            self.fail(f"unexpected request: {method} {path}")

        with mock.patch.object(dispatch, "create_app_jwt", return_value="app-jwt"):
            result = dispatch.dispatch(
                BASE_ENV, now=NOW, request=wrong_repository_request,
            )

        self.assertEqual(result["outcome"], "BLOCKED")


class CircleCIConfigTests(unittest.TestCase):
    def test_config_runs_only_scheduled_master_job_on_docker_small(self):
        config_path = Path(__file__).resolve().parents[1] / ".circleci/config.yml"
        self.assertTrue(config_path.is_file())
        text = config_path.read_text(encoding="utf-8")

        self.assertIn("version: 2.1", text)
        self.assertIn("resource_class: small", text)
        self.assertIn('when: pipeline.trigger.type == "schedule"', text)
        self.assertIn("CIRCLECI_TRIGGER_TYPE: << pipeline.trigger.type >>", text)
        self.assertIn("CIRCLECI_GIT_BRANCH: << pipeline.git.branch >>", text)
        self.assertNotIn("\ntriggers:\n", text)
        self.assertNotIn("orb:", text)

    def test_config_separates_schedule_dispatch_and_manual_diagnostics(self):
        config_path = Path(__file__).resolve().parents[1] / ".circleci/config.yml"
        text = config_path.read_text(encoding="utf-8")
        normal_when = (
            'when: pipeline.trigger.type == "schedule" and '
            'pipeline.git.branch == "master" and not pipeline.parameters.diagnose_only'
        )
        diagnostic_when = (
            'when: pipeline.trigger.type == "api" and '
            'pipeline.git.branch == "master" and pipeline.parameters.diagnose_only'
        )

        self.assertIn("diagnose_only:\n    type: boolean\n    default: false", text)
        self.assertIn(normal_when, text)
        self.assertIn(diagnostic_when, text)
        self.assertIn(
            "python3 scripts/circleci_knowledge_dispatch.py --diagnose", text
        )

        cases = (
            ("schedule", "master", False, True, False),
            ("api", "master", True, False, True),
            ("api", "master", False, False, False),
            ("schedule", "master", True, False, False),
            ("api", "feature", True, False, False),
            ("webhook", "master", True, False, False),
        )
        for trigger, branch, diagnose_only, dispatch_enabled, diagnostics_enabled in cases:
            with self.subTest(trigger=trigger, branch=branch, diagnose_only=diagnose_only):
                schedule_match = (
                    trigger == "schedule"
                    and branch == "master"
                    and not diagnose_only
                )
                diagnostic_match = (
                    trigger == "api"
                    and branch == "master"
                    and diagnose_only
                )
                self.assertEqual(schedule_match, dispatch_enabled)
                self.assertEqual(diagnostic_match, diagnostics_enabled)


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "GITHUB_APP_ID": "12345",
            "GITHUB_INSTALLATION_ID": "67890",
            "GITHUB_APP_PRIVATE_KEY": "FAKE-PRIVATE-KEY\\nLINE",
        }

    def successful_request(self, method, path, token, payload=None):
        if method == "POST" and path == "/app/installations/67890/access_tokens":
            return 201, {
                "token": "FAKE-INSTALLATION-TOKEN",
                "repositories": [
                    {"id": 1473339811, "full_name": "yohi/agent-compass"}
                ],
                "permissions": {"actions": "read", "metadata": "read"},
            }
        if method == "GET" and path == "/repos/yohi/agent-compass":
            return 200, {
                "id": 1473339811,
                "full_name": "yohi/agent-compass",
                "default_branch": "master",
            }
        if method == "GET" and path.endswith(
            "/actions/workflows/knowledge-pipeline.yml"
        ):
            return 200, {
                "id": 42,
                "path": ".github/workflows/knowledge-pipeline.yml",
            }
        if method == "GET" and "/actions/workflows/" in path and "/runs?" in path:
            return 200, {"total_count": 0, "workflow_runs": []}
        raise AssertionError(f"unexpected request: {method} {path}")

    def test_diagnose_is_read_only_and_accepts_escaped_key_outside_slot_window(self):
        calls = []

        def request(method, path, token, payload=None):
            calls.append((method, path, payload))
            return self.successful_request(method, path, token, payload)

        with mock.patch.object(
            dispatch,
            "create_app_jwt",
            return_value="FAKE-APP-JWT",
        ) as sign:
            result = dispatch.diagnose(self.env, request=request)

        self.assertEqual(result["code"], "DIAGNOSTICS_PASSED")
        sign.assert_called_once_with(
            "12345", "FAKE-PRIVATE-KEY\nLINE", mock.ANY
        )
        self.assertTrue(any("/runs?" in path for _, path, _ in calls))
        self.assertFalse(any(path.endswith("/dispatches") for _, path, _ in calls))
        token_request = calls[0][2]
        self.assertEqual(token_request["permissions"]["actions"], "read")
        self.assertEqual(token_request["repository_ids"], [1473339811])

    def test_signing_failure_emits_fixed_code_without_exception_text(self):
        output = io.StringIO()
        with mock.patch.object(
            dispatch,
            "create_app_jwt",
            side_effect=RuntimeError("PRIVATE-EXCEPTION-MARKER"),
        ):
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                result = dispatch.main(["--diagnose"], self.env)

        self.assertEqual(result, 1)
        self.assertIn("JWT_SIGNING_FAILED", output.getvalue())
        self.assertNotIn("PRIVATE-EXCEPTION-MARKER", output.getvalue())
        self.assertNotIn("FAKE-PRIVATE-KEY", output.getvalue())

    def test_invalid_pem_is_rejected_without_printing_key_material(self):
        output = io.StringIO()
        env = self.env | {
            "GITHUB_APP_PRIVATE_KEY": "NOT-A-PEM-PRIVATE-KEY-MARKER"
        }
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = dispatch.main(["--diagnose"], env)

        self.assertEqual(result, 1)
        self.assertIn("JWT_SIGNING_FAILED", output.getvalue())
        self.assertNotIn("NOT-A-PEM-PRIVATE-KEY-MARKER", output.getvalue())

    def test_invalid_ids_and_missing_key_use_fixed_codes(self):
        cases = (
            ({"GITHUB_APP_ID": "0"}, "INVALID_APP_ID"),
            ({"GITHUB_INSTALLATION_ID": "0"}, "INVALID_INSTALLATION_ID"),
            ({"GITHUB_APP_PRIVATE_KEY": ""}, "PRIVATE_KEY_MISSING"),
        )
        for update, expected in cases:
            with self.subTest(expected=expected):
                env = self.env | update
                with self.assertRaisesRegex(dispatch.PreflightError, expected):
                    dispatch.diagnose(env, request=self.successful_request)

    def test_token_scope_mismatch_stops_before_repository_reads(self):
        calls = []

        def request(method, path, token, payload=None):
            calls.append((method, path))
            return 201, {
                "token": "FAKE-INSTALLATION-TOKEN",
                "repositories": [
                    {"id": 1473339811, "full_name": "yohi/agent-compass"}
                ],
                "permissions": {"actions": "write", "metadata": "read"},
            }

        with mock.patch.object(dispatch, "create_app_jwt", return_value="JWT"):
            with self.assertRaisesRegex(
                dispatch.PreflightError, "INSTALLATION_SCOPE_MISMATCH"
            ):
                dispatch.diagnose(self.env, request=request)

        self.assertEqual(len(calls), 1)

    def test_wrong_repository_scope_is_rejected(self):
        def request(method, path, token, payload=None):
            if method == "POST":
                return 201, {
                    "token": "FAKE-INSTALLATION-TOKEN",
                    "repositories": [
                        {"id": 99, "full_name": "other/repository"}
                    ],
                    "permissions": {"actions": "read", "metadata": "read"},
                }
            raise AssertionError("repository read must not follow scope mismatch")

        with mock.patch.object(dispatch, "create_app_jwt", return_value="JWT"):
            with self.assertRaisesRegex(
                dispatch.PreflightError, "INSTALLATION_SCOPE_MISMATCH"
            ):
                dispatch.diagnose(self.env, request=request)

    def test_api_failure_logs_only_fixed_code_and_http_status(self):
        output = io.StringIO()

        class SafeStatusError(Exception):
            code = 403

        def failed_request(method, path, token, payload=None):
            raise SafeStatusError("API-RESPONSE-SECRET-MARKER")

        with (
            mock.patch.object(dispatch, "create_app_jwt", return_value="JWT"),
            contextlib.redirect_stdout(output),
        ):
            with self.assertRaisesRegex(
                dispatch.PreflightError, "INSTALLATION_TOKEN_REQUEST_FAILED"
            ):
                dispatch.diagnose(self.env, request=failed_request)

        self.assertIn("INSTALLATION_TOKEN_REQUEST_FAILED", output.getvalue())
        self.assertIn('"http_status": 403', output.getvalue())
        self.assertNotIn("API-RESPONSE-SECRET-MARKER", output.getvalue())
        self.assertNotIn("JWT", output.getvalue())
        self.assertNotIn("FAKE-PRIVATE-KEY", output.getvalue())

    def test_github_request_preserves_http_status_without_response_body(self):
        error = HTTPError(
            "https://api.github.com/test",
            403,
            "FORBIDDEN-RESPONSE-BODY-MARKER",
            {},
            None,
        )
        with mock.patch.object(dispatch, "urlopen", side_effect=error):
            with self.assertRaises(dispatch.GitHubRequestError) as raised:
                dispatch.github_request("GET", "/test", "FAKE-TOKEN")

        self.assertEqual(raised.exception.code, 403)
        self.assertNotIn("FORBIDDEN-RESPONSE-BODY-MARKER", str(raised.exception))

    def test_diagnostic_and_dispatch_logs_retain_http_status(self):
        error = HTTPError(
            "https://api.github.com/test",
            401,
            "UNAUTHORIZED-RESPONSE-BODY-MARKER",
            {},
            None,
        )
        output = io.StringIO()
        dispatch_env = self.env | {
            "CIRCLECI_TRIGGER_TYPE": "schedule",
            "CIRCLECI_GIT_BRANCH": "master",
            "KNOWLEDGE_PIPELINE_SCHEDULER": "circleci",
        }
        with (
            mock.patch.object(dispatch, "create_app_jwt", return_value="FAKE-JWT"),
            mock.patch.object(dispatch, "urlopen", side_effect=error),
            mock.patch.object(
                dispatch,
                "utc_now",
                return_value=datetime(2026, 12, 25, 18, 50, tzinfo=timezone.utc),
            ),
            contextlib.redirect_stdout(output),
        ):
            with self.assertRaisesRegex(
                dispatch.PreflightError, "INSTALLATION_TOKEN_REQUEST_FAILED"
            ):
                dispatch.diagnose(self.env)
            result = dispatch.dispatch(dispatch_env)

        self.assertEqual(result["outcome"], "BLOCKED")
        self.assertEqual(output.getvalue().count('"http_status": 401'), 2)
        self.assertNotIn("UNAUTHORIZED-RESPONSE-BODY-MARKER", output.getvalue())
        self.assertNotIn("FAKE-JWT", output.getvalue())

    def test_diagnostic_repository_failure_logs_http_status(self):
        error = HTTPError(
            "https://api.github.com/test",
            404,
            "NOT-FOUND-RESPONSE-BODY-MARKER",
            {},
            None,
        )
        output = io.StringIO()

        def request(method, path, token, payload=None):
            if method == "POST":
                return 201, {
                    "token": "FAKE-INSTALLATION-TOKEN",
                    "repositories": [
                        {"id": 1473339811, "full_name": "yohi/agent-compass"}
                    ],
                    "permissions": {"actions": "read", "metadata": "read"},
                }
            return dispatch.github_request(method, path, token, payload)

        with (
            mock.patch.object(dispatch, "create_app_jwt", return_value="FAKE-JWT"),
            mock.patch.object(dispatch, "urlopen", side_effect=error),
            contextlib.redirect_stdout(output),
        ):
            with self.assertRaisesRegex(
                dispatch.PreflightError, "REPOSITORY_IDENTITY_MISMATCH"
            ):
                dispatch.diagnose(self.env, request=request)

        self.assertIn('"http_status": 404', output.getvalue())
        self.assertNotIn("NOT-FOUND-RESPONSE-BODY-MARKER", output.getvalue())
        self.assertNotIn("FAKE-JWT", output.getvalue())

    def test_repository_workflow_and_history_mismatches_fail_closed(self):
        responses = {
            "repository": (200, {"id": 1, "full_name": "yohi/agent-compass", "default_branch": "master"}),
            "workflow": (404, {}),
            "history": (200, {"total_count": "invalid", "workflow_runs": []}),
        }
        for failure, expected in (
            ("repository", "REPOSITORY_IDENTITY_MISMATCH"),
            ("workflow", "WORKFLOW_LOOKUP_FAILED"),
            ("history", "RUN_HISTORY_FETCH_FAILED"),
        ):
            with self.subTest(failure=failure):
                def request(method, path, token, payload=None):
                    if method == "POST":
                        return self.successful_request(method, path, token, payload)
                    if path == "/repos/yohi/agent-compass":
                        return responses["repository"] if failure == "repository" else self.successful_request(method, path, token, payload)
                    if "/actions/workflows/" in path and "/runs?" not in path:
                        return responses["workflow"] if failure == "workflow" else self.successful_request(method, path, token, payload)
                    return responses["history"] if failure == "history" else self.successful_request(method, path, token, payload)

                with mock.patch.object(dispatch, "create_app_jwt", return_value="JWT"):
                    with self.assertRaisesRegex(dispatch.PreflightError, expected):
                        dispatch.diagnose(self.env, request=request)

    def test_cli_selects_diagnostics_without_calling_dispatch(self):
        with (
            mock.patch.object(
                dispatch, "diagnose", return_value={"code": "DIAGNOSTICS_PASSED"}
            ),
            mock.patch.object(dispatch, "dispatch") as ordinary_dispatch,
        ):
            result = dispatch.main(["--diagnose"], self.env)

        self.assertEqual(result, 0)
        ordinary_dispatch.assert_not_called()

    def test_ordinary_dispatch_logs_fixed_stage_without_exception_text(self):
        output = io.StringIO()
        env = self.env | {
            "CIRCLECI_TRIGGER_TYPE": "schedule",
            "CIRCLECI_GIT_BRANCH": "master",
            "KNOWLEDGE_PIPELINE_SCHEDULER": "circleci",
        }

        def failed_request(method, path, token, payload=None):
            raise RuntimeError("RESPONSE-BODY-SECRET-MARKER")

        with (
            mock.patch.object(
                dispatch,
                "utc_now",
                return_value=datetime(2026, 12, 25, 18, 50, tzinfo=timezone.utc),
            ),
            contextlib.redirect_stdout(output),
        ):
            result = dispatch.dispatch(env, request=failed_request)

        self.assertEqual(result["outcome"], "BLOCKED")
        self.assertIn("GITHUB_REQUEST_FAILED", output.getvalue())
        self.assertIn('"stage": "dispatch"', output.getvalue())
        self.assertNotIn("RESPONSE-BODY-SECRET-MARKER", output.getvalue())
        self.assertNotIn("FAKE-PRIVATE-KEY", output.getvalue())


if __name__ == "__main__":
    unittest.main()
