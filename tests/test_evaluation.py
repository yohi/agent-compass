import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import compass
import evaluation


ROOT = Path(__file__).resolve().parents[1]
FIXED_AGENTS_SHA256 = "da9e09741ac4addf099de7c1b382eb986af74337701faae58f3291011c6a9f8d"
HISTORICAL_COMMIT = "29ee7a9ef5b34c17d8c1c015c49a1ef2bf60a73a"


class EvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = evaluation.load_cases(ROOT / "registry/evaluation-cases.json")
        _, _, cls.practices = compass.load_registry()

    @staticmethod
    def current_commit():
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
            capture_output=True, check=True,
        ).stdout.strip()

    def evidence(self):
        raw = evaluation.read_case_blob(ROOT, HISTORICAL_COMMIT, "AGENTS.md")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(raw)
            return evaluation.run_case(
                "bp-001-root-agent-command-contract",
                root,
                commit=HISTORICAL_COMMIT,
                environment=evaluation.current_environment(),
                git_root=ROOT,
            )

    @staticmethod
    def reseal(evidence):
        evidence["observations_sha256"] = evaluation._digest(evidence["observations"])
        evidence["evaluation_id"] = evaluation._evaluation_id(
            evidence["case_id"],
            evidence["target_commit"],
            evidence["input_sha256"],
            evidence["observations_sha256"],
            evidence["environment"],
        )
        evidence["evidence_ref"] = "local-evaluation:" + evidence["evaluation_id"]
        evidence["evidence_sha256"] = evaluation._evidence_digest(evidence)
        return evidence

    def test_case_has_a_scoped_bp001_claim_and_fixed_input_identity(self):
        case = self.cases["cases"][0]
        self.assertEqual(case["practice_id"], "BP-001")
        self.assertEqual(case["scope"], {"kind": "repository_root", "path": "AGENTS.md"})
        self.assertEqual(case["input"]["sha256"], FIXED_AGENTS_SHA256)
        self.assertTrue(case["reproduction"])
        self.assertTrue(case["limitations"])

    def test_v2_case_registry_preserves_historical_case_and_adds_current_static_revision(self):
        self.assertEqual(self.cases["schema_version"], 2)
        cases = {case["id"]: case for case in self.cases["cases"]}
        historical = cases["bp-001-root-agent-command-contract"]
        self.assertEqual(
            evaluation._case_digest(historical),
            "6c8f8ff050486c387ed3968dcbea4846d0a9666bc3128558bd068b818f9db30f",
        )
        current = cases["bp-001-root-agent-command-contract-v2"]
        self.assertEqual(current["practice_id"], "BP-001")
        self.assertEqual(current["method"], "static_instruction_artifact_check")
        self.assertEqual(
            current["input"]["sha256"],
            hashlib.sha256((ROOT / "AGENTS.md").read_bytes()).hexdigest(),
        )
        self.assertEqual(
            {check["contains"] for check in current["checks"]},
            {
                "python3 compass.py validate",
                "python3 compass.py render --check",
                "python3 -m unittest discover -s tests -v",
            },
        )

    def test_command_case_revision_preserves_prior_v2_case_identity(self):
        cases = {case["id"]: case for case in self.cases["cases"]}
        prior = cases["bp-001-root-validation-command-execution"]
        self.assertEqual(
            evaluation._case_digest(prior),
            "85e9948a590f30ac19a4c2efb7da785437d22d0963aa34f932f4140ada8d8f09",
        )
        revised = cases["bp-001-root-validation-command-execution-current-python"]
        self.assertEqual(revised["method"], "fixed_command_execution")
        self.assertIn("sys.executable", " ".join(revised["limitations"]))

    def test_historical_command_case_cannot_start_new_execution(self):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        command_result = {
            "id": "validate",
            "command_id": "validate",
            "execution_status": "completed",
            "exit_code": 0,
            "elapsed_ms": 1,
            "stdout_bytes": 0,
            "stderr_bytes": 0,
            "stdout_sha256": hashlib.sha256(b"").hexdigest(),
            "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        }
        with (
            patch.object(
                evaluation, "_execute_command", return_value=command_result
            ) as execute_command,
            patch.object(
                evaluation,
                "_command_checkout_state",
                return_value=(evaluation.ROOT.resolve(), head, ""),
            ),
            self.assertRaisesRegex(
                ValueError,
                "historical only.*bp-001-root-validation-command-execution-current-python",
            ),
        ):
            evaluation.run_case(
                "bp-001-root-validation-command-execution",
                evaluation.ROOT,
                commit=head,
                environment=evaluation.current_environment(),
                git_root=evaluation.ROOT,
            )
        execute_command.assert_not_called()

    def test_run_case_rejects_reported_runtime_observation_cases(self):
        commit = self.current_commit()
        with self.assertRaisesRegex(ValueError, "reported runtime observations"):
            evaluation.run_case(
                "bp-002-opencode-skill-load-observation",
                ROOT,
                commit=commit,
                environment=evaluation.current_environment(),
                git_root=ROOT,
            )

    def test_load_cases_accepts_v2_registry_schema(self):
        raw = json.loads((ROOT / "registry/evaluation-cases.json").read_text(encoding="utf-8"))
        raw["schema_version"] = 2
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(evaluation.load_cases(path)["schema_version"], 2)

    def test_case_lookup_accepts_v2_registry_schema(self):
        cases = copy.deepcopy(self.cases)
        cases["schema_version"] = 2
        self.assertEqual(
            evaluation._case_by_id("bp-001-root-agent-command-contract", cases)["id"],
            "bp-001-root-agent-command-contract",
        )

    def test_command_case_declares_only_fixed_validation_command_ids(self):
        cases = {case["id"]: case for case in self.cases["cases"]}
        case = cases["bp-001-root-validation-command-execution-current-python"]
        self.assertEqual(case["method"], "fixed_command_execution")
        self.assertEqual(
            [check["command_id"] for check in case["checks"]],
            ["validate", "render-check", "unittest"],
        )

    def test_fixed_command_records_success_without_retaining_output(self):
        result = evaluation._execute_command("validate")
        self.assertEqual(result["execution_status"], "completed")
        self.assertEqual(result["exit_code"], 0)
        self.assertGreaterEqual(result["elapsed_ms"], 0)
        self.assertGreater(result["stdout_bytes"], 0)
        self.assertEqual(len(result["stdout_sha256"]), 64)
        self.assertNotIn("stdout", result)
        self.assertNotIn("stderr", result)

    def test_fixed_command_distinguishes_launch_failure_and_nonzero_exit(self):
        with patch.dict(evaluation.COMMANDS, {"validate": ("/missing/agent-compass-command",)}):
            launch = evaluation._execute_command("validate")
        with patch.dict(evaluation.COMMANDS, {"validate": (sys.executable, "-c", "raise SystemExit(7)")}):
            nonzero = evaluation._execute_command("validate")
        self.assertEqual(launch["execution_status"], "launch_failed")
        self.assertIsNone(launch["exit_code"])
        self.assertEqual(nonzero["execution_status"], "nonzero_exit")
        self.assertEqual(nonzero["exit_code"], 7)

    def test_fixed_command_distinguishes_timeout_and_output_limit(self):
        with (
            patch.dict(evaluation.COMMANDS, {"validate": (sys.executable, "-c", "import time; time.sleep(2)")}),
            patch.object(evaluation, "COMMAND_TIMEOUT_SECONDS", 0.05),
        ):
            timed_out = evaluation._execute_command("validate")
        with (
            patch.dict(evaluation.COMMANDS, {"validate": (sys.executable, "-c", "print('x' * 4096)")}),
            patch.object(evaluation, "COMMAND_OUTPUT_LIMIT_BYTES", 64),
        ):
            output_limited = evaluation._execute_command("validate")
        self.assertEqual(timed_out["execution_status"], "timed_out")
        self.assertEqual(output_limited["execution_status"], "output_limited")

    def test_command_validation_applies_strict_limit_only_to_completed_output(self):
        case = {
            "checks": [
                {"id": "validate", "command_id": "validate"},
            ],
        }
        observation = {
            "id": "validate",
            "command_id": "validate",
            "execution_status": "completed",
            "exit_code": 0,
            "elapsed_ms": 1,
            "stdout_bytes": evaluation.COMMAND_OUTPUT_LIMIT_BYTES + 1,
            "stderr_bytes": 0,
            "stdout_sha256": hashlib.sha256(b"").hexdigest(),
            "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        }
        evidence = {"observations": [observation], "result": "supported"}

        with self.assertRaisesRegex(ValueError, "output exceeded bounded capture"):
            evaluation._validate_command_observations(evidence, case)

        observation["execution_status"] = "output_limited"
        observation["exit_code"] = -9
        observation["stdout_bytes"] = (
            evaluation.COMMAND_OUTPUT_LIMIT_BYTES + evaluation.COMMAND_OUTPUT_CHUNK_BYTES * 2
        )
        evidence["result"] = "not_verified"
        evaluation._validate_command_observations(evidence, case)

    @unittest.skipUnless(os.name == "posix", "process-group termination is POSIX-specific")
    def test_interrupted_command_wait_terminates_process_and_closes_pipes(self):
        processes = []
        real_popen = subprocess.Popen

        def capture_process(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        def interrupt_wait(_seconds):
            raise InterruptedError("wait interrupted")

        try:
            with (
                patch.dict(
                    evaluation.COMMANDS,
                    {"validate": (sys.executable, "-c", "import time; time.sleep(30)")},
                ),
                patch.object(evaluation.subprocess, "Popen", side_effect=capture_process),
                patch.object(evaluation.time, "sleep", side_effect=interrupt_wait),
                self.assertRaisesRegex(InterruptedError, "wait interrupted"),
            ):
                evaluation._execute_command("validate")
        finally:
            for process in processes:
                if process.poll() is None:
                    evaluation._terminate_process(process)

        self.assertEqual(len(processes), 1)
        process = processes[0]
        self.assertIsNotNone(process.returncode)
        self.assertTrue(process.stdout.closed)
        self.assertTrue(process.stderr.closed)

    @unittest.skipUnless(os.name == "posix", "process-group termination is POSIX-specific")
    def assert_timeout_terminates_child(self, *, parent_sleeps):
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "child.pid"
            script = (
                "import subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(3)']); "
                "open(sys.argv[1],'w').write(str(child.pid)); "
                + ("time.sleep(3)" if parent_sleeps else "pass")
            )
            command = (sys.executable, "-c", script, str(child_pid_file))
            with (
                patch.dict(evaluation.COMMANDS, {"validate": command}),
                patch.object(evaluation, "COMMAND_TIMEOUT_SECONDS", 0.5),
            ):
                result = evaluation._execute_command("validate")
            self.assertEqual(result["execution_status"], "timed_out")
            self.assertLess(result["elapsed_ms"], 1500)
            child_pid = int(child_pid_file.read_text(encoding="utf-8"))
            stat_path = Path("/proc") / str(child_pid) / "stat"
            deadline = time.monotonic() + 2
            while stat_path.exists() and time.monotonic() < deadline:
                try:
                    if stat_path.read_text(encoding="utf-8").split()[2] == "Z":
                        break
                except FileNotFoundError:
                    break
                time.sleep(0.02)
            self.assertTrue(not stat_path.exists() or self._process_is_zombie(stat_path))

    @unittest.skipUnless(os.name == "posix", "process-group termination is POSIX-specific")
    def test_fixed_command_timeout_terminates_spawned_process_group(self):
        self.assert_timeout_terminates_child(parent_sleeps=True)

    @staticmethod
    def _process_is_zombie(stat_path):
        try:
            return stat_path.read_text(encoding="utf-8").split()[2] == "Z"
        except FileNotFoundError:
            return True

    @unittest.skipUnless(os.name == "posix", "process-group termination is POSIX-specific")
    def test_fixed_command_timeout_covers_descendant_after_parent_exit(self):
        self.assert_timeout_terminates_child(parent_sleeps=False)

    def test_fixed_command_rejects_unknown_command_id(self):
        with self.assertRaisesRegex(ValueError, "unsupported command"):
            evaluation._execute_command("arbitrary-shell-command")

    def test_command_checkout_state_includes_untracked_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=10)
            subprocess.run(
                [
                    "git", "-C", str(root), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit",
                    "--allow-empty", "-qm", "fixture",
                ],
                check=True,
                timeout=10,
            )
            top_level, head, status = evaluation._command_checkout_state(root)
            self.assertEqual(top_level, root.resolve())
            self.assertRegex(head, r"^[0-9a-f]{40}$")
            self.assertEqual(status, "")

            (root / "untracked-input").write_text("fixture", encoding="utf-8")
            _, same_head, dirty_status = evaluation._command_checkout_state(root)
            self.assertEqual(same_head, head)
            self.assertEqual(dirty_status, "?? untracked-input\n")

    def test_fixed_command_does_not_inherit_unapproved_environment_values(self):
        command = (
            sys.executable,
            "-c",
            "import os; print(os.environ.get('AGENT_COMPASS_TEST_SECRET', 'missing'))",
        )
        with (
            patch.dict(evaluation.COMMANDS, {"validate": command}),
            patch.dict(os.environ, {"AGENT_COMPASS_TEST_SECRET": "do-not-pass"}),
        ):
            result = evaluation._execute_command("validate")
        self.assertEqual(
            result["stdout_sha256"],
            hashlib.sha256(b"missing\n").hexdigest(),
        )

    def test_command_case_rejects_historical_root_before_running_fixed_command(self):
        case = copy.deepcopy(next(
            item for item in self.cases["cases"]
            if item["id"] == "bp-001-root-validation-command-execution-current-python"
        ))
        case["checks"] = [{"id": "registry-validation-command", "command_id": "validate"}]
        commit = HISTORICAL_COMMIT
        raw = evaluation.read_case_blob(ROOT, commit, "AGENTS.md")
        case["input"]["sha256"] = evaluation._sha256(raw)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(raw)
            with (
                patch.object(
                    evaluation,
                    "_execute_command",
                    return_value={
                        "id": "validate",
                        "command_id": "validate",
                        "execution_status": "completed",
                        "exit_code": 0,
                        "elapsed_ms": 1,
                        "stdout_bytes": 0,
                        "stderr_bytes": 0,
                        "stdout_sha256": hashlib.sha256(b"").hexdigest(),
                        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
                    },
                ) as execute,
                self.assertRaisesRegex(ValueError, "current clean checkout"),
            ):
                evaluation._run_command_case(
                    case,
                    root,
                    commit=commit,
                    environment=evaluation.current_environment(),
                    git_root=ROOT,
                )
            execute.assert_not_called()

    def test_command_case_rejects_different_commit_in_current_root_before_execution(self):
        case = copy.deepcopy(next(
            item for item in self.cases["cases"]
            if item["id"] == "bp-001-root-validation-command-execution-current-python"
        ))
        case["checks"] = [{"id": "registry-validation-command", "command_id": "validate"}]
        with (
            patch.object(
                evaluation,
                "_command_checkout_state",
                return_value=(ROOT.resolve(), "b" * 40, ""),
            ),
            patch.object(evaluation, "_execute_command") as execute,
            self.assertRaisesRegex(ValueError, "target commit differs"),
        ):
            evaluation._run_command_case(
                case,
                ROOT,
                commit=HISTORICAL_COMMIT,
                environment=evaluation.current_environment(),
                git_root=ROOT,
            )
        execute.assert_not_called()

    def test_command_case_discards_result_when_checkout_becomes_dirty(self):
        case = copy.deepcopy(next(
            item for item in self.cases["cases"]
            if item["id"] == "bp-001-root-validation-command-execution-current-python"
        ))
        case["checks"] = [{"id": "registry-validation-command", "command_id": "validate"}]
        commit = self.current_commit()
        raw = evaluation.read_case_blob(ROOT, commit, "AGENTS.md")
        case["input"]["sha256"] = evaluation._sha256(raw)
        command_result = {
            "id": "validate",
            "command_id": "validate",
            "execution_status": "completed",
            "exit_code": 0,
            "elapsed_ms": 1,
            "stdout_bytes": 0,
            "stderr_bytes": 0,
            "stdout_sha256": hashlib.sha256(b"").hexdigest(),
            "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        }
        changed_states = (
            ((ROOT.resolve(), commit, " M pilot.py\n"), "current clean checkout"),
            ((ROOT.resolve(), "b" * 40, ""), "target commit differs"),
        )
        for changed_state, message in changed_states:
            with self.subTest(message=message):
                with (
                    patch.object(
                        evaluation,
                        "_command_checkout_state",
                        side_effect=[(ROOT.resolve(), commit, ""), changed_state],
                    ),
                    patch.object(
                        evaluation, "_execute_command", return_value=command_result,
                    ) as execute,
                    self.assertRaisesRegex(ValueError, message),
                ):
                    evaluation._run_command_case(
                        case,
                        ROOT,
                        commit=commit,
                        environment=evaluation.current_environment(),
                        git_root=ROOT,
                    )
                execute.assert_called_once_with("validate")

    def test_launch_failure_is_not_verified_command_evidence(self):
        case = copy.deepcopy(next(
            item for item in self.cases["cases"]
            if item["id"] == "bp-001-root-validation-command-execution-current-python"
        ))
        case["checks"] = [{"id": "registry-validation-command", "command_id": "validate"}]
        commit = self.current_commit()
        with (
            patch.object(
                evaluation,
                "_command_checkout_state",
                return_value=(ROOT.resolve(), commit, ""),
            ),
            patch.dict(evaluation.COMMANDS, {"validate": ("/missing/python3-launcher",)}),
        ):
            evidence = evaluation._run_command_case(
                case,
                ROOT,
                commit=commit,
                environment=evaluation.current_environment(),
                git_root=ROOT,
            )
        validated = evaluation.validate_evidence(
            evidence,
            {"schema_version": 2, "cases": [case]},
            self.practices,
            git_root=ROOT,
        )
        self.assertEqual(validated["observations"][0]["execution_status"], "launch_failed")
        self.assertEqual(validated["result"], "not_verified")

    def test_v1_fixed_command_nonexecution_record_is_rejected_with_valid_digests(self):
        case = next(
            item for item in self.cases["cases"]
            if item["id"] == "bp-001-root-validation-command-execution-current-python"
        )
        commit = self.current_commit()
        for status in ("NOT_RUN", "failed", "UNKNOWN"):
            with self.subTest(status=status):
                evidence = {
                    "schema_version": 1,
                    "evaluation_id": "",
                    "practice_id": case["practice_id"],
                    "case_id": case["id"],
                    "claim": case["claim"],
                    "scope": case["scope"],
                    "method": case["method"],
                    "execution_status": status,
                    "result": "not_verified",
                    "provenance": "local_execution",
                    "target_commit": commit,
                    "environment": evaluation.current_environment(),
                    "input_sha256": case["input"]["sha256"],
                    "case_sha256": evaluation._case_digest(case),
                    "observations": [],
                    "observations_sha256": evaluation._digest([]),
                    "executed_at": "2026-12-28T09:00:00Z",
                    "limitations": case["limitations"],
                    "reproduction": case["reproduction"],
                    "evidence_ref": "",
                    "evidence_sha256": "",
                }
                self.reseal(evidence)
                self.assertEqual(evidence["observations_sha256"], evaluation._digest([]))
                self.assertEqual(evidence["evidence_sha256"], evaluation._evidence_digest(evidence))
                with self.assertRaisesRegex(ValueError, "schema v1 requires a static"):
                    evaluation.validate_evidence(
                        evidence, self.cases, self.practices, git_root=ROOT,
                    )

    @staticmethod
    def runtime_observation(case_id, **overrides):
        values = {
            "schema_version": 1,
            "practice_id": "BP-002" if case_id == "bp-002-opencode-skill-load-observation" else "BP-050",
            "claim": (
                "A reported OpenCode session explicitly loaded the scoped Skill and returned its reusable instructions."
                if case_id == "bp-002-opencode-skill-load-observation"
                else "A reported OpenCode session exposed the scoped Skill trigger information and records whether permission settings were checked."
            ),
            "case_id": case_id,
            "harness_id": "opencode",
            "harness_version": "UNKNOWN",
            "harness_version_source": "unknown",
            "skill_id": (
                "code-search"
                if case_id == "bp-002-opencode-skill-load-observation"
                else "verification-before-completion"
            ),
            "skill_source_sha256": "a" * 64,
            "explicit_load": "observed",
            "trigger_info": "observed",
            "permission_check": "not_checked",
            "scope": {
                "kind": "harness_skill",
                "harness_id": "opencode",
                "skill_id": (
                    "code-search"
                    if case_id == "bp-002-opencode-skill-load-observation"
                    else "verification-before-completion"
                ),
            },
            "observed_at": "2026-12-28T09:00:00Z",
            "limitations": ["Self-reported session observation; not independently attested."],
        }
        values.update(overrides)
        return values

    def test_runtime_observation_records_unknown_version_and_unchecked_permission(self):
        case_id = "bp-050-opencode-skill-trigger-permission-observation"
        cases = evaluation.load_cases(ROOT / "registry/evaluation-cases.json")
        evidence = evaluation.record_runtime_observation(
            self.runtime_observation(case_id),
            cases,
            commit=self.current_commit(),
            environment=evaluation.current_environment(),
        )
        validated = evaluation.validate_evidence(evidence, cases, self.practices, git_root=ROOT)
        self.assertEqual(validated["evidence_kind"], "runtime_observation")
        self.assertEqual(validated["provenance"], "reported_runtime_observation")
        self.assertEqual(validated["execution_attestation"], "unverified")
        self.assertEqual(validated["execution_status"], "UNKNOWN")
        self.assertEqual(validated["result"], "not_verified")
        self.assertEqual(validated["observations"]["harness_version"], "UNKNOWN")
        self.assertEqual(validated["observations"]["harness_version_source"], "unknown")
        self.assertEqual(validated["observations"]["permission_check"], "not_checked")
        candidate = evaluation.registry_candidate(
            validated, cases, self.practices, git_root=ROOT,
        )
        self.assertFalse(candidate["automatic_write"])
        self.assertEqual(
            candidate["evidence"]["observations"]["permission_check"],
            "not_checked",
        )

    def test_runtime_observation_rejects_bad_digest_scope_and_claimed_attestation(self):
        cases = evaluation.load_cases(ROOT / "registry/evaluation-cases.json")
        case_id = "bp-002-opencode-skill-load-observation"
        commit = self.current_commit()
        environment = evaluation.current_environment()
        invalid_inputs = (
            self.runtime_observation(case_id, skill_source_sha256="not-a-digest"),
            self.runtime_observation(case_id, scope={"kind": "all-harnesses"}),
            self.runtime_observation(case_id, execution_attestation="verified"),
        )
        for observation in invalid_inputs:
            with self.subTest(observation=observation):
                with self.assertRaises(ValueError):
                    evaluation.record_runtime_observation(
                        observation, cases, commit=commit, environment=environment,
                    )

    def test_runtime_cases_are_limited_to_bp002_and_bp050_skill_observations(self):
        cases = {
            case["id"]: case
            for case in evaluation.load_cases(
                ROOT / "registry/evaluation-cases.json"
            )["cases"]
        }
        bp002 = cases["bp-002-opencode-skill-load-observation"]
        bp050 = cases["bp-050-opencode-skill-trigger-permission-observation"]
        self.assertEqual(bp002["practice_id"], "BP-002")
        self.assertEqual(bp050["practice_id"], "BP-050")
        self.assertEqual(bp002["method"], "reported_runtime_observation")
        self.assertEqual(bp050["method"], "reported_runtime_observation")

    def test_run_executes_local_artifact_check_without_claiming_effectiveness(self):
        evidence = self.evidence()
        self.assertEqual(evidence["execution_status"], "executed")
        self.assertEqual(evidence["result"], "supported")
        self.assertEqual(evidence["practice_id"], "BP-001")
        self.assertEqual(evidence["target_commit"], HISTORICAL_COMMIT)
        self.assertEqual(evidence["environment"], evaluation.current_environment())
        self.assertEqual(evidence["input_sha256"], FIXED_AGENTS_SHA256)
        self.assertNotIn("model", evidence)
        self.assertNotIn(str(ROOT), json.dumps(evidence))

    def test_current_static_v1_case_remains_executable_and_reproducible(self):
        commit = self.current_commit()
        evidence = evaluation.run_case(
            "bp-001-root-agent-command-contract-v2",
            ROOT,
            commit=commit,
            environment=evaluation.current_environment(),
            git_root=ROOT,
        )
        validated = evaluation.validate_evidence(
            evidence, self.cases, self.practices, git_root=ROOT,
        )
        candidate = evaluation.registry_candidate(
            validated, self.cases, self.practices, git_root=ROOT,
        )
        self.assertEqual(validated["schema_version"], 1)
        self.assertEqual(validated["method"], "static_instruction_artifact_check")
        self.assertEqual(candidate["evidence_kind"], "static_artifact")
        self.assertEqual(candidate["deterministic_reproduction"], "verified")

    def test_run_rejects_input_symlink_that_escapes_evaluation_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").symlink_to(ROOT / "AGENTS.md")
            commit = HISTORICAL_COMMIT
            environment = evaluation.current_environment()
            with self.assertRaisesRegex(ValueError, "evaluation input must stay within root"):
                evaluation.run_case(
                    "bp-001-root-agent-command-contract",
                    root,
                    commit=commit,
                    environment=environment,
                    git_root=ROOT,
                )

    def test_validation_rejects_input_digest_mismatch(self):
        evidence = self.evidence()
        evidence["input_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "input identity"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_evidence_digest_mismatch(self):
        evidence = self.evidence()
        evidence["evidence_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "evidence digest"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_non_string_evaluation_identity_cleanly(self):
        evidence = self.evidence()
        evidence["evaluation_id"] = []
        with self.assertRaisesRegex(ValueError, "evaluation identity"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_supported_result_without_execution(self):
        evidence = self.evidence()
        evidence["execution_status"] = "NOT_RUN"
        with self.assertRaisesRegex(ValueError, "NOT_RUN"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_v1_static_reproduction_is_verified_only_after_observations_are_recomputed(self):
        executed = evaluation.validate_evidence(
            self.evidence(), self.cases, self.practices, git_root=ROOT,
        )
        self.assertEqual(
            evaluation.registry_candidate(
                executed, self.cases, self.practices, git_root=ROOT,
            )["deterministic_reproduction"],
            "verified",
        )

        not_run = self.evidence()
        not_run["execution_status"] = "NOT_RUN"
        not_run["result"] = "not_verified"
        not_run["observations"] = []
        self.reseal(not_run)
        validated = evaluation.validate_evidence(
            not_run, self.cases, self.practices, git_root=ROOT,
        )
        self.assertEqual(
            evaluation.registry_candidate(
                validated, self.cases, self.practices, git_root=ROOT,
            )["deterministic_reproduction"],
            "not_performed",
        )

    def test_validation_rejects_failed_execution_as_practice_result(self):
        evidence = self.evidence()
        evidence["execution_status"] = "failed"
        evidence["result"] = "contradicted"
        with self.assertRaisesRegex(ValueError, "failed execution"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_practice_identity_mismatch(self):
        evidence = self.evidence()
        evidence["practice_id"] = "BP-002"
        with self.assertRaisesRegex(ValueError, "Practice identity"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_claim_scope_mismatch(self):
        evidence = self.evidence()
        evidence["scope"] = {"kind": "all_repositories", "path": "AGENTS.md"}
        with self.assertRaisesRegex(ValueError, "scope"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_result_conflicting_with_observations(self):
        evidence = self.evidence()
        evidence["result"] = "contradicted"
        with self.assertRaisesRegex(ValueError, "observations"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_another_commit(self):
        evidence = self.evidence()
        with self.assertRaisesRegex(ValueError, "commit"):
            evaluation.validate_evidence(
                evidence,
                self.cases,
                self.practices,
                expected_commit="a" * 40,
            )

    def test_validation_rejects_self_consistent_evidence_for_missing_commit(self):
        evidence = self.evidence()
        evidence["target_commit"] = "f" * 40
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "target commit is unavailable"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_unapproved_environment_metadata(self):
        evidence = self.evidence()
        evidence["environment"]["access_token"] = "fixture-secret"
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "invalid execution environment"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_recomputes_observations_against_commit_blob(self):
        evidence = self.evidence()
        evidence["observations"][0]["passed"] = False
        evidence["result"] = "mixed"
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "observations do not match target blob"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_validation_rejects_commit_with_different_case_input_blob(self):
        evidence = self.evidence()
        evidence["target_commit"] = "aba41ba398847d6b6efe2cd31992c73dcd988b88"
        self.reseal(evidence)
        with self.assertRaisesRegex(ValueError, "input identity mismatch"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_valid_evidence_reproduces_from_current_commit_blob(self):
        evidence = self.evidence()
        result = evaluation.validate_evidence(evidence, self.cases, self.practices)
        self.assertEqual(result["target_commit"], HISTORICAL_COMMIT)
        self.assertEqual(result["result"], "supported")

    def test_blob_reader_rejects_commit_without_fixed_input_blob(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True, timeout=10)
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.name=Fixture",
                 "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty",
                 "-qm", "fixture"],
                check=True,
                timeout=10,
            )
            commit = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                check=True,
                text=True,
                capture_output=True,
                timeout=10,
            ).stdout.strip()
            with self.assertRaisesRegex(ValueError, "target commit is unavailable"):
                evaluation.read_case_blob(root, commit, "AGENTS.md")

    def test_validation_rejects_synthetic_fixture_as_local_execution(self):
        evidence = self.evidence()
        evidence["provenance"] = "synthetic_fixture"
        with self.assertRaisesRegex(ValueError, "synthetic"):
            evaluation.validate_evidence(evidence, self.cases, self.practices)

    def test_candidate_is_non_mutating_and_never_changes_registry(self):
        evidence = self.evidence()
        before = copy.deepcopy(self.practices["BP-001"])
        candidate = evaluation.registry_candidate(evidence, self.cases, self.practices)
        self.assertEqual(candidate["practice_id"], "BP-001")
        self.assertEqual(candidate["case_result"], "supported")
        self.assertEqual(candidate["decision"], "no_change")
        self.assertEqual(candidate["practice_local_eval"], before["local_eval"])
        self.assertNotIn("proposed_local_eval", candidate)
        self.assertFalse(candidate["automatic_write"])
        self.assertIn("evidence", candidate)
        self.assertEqual(candidate["evidence"]["target_commit"], HISTORICAL_COMMIT)
        self.assertEqual(
            candidate["evidence"]["claim"],
            "The repository root AGENTS.md contains the declared local validation commands.",
        )
        self.assertEqual(candidate["evidence"]["scope"]["path"], "AGENTS.md")
        self.assertNotIn(str(ROOT), json.dumps(candidate))
        self.assertEqual(self.practices["BP-001"], before)

    def test_candidate_rejects_mixed_or_contradicted_case_result_as_practice_change(self):
        for result, passed in (
            ("mixed", [False, True, True]),
            ("contradicted", [False, False, False]),
        ):
            with self.subTest(result=result):
                evidence = self.evidence()
                for observation, value in zip(evidence["observations"], passed):
                    observation["passed"] = value
                evidence["result"] = result
                self.reseal(evidence)
                with self.assertRaisesRegex(ValueError, "observations do not match target blob"):
                    evaluation.registry_candidate(evidence, self.cases, self.practices)

    def test_registered_evidence_preserves_case_level_identity_and_practice_state(self):
        data = json.loads((ROOT / "registry/evaluation-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(
            {item["evaluation_id"] for item in data["evaluations"]},
            {
                "EV-c5b87d9e4e2c2f9fcee27ef7",
                "EV-c2799028dd995bc6e08a8694",
                "EV-ed3be7166288661660d2172a",
                "EV-d515bbf25cab78d35b0fa9cd",
            },
        )
        self.assertEqual(
            {item["practice_id"] for item in data["evaluations"]},
            {"BP-001", "BP-050"},
        )
        self.assertEqual(
            {item["local_eval"] for item in self.practices.values()},
            {"not_verified"},
        )

    def test_validation_rejects_duplicate_or_unknown_case_fields(self):
        raw = {
            "schema_version": 1,
            "cases": [
                {
                    "id": "bad",
                    "practice_id": "BP-001",
                    "claim": "scoped claim",
                    "scope": {"kind": "repository_root", "path": "AGENTS.md"},
                    "method": "static_instruction_artifact_check",
                    "input": {"path": "AGENTS.md", "sha256": FIXED_AGENTS_SHA256},
                    "checks": [{"id": "exists", "contains": "AGENTS.md"}],
                    "limitations": ["No behavior claim."],
                    "reproduction": ["Run the check."],
                    "unexpected": True,
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "case"):
                evaluation.load_cases(path)

    def test_case_validation_rejects_non_object_input_as_a_validation_error(self):
        raw = {
            "schema_version": 1,
            "cases": [
                {
                    "id": "bad",
                    "practice_id": "BP-001",
                    "claim": "scoped claim",
                    "scope": {"kind": "repository_root", "path": "AGENTS.md"},
                    "method": "static_instruction_artifact_check",
                    "input": "AGENTS.md",
                    "checks": [{"id": "exists", "contains": "AGENTS.md"}],
                    "limitations": ["No behavior claim."],
                    "reproduction": ["Run the check."],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "input"):
                evaluation.load_cases(path)


if __name__ == "__main__":
    unittest.main()
