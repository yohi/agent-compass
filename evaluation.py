"""Offline, evidence-bound local evaluations; never mutates Practice state."""

import hashlib
import json
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
COMMIT = re.compile(r"[0-9a-f]{40}\Z")
CASE_FIELDS = {
    "id", "practice_id", "claim", "scope", "method", "input", "checks",
    "limitations", "reproduction",
}
EVIDENCE_FIELDS = {
    "schema_version", "evaluation_id", "practice_id", "case_id", "claim",
    "scope", "method", "execution_status", "result", "provenance",
    "target_commit", "environment", "input_sha256", "case_sha256",
    "observations", "observations_sha256", "executed_at", "limitations",
    "reproduction", "evidence_ref", "evidence_sha256",
}
EVIDENCE_FIELDS_V2 = EVIDENCE_FIELDS | {"evidence_kind", "execution_attestation"}
STATUSES = {"executed", "NOT_RUN", "failed", "UNKNOWN"}
RESULTS = {"supported", "mixed", "contradicted", "not_verified"}
ENVIRONMENT_FIELDS = {"python", "os", "os_release"}
MAX_CASE_BLOB_BYTES = 1024 * 1024
COMMAND_TIMEOUT_SECONDS = 180
COMMAND_OUTPUT_LIMIT_BYTES = 1024 * 1024
COMMAND_OUTPUT_CHUNK_BYTES = 8192
COMMANDS = {
    "validate": (sys.executable, str(ROOT / "compass.py"), "validate"),
    "render-check": (sys.executable, str(ROOT / "compass.py"), "render", "--check"),
    "unittest": (
        sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v",
    ),
}
CASE_REGISTRY_VERSIONS = {1, 2}
RUNTIME_OBSERVATION_FIELDS = {
    "schema_version", "practice_id", "claim", "case_id", "harness_id", "harness_version",
    "harness_version_source", "skill_id", "skill_source_sha256",
    "explicit_load", "trigger_info", "permission_check", "scope",
    "observed_at", "limitations",
}
RUNTIME_OBSERVATION_VALUES = {"observed", "not_observed", "unknown"}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _digest(value):
    return _sha256(_canonical(value))


def _case_digest(case):
    return _digest(case)


def _evidence_digest(evidence):
    return _digest({key: value for key, value in evidence.items() if key != "evidence_sha256"})


def _evaluation_id(case_id, target_commit, input_sha256, observations_sha256, environment):
    identity = {
        "case_id": case_id,
        "target_commit": target_commit,
        "input_sha256": input_sha256,
        "observations_sha256": observations_sha256,
        "environment": environment,
    }
    return "EV-" + _digest(identity)[:24]


def load_cases(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    _require(isinstance(data, dict) and set(data) == {"schema_version", "cases"}
             and type(data["schema_version"]) is int
             and data["schema_version"] in CASE_REGISTRY_VERSIONS
             and isinstance(data["cases"], list),
             "invalid evaluation case registry")
    ids = set()
    for case in data["cases"]:
        _require(isinstance(case, dict) and set(case) == CASE_FIELDS, "invalid evaluation case fields")
        _require(isinstance(case["id"], str) and case["id"] and case["id"] not in ids,
                 "invalid or duplicate evaluation case id")
        ids.add(case["id"])
        _require(isinstance(case["practice_id"], str) and re.fullmatch(r"BP-\d+", case["practice_id"]),
                 "invalid evaluation case Practice identity")
        _require(isinstance(case["claim"], str) and case["claim"].strip(), "invalid evaluation claim")
        if case["method"] == "reported_runtime_observation":
            _require(
                isinstance(case["scope"], dict)
                and case["scope"].get("kind") == "harness_skill",
                "unsupported runtime observation scope",
            )
        else:
            _require(case["scope"] == {"kind": "repository_root", "path": "AGENTS.md"},
                     "unsupported evaluation scope")
        _require(case["method"] in {
            "static_instruction_artifact_check", "fixed_command_execution",
            "reported_runtime_observation",
        },
                 "unsupported evaluation method")
        input_identity = case["input"]
        if case["method"] == "reported_runtime_observation":
            _require(
                isinstance(input_identity, dict)
                and input_identity == {"kind": "reported_runtime_observation"}
                and case["scope"] == {
                    "kind": "harness_skill",
                    "harness_id": case["scope"].get("harness_id"),
                    "skill_id": case["scope"].get("skill_id"),
                }
                and isinstance(case["scope"].get("harness_id"), str)
                and case["scope"]["harness_id"]
                and isinstance(case["scope"].get("skill_id"), str)
                and case["scope"]["skill_id"],
                "invalid runtime observation identity",
            )
        else:
            _require(isinstance(input_identity, dict)
                     and set(input_identity) == {"path", "sha256"}
                     and input_identity.get("path") == "AGENTS.md"
                     and isinstance(input_identity.get("sha256"), str)
                     and SHA256.fullmatch(input_identity["sha256"]),
                     "invalid evaluation input identity")
        _require(isinstance(case["checks"], list) and case["checks"], "evaluation checks are required")
        check_ids = set()
        for check in case["checks"]:
            common_valid = (
                isinstance(check, dict)
                and isinstance(check.get("id"), str)
                and bool(check["id"])
                and check["id"] not in check_ids
            )
            if case["method"] == "static_instruction_artifact_check":
                _require(
                    common_valid and set(check) == {"id", "contains"}
                    and isinstance(check["contains"], str) and check["contains"].strip(),
                    "invalid evaluation check",
                )
            elif case["method"] == "fixed_command_execution":
                _require(
                    common_valid and set(check) == {"id", "command_id"}
                    and isinstance(check["command_id"], str)
                    and check["command_id"] in COMMANDS,
                    "invalid evaluation command check",
                )
            else:
                _require(
                    common_valid and set(check) == {"id", "field"}
                    and check["field"] in {
                        "explicit_load", "trigger_info", "permission_check",
                    },
                    "invalid runtime observation check",
                )
            check_ids.add(check["id"])
        _require(isinstance(case["limitations"], list) and case["limitations"]
                 and all(isinstance(item, str) and item.strip() for item in case["limitations"]),
                 "evaluation limitations are required")
        _require(isinstance(case["reproduction"], list) and case["reproduction"]
                 and all(isinstance(item, str) and item.strip() for item in case["reproduction"]),
                 "evaluation reproduction steps are required")
    _require(ids, "evaluation case registry is empty")
    return data


def _case_by_id(case_id, cases):
    _require(isinstance(cases, dict) and cases.get("schema_version") in {1, 2}
             and isinstance(cases.get("cases"), list), "invalid evaluation case registry")
    matches = [case for case in cases["cases"] if case.get("id") == case_id]
    _require(len(matches) == 1, "unknown evaluation case")
    return matches[0]


def read_case_blob(git_root, commit, case_path):
    _require(isinstance(commit, str) and COMMIT.fullmatch(commit), "invalid target commit")
    _require(case_path == "AGENTS.md", "unsupported evaluation input path")
    root = Path(git_root).resolve(strict=True)

    def git_output(*args):
        try:
            result = subprocess.run(
                ["git", "--no-replace-objects", "-C", str(root), *args],
                check=False,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("target commit is unavailable") from exc
        _require(result.returncode == 0, "target commit is unavailable")
        return result.stdout

    repository_root = git_output("rev-parse", "--show-toplevel").decode().strip()
    _require(Path(repository_root).resolve() == root, "target Git root is invalid")
    resolved_commit = git_output("rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
    _require(resolved_commit == commit, "target commit is unavailable")
    blob_oid = git_output("rev-parse", "--verify", f"{commit}:{case_path}").decode().strip()
    _require(re.fullmatch(r"[0-9a-f]{40}", blob_oid) is not None,
             "target case blob is unavailable")
    object_type = git_output("cat-file", "-t", blob_oid).decode().strip()
    _require(object_type == "blob", "target case blob is unavailable")
    try:
        blob_size = int(git_output("cat-file", "-s", blob_oid).decode().strip())
    except ValueError as exc:
        raise ValueError("target case blob is unavailable") from exc
    _require(0 <= blob_size <= MAX_CASE_BLOB_BYTES, "target case blob exceeds size limit")
    raw = git_output("cat-file", "blob", blob_oid)
    _require(len(raw) == blob_size, "target case blob is unavailable")
    return raw


def _validated_environment(environment):
    return (
        isinstance(environment, dict)
        and set(environment) == ENVIRONMENT_FIELDS
        and all(
            isinstance(value, str) and value and len(value) <= 128
            for value in environment.values()
        )
    )


def _observe(case, raw):
    text = raw.decode("utf-8")
    return [
        {"id": check["id"], "passed": check["contains"] in text}
        for check in case["checks"]
    ]


def _empty_command_result(command_id, execution_status, *, exit_code=None, elapsed_ms=0):
    empty_digest = _sha256(b"")
    return {
        "id": command_id,
        "command_id": command_id,
        "execution_status": execution_status,
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_sha256": empty_digest,
        "stderr_sha256": empty_digest,
    }


def _terminate_process(process):
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _execute_command(command_id):
    _require(isinstance(command_id, str) and command_id in COMMANDS,
             "unsupported command identifier")
    argv = COMMANDS[command_id]
    _require(isinstance(argv, tuple) and argv and all(isinstance(arg, str) for arg in argv),
             "invalid fixed command")
    started = time.monotonic()
    stdout_hash = hashlib.sha256()
    stderr_hash = hashlib.sha256()
    counts = {"stdout": 0, "stderr": 0}
    counts_lock = threading.Lock()
    output_limit = threading.Event()

    with tempfile.TemporaryDirectory(prefix="agent-compass-eval-") as temp_home:
        environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": temp_home,
            "TMPDIR": temp_home,
            "TMP": temp_home,
            "TEMP": temp_home,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for name in ("SYSTEMROOT", "WINDIR"):
            if name in os.environ:
                environment[name] = os.environ[name]

        try:
            process = subprocess.Popen(
                argv,
                cwd=ROOT,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                start_new_session=(os.name == "posix"),
            )
        except OSError:
            return _empty_command_result(
                command_id, "launch_failed",
                elapsed_ms=max(0, int((time.monotonic() - started) * 1000)),
            )

        def read_stream(stream, name, digest):
            while True:
                chunk = stream.read(COMMAND_OUTPUT_CHUNK_BYTES)
                if not chunk:
                    return
                with counts_lock:
                    counts[name] += len(chunk)
                    digest.update(chunk)
                    if sum(counts.values()) > COMMAND_OUTPUT_LIMIT_BYTES:
                        output_limit.set()
                if output_limit.is_set():
                    return

        readers = [
            threading.Thread(
                target=read_stream,
                args=(process.stdout, "stdout", stdout_hash),
                daemon=True,
            ),
            threading.Thread(
                target=read_stream,
                args=(process.stderr, "stderr", stderr_hash),
                daemon=True,
            ),
        ]
        for reader in readers:
            reader.start()

        status = "completed"
        try:
            while True:
                if output_limit.is_set():
                    status = "output_limited"
                    _terminate_process(process)
                    break
                if time.monotonic() - started > COMMAND_TIMEOUT_SECONDS:
                    status = "timed_out"
                    _terminate_process(process)
                    break
                if process.poll() is not None and all(not reader.is_alive() for reader in readers):
                    break
                time.sleep(0.01)
            return_code = process.wait()
            for reader in readers:
                reader.join(timeout=5)
            process.stdout.close()
            process.stderr.close()
        except BaseException:
            with suppress(BaseException):
                _terminate_process(process)
            for reader in readers:
                with suppress(BaseException):
                    reader.join(timeout=5)
            for stream in (process.stdout, process.stderr):
                with suppress(BaseException):
                    stream.close()
            raise

    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    if output_limit.is_set():
        status = "output_limited"
    elif status == "completed" and return_code != 0:
        status = "nonzero_exit"
    return {
        "id": command_id,
        "command_id": command_id,
        "execution_status": status,
        "exit_code": return_code,
        "elapsed_ms": elapsed_ms,
        "stdout_bytes": counts["stdout"],
        "stderr_bytes": counts["stderr"],
        "stdout_sha256": stdout_hash.hexdigest(),
        "stderr_sha256": stderr_hash.hexdigest(),
    }


def _version_two_id(evidence_kind, case_id, target_commit, input_sha256,
                    observations_sha256, environment):
    return "EV-" + _digest({
        "schema_version": 2,
        "evidence_kind": evidence_kind,
        "case_id": case_id,
        "target_commit": target_commit,
        "input_sha256": input_sha256,
        "observations_sha256": observations_sha256,
        "environment": environment,
    })[:24]


def _command_checkout_state(root):
    try:
        top_level = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain=v1", "--untracked-files=all"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        return Path(top_level).resolve(strict=True), head, status
    except (OSError, RuntimeError, UnicodeError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError("command execution requires the current clean checkout") from exc


def _require_command_checkout(root, commit, git_root=None):
    _require(isinstance(commit, str) and COMMIT.fullmatch(commit), "invalid target commit")
    git_root = root if git_root is None else git_root
    try:
        root_path = Path(root).resolve(strict=True)
        git_path = Path(git_root).resolve(strict=True)
        expected_root = ROOT.resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("command execution requires the current clean checkout") from exc
    _require(
        root_path == expected_root and git_path == expected_root,
        "command execution requires the current clean checkout",
    )
    top_level, head, status = _command_checkout_state(root_path)
    _require(
        top_level == expected_root,
        "command execution requires the current clean checkout",
    )
    _require(head == commit, "command execution target commit differs from checkout HEAD")
    _require(
        not status,
        "command execution requires the current clean checkout",
    )


def _require_commit_available(git_root, commit):
    _require(isinstance(commit, str) and COMMIT.fullmatch(commit), "invalid target commit")
    try:
        result = subprocess.run(
            [
                "git", "--no-replace-objects", "-C",
                str(Path(git_root).resolve(strict=True)),
                "rev-parse", "--verify", f"{commit}^{{commit}}",
            ],
            check=False,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("target commit is unavailable") from exc
    _require(result.returncode == 0 and result.stdout.decode().strip() == commit,
             "target commit is unavailable")


def _validate_runtime_observation_input(observation, case):
    _require(
        isinstance(observation, dict)
        and set(observation) == RUNTIME_OBSERVATION_FIELDS
        and type(observation["schema_version"]) is int
        and observation["schema_version"] == 1,
        "invalid runtime observation fields",
    )
    _require(
        observation["case_id"] == case["id"]
        and observation["practice_id"] == case["practice_id"]
        and observation["claim"] == case["claim"]
        and observation["harness_id"] == case["scope"]["harness_id"]
        and observation["skill_id"] == case["scope"]["skill_id"]
        and observation["scope"] == case["scope"],
        "runtime observation scope mismatch",
    )
    version = observation["harness_version"]
    version_source = observation["harness_version_source"]
    _require(
        isinstance(version, str) and bool(version) and len(version) <= 128
        and isinstance(version_source, str)
        and version_source in {"runtime_reported", "configured", "unknown"}
        and ((version == "UNKNOWN") == (version_source == "unknown")),
        "invalid harness version source",
    )
    _require(
        isinstance(observation["skill_source_sha256"], str)
        and SHA256.fullmatch(observation["skill_source_sha256"]),
        "invalid Skill source digest",
    )
    for field in ("explicit_load", "trigger_info"):
        _require(
            isinstance(observation[field], str)
            and observation[field] in RUNTIME_OBSERVATION_VALUES,
            "invalid runtime observation value",
        )
    _require(
        isinstance(observation["permission_check"], str)
        and observation["permission_check"] in {"checked", "not_checked", "unknown"},
        "invalid permission check value",
    )
    _require(isinstance(observation["observed_at"], str),
             "invalid reported observation time")
    try:
        observed_at = datetime.fromisoformat(
            observation["observed_at"].replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise ValueError("invalid reported observation time") from exc
    _require(observed_at.tzinfo is not None,
             "reported observation time requires timezone")
    limitations = observation["limitations"]
    _require(
        isinstance(limitations, list) and bool(limitations)
        and len(limitations) <= 8
        and all(isinstance(item, str) and item.strip() and len(item) <= 500
                for item in limitations),
        "invalid runtime observation limitations",
    )


def record_runtime_observation(observation, cases, *, commit, environment, git_root=ROOT):
    _require(
        isinstance(cases, dict)
        and cases.get("schema_version") in CASE_REGISTRY_VERSIONS
        and isinstance(cases.get("cases"), list),
        "invalid evaluation case registry",
    )
    case_id = observation.get("case_id") if isinstance(observation, dict) else None
    case = _case_by_id(case_id, cases)
    _require(case["method"] == "reported_runtime_observation",
             "case is not a Runtime Observation Case")
    _validate_runtime_observation_input(observation, case)
    _require(_validated_environment(environment), "invalid execution environment")
    _require_commit_available(git_root, commit)
    recorded_observation = {
        key: observation[key]
        for key in RUNTIME_OBSERVATION_FIELDS
        if key not in {"schema_version", "case_id"}
    }
    input_sha256 = observation["skill_source_sha256"]
    observations_sha256 = _digest(recorded_observation)
    evidence = {
        "schema_version": 2,
        "evaluation_id": _version_two_id(
            "runtime_observation", case["id"], commit, input_sha256,
            observations_sha256, environment,
        ),
        "practice_id": case["practice_id"],
        "case_id": case["id"],
        "claim": case["claim"],
        "scope": case["scope"],
        "method": case["method"],
        "execution_status": "UNKNOWN",
        "result": "not_verified",
        "provenance": "reported_runtime_observation",
        "target_commit": commit,
        "environment": environment,
        "input_sha256": input_sha256,
        "case_sha256": _case_digest(case),
        "observations": recorded_observation,
        "observations_sha256": observations_sha256,
        "executed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "limitations": case["limitations"],
        "reproduction": case["reproduction"],
        "evidence_ref": "",
        "evidence_kind": "runtime_observation",
        "execution_attestation": "unverified",
    }
    evidence["evidence_ref"] = "local-evaluation:" + evidence["evaluation_id"]
    evidence["evidence_sha256"] = _evidence_digest(evidence)
    return evidence


def _local_evidence_record(case, *, schema_version, evaluation_id, commit, environment,
                           input_sha256, observations, observations_sha256, result,
                           evidence_kind=None):
    evidence = {
        "schema_version": schema_version,
        "evaluation_id": evaluation_id,
        "practice_id": case["practice_id"],
        "case_id": case["id"],
        "claim": case["claim"],
        "scope": case["scope"],
        "method": case["method"],
        "execution_status": "executed",
        "result": result,
        "provenance": "local_execution",
        "target_commit": commit,
        "environment": environment,
        "input_sha256": input_sha256,
        "case_sha256": _case_digest(case),
        "observations": observations,
        "observations_sha256": observations_sha256,
        "executed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "limitations": case["limitations"],
        "reproduction": case["reproduction"],
        "evidence_ref": "local-evaluation:" + evaluation_id,
    }
    if schema_version == 2:
        evidence["evidence_kind"] = evidence_kind
        evidence["execution_attestation"] = "unverified"
    evidence["evidence_sha256"] = _evidence_digest(evidence)
    return evidence


def _run_command_case(case, root, *, commit, environment, git_root):
    _require_command_checkout(root, commit, git_root)
    committed_raw = read_case_blob(git_root, commit, case["input"]["path"])
    root_path = Path(root).resolve()
    artifact_path = (root_path / case["input"]["path"]).resolve(strict=True)
    try:
        artifact_path.relative_to(root_path)
    except ValueError as exc:
        raise ValueError("evaluation input must stay within root") from exc
    _require(artifact_path.read_bytes() == committed_raw,
             "working input does not match target commit blob")
    input_sha256 = _sha256(committed_raw)
    _require(input_sha256 == case["input"]["sha256"], "evaluation input identity mismatch")
    observations = []
    for check in case["checks"]:
        observation = _execute_command(check["command_id"])
        _require_command_checkout(root, commit, git_root)
        observation["id"] = check["id"]
        observations.append(observation)
    _require_command_checkout(root, commit, git_root)
    result = (
        "supported"
        if all(item["execution_status"] == "completed" and item["exit_code"] == 0
               for item in observations)
        else "not_verified"
    )
    observations_sha256 = _digest(observations)
    return _local_evidence_record(
        case,
        schema_version=2,
        evaluation_id=_version_two_id(
            "command_execution", case["id"], commit, input_sha256,
            observations_sha256, environment,
        ),
        commit=commit,
        environment=environment,
        input_sha256=input_sha256,
        observations=observations,
        observations_sha256=observations_sha256,
        result=result,
        evidence_kind="command_execution",
    )


def run_case(case_id, root, *, commit, environment, git_root=None):
    cases = load_cases(ROOT / "registry/evaluation-cases.json")
    case = _case_by_id(case_id, cases)
    if case_id == "bp-001-root-validation-command-execution":
        raise ValueError(
            "historical only; use "
            "bp-001-root-validation-command-execution-current-python "
            "for new command execution"
        )
    _require(isinstance(commit, str) and COMMIT.fullmatch(commit), "invalid target commit")
    _require(_validated_environment(environment), "invalid execution environment")
    git_root = root if git_root is None else git_root
    if case["method"] == "fixed_command_execution":
        return _run_command_case(
            case, root, commit=commit, environment=environment, git_root=git_root,
        )
    _require(
        case["method"] != "reported_runtime_observation",
        "reported runtime observations must use record_runtime_observation",
    )
    committed_raw = read_case_blob(git_root, commit, case["input"]["path"])
    root_path = Path(root).resolve()
    path = (root_path / case["input"]["path"]).resolve(strict=True)
    try:
        path.relative_to(root_path)
    except ValueError as exc:
        raise ValueError("evaluation input must stay within root") from exc
    raw = path.read_bytes()
    _require(raw == committed_raw, "working input does not match target commit blob")
    input_sha256 = _sha256(committed_raw)
    _require(input_sha256 == case["input"]["sha256"], "evaluation input identity mismatch")
    observations = _observe(case, committed_raw)
    passed = [item["passed"] for item in observations]
    if all(passed):
        result = "supported"
    elif any(passed):
        result = "mixed"
    else:
        result = "contradicted"
    observations_sha256 = _digest(observations)
    evaluation_id = _evaluation_id(
        case_id, commit, input_sha256, observations_sha256, environment
    )
    return _local_evidence_record(
        case,
        schema_version=1,
        evaluation_id=evaluation_id,
        commit=commit,
        environment=environment,
        input_sha256=input_sha256,
        observations=observations,
        observations_sha256=observations_sha256,
        result=result,
    )


def _derive_result(observations):
    passed = [item["passed"] for item in observations]
    if all(passed):
        return "supported"
    if any(passed):
        return "mixed"
    return "contradicted"


def _validate_evidence_context(evidence, case, practices, expected_commit):
    _require(evidence["practice_id"] == case["practice_id"]
             and evidence["practice_id"] in practices, "Practice identity mismatch")
    _require(
        evidence["claim"] == case["claim"]
        and evidence["scope"] == case["scope"]
        and evidence["method"] == case["method"],
        "evaluation claim, method, or scope mismatch",
    )
    _require(evidence["case_sha256"] == _case_digest(case), "evaluation case identity mismatch")
    _require(isinstance(evidence["target_commit"], str)
             and COMMIT.fullmatch(evidence["target_commit"]), "invalid target commit")
    if expected_commit is not None:
        _require(evidence["target_commit"] == expected_commit, "target commit mismatch")
    _require(_validated_environment(evidence["environment"]),
             "invalid execution environment")
    if case["method"] == "reported_runtime_observation":
        _require(
            isinstance(evidence["input_sha256"], str)
            and SHA256.fullmatch(evidence["input_sha256"]),
            "invalid runtime input identity",
        )
    else:
        _require(evidence["input_sha256"] == case["input"]["sha256"]
                 and SHA256.fullmatch(evidence["input_sha256"]), "input identity mismatch")
    _require(isinstance(evidence["execution_status"], str)
             and evidence["execution_status"] in STATUSES, "invalid execution status")
    _require(isinstance(evidence["result"], str)
             and evidence["result"] in RESULTS, "invalid evaluation result")
    _require(isinstance(evidence["executed_at"], str), "missing execution timestamp")
    try:
        parsed = datetime.fromisoformat(evidence["executed_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid execution timestamp") from exc
    _require(parsed.tzinfo is not None, "execution timestamp must include timezone")
    _require(evidence["limitations"] == case["limitations"]
             and evidence["reproduction"] == case["reproduction"],
             "evaluation scope or reproduction mismatch")
    _require(isinstance(evidence["evaluation_id"], str), "invalid evaluation identity")
    _require(evidence["evidence_ref"] == "local-evaluation:" + evidence["evaluation_id"],
             "missing evidence reference")


def _validate_observations(evidence, case, committed_raw):
    if evidence["execution_status"] != "executed":
        _require(evidence["result"] == "not_verified",
                 "NOT_RUN or failed execution cannot support a result")
        _require(isinstance(evidence["observations"], list)
                 and evidence["observations"] == [], "invalid observations for non-execution")
        return
    observations = evidence["observations"]
    expected_ids = [check["id"] for check in case["checks"]]
    _require(
        isinstance(observations, list)
        and [item.get("id") for item in observations if isinstance(item, dict)] == expected_ids
        and all(isinstance(item, dict) and set(item) == {"id", "passed"}
                and type(item["passed"]) is bool for item in observations),
        "invalid evaluation observations",
    )
    _require(evidence["result"] == _derive_result(observations),
             "evaluation result conflicts with observations")
    expected = _observe(case, committed_raw)
    _require(observations == expected,
             "evaluation observations do not match target blob")
    _require(evidence["result"] == _derive_result(expected),
             "evaluation result does not match target blob")


def _validate_evidence_digests(evidence):
    _require(isinstance(evidence["observations_sha256"], str)
             and SHA256.fullmatch(evidence["observations_sha256"])
             and evidence["observations_sha256"] == _digest(evidence["observations"]),
             "invalid observation digest")
    expected_id = _evaluation_id(
        evidence["case_id"],
        evidence["target_commit"],
        evidence["input_sha256"],
        evidence["observations_sha256"],
        evidence["environment"],
    )
    _require(isinstance(evidence["evaluation_id"], str)
             and evidence["evaluation_id"] == expected_id, "evaluation identity mismatch")
    _require(isinstance(evidence["evidence_ref"], str), "missing evidence reference")
    _require(isinstance(evidence["evidence_sha256"], str)
             and SHA256.fullmatch(evidence["evidence_sha256"])
             and evidence["evidence_sha256"] == _evidence_digest(evidence),
             "evidence digest mismatch")


def _validate_command_observations(evidence, case):
    observations = evidence["observations"]
    checks = case["checks"]
    fields = {
        "id", "command_id", "execution_status", "exit_code", "elapsed_ms",
        "stdout_bytes", "stderr_bytes", "stdout_sha256", "stderr_sha256",
    }
    statuses = {"completed", "launch_failed", "nonzero_exit", "timed_out", "output_limited"}
    _require(
        isinstance(observations, list)
        and len(observations) == len(checks)
        and all(
            isinstance(item, dict)
            and set(item) == fields
            and item["id"] == check["id"]
            and item["command_id"] == check["command_id"]
            for item, check in zip(observations, checks)
        ),
        "invalid command observations",
    )
    for item in observations:
        status = item["execution_status"]
        exit_code = item["exit_code"]
        _require(isinstance(status, str) and status in statuses,
                 "invalid command execution status")
        _require(
            (exit_code is None and status == "launch_failed")
            or (type(exit_code) is int and (
                (status == "completed" and exit_code == 0)
                or (status == "nonzero_exit" and exit_code != 0)
                or status in {"timed_out", "output_limited"}
            )),
            "invalid command exit code",
        )
        for field in ("elapsed_ms", "stdout_bytes", "stderr_bytes"):
            _require(type(item[field]) is int and item[field] >= 0,
                     "invalid command measurement")
        output_limit = (
            COMMAND_OUTPUT_LIMIT_BYTES
            if status == "completed"
            else COMMAND_OUTPUT_LIMIT_BYTES + COMMAND_OUTPUT_CHUNK_BYTES * 2
        )
        _require(
            item["stdout_bytes"] + item["stderr_bytes"] <= output_limit,
            "command output exceeded bounded capture",
        )
        _require(
            isinstance(item["stdout_sha256"], str)
            and SHA256.fullmatch(item["stdout_sha256"])
            and isinstance(item["stderr_sha256"], str)
            and SHA256.fullmatch(item["stderr_sha256"]),
            "invalid command output digest",
        )
    supported = all(
        item["execution_status"] == "completed" and item["exit_code"] == 0
        for item in observations
    )
    _require(
        evidence["result"] == ("supported" if supported else "not_verified"),
        "command result conflicts with observations",
    )


def _validate_evidence_v2(evidence, cases, practices, *, expected_commit, git_root):
    _require(
        isinstance(evidence, dict) and set(evidence) == EVIDENCE_FIELDS_V2
        and type(evidence["schema_version"]) is int and evidence["schema_version"] == 2,
        "invalid evidence v2 fields or schema",
    )
    _require(evidence["evidence_kind"] in {"command_execution", "runtime_observation"},
             "unsupported evidence kind")
    _require(evidence["execution_attestation"] == "unverified",
             "unsupported execution attestation")
    case = _case_by_id(evidence["case_id"], cases)
    if evidence["evidence_kind"] == "runtime_observation":
        _require(case["method"] == "reported_runtime_observation",
                 "Runtime Observation requires a matching Case")
        _require(evidence["provenance"] == "reported_runtime_observation",
                 "invalid Runtime Observation provenance")
    else:
        _require(case["method"] == "fixed_command_execution",
                 "command Evidence requires a fixed command Case")
    _validate_evidence_context(evidence, case, practices, expected_commit)
    if evidence["evidence_kind"] == "runtime_observation":
        _require(evidence["provenance"] == "reported_runtime_observation",
                 "invalid Runtime Observation provenance")
        _require_commit_available(git_root, evidence["target_commit"])
        _require(
            evidence["execution_status"] == "UNKNOWN"
            and evidence["result"] == "not_verified",
            "Runtime Observation cannot claim execution or a verified result",
        )
        observation = evidence["observations"]
        _require(isinstance(observation, dict), "invalid Runtime Observation payload")
        synthesized = {
            "schema_version": 1,
            "case_id": case["id"],
            **observation,
        }
        _validate_runtime_observation_input(synthesized, case)
        _require(
            evidence["input_sha256"] == observation["skill_source_sha256"],
            "Runtime Observation input digest mismatch",
        )
    else:
        _require(evidence["provenance"] == "local_execution",
                 "synthetic evidence cannot be accepted")
        committed_raw = read_case_blob(
            git_root, evidence["target_commit"], case["input"]["path"]
        )
        input_sha256 = _sha256(committed_raw)
        _require(
            evidence["provenance"] == "local_execution"
            and evidence["execution_status"] == "executed"
            and input_sha256 == case["input"]["sha256"]
            and evidence["input_sha256"] == input_sha256,
            "input identity mismatch with target commit blob",
        )
        _validate_command_observations(evidence, case)
    _require(
        isinstance(evidence["observations_sha256"], str)
        and SHA256.fullmatch(evidence["observations_sha256"])
        and evidence["observations_sha256"] == _digest(evidence["observations"]),
        "invalid observation digest",
    )
    expected_id = _version_two_id(
        evidence["evidence_kind"],
        evidence["case_id"],
        evidence["target_commit"],
        evidence["input_sha256"],
        evidence["observations_sha256"],
        evidence["environment"],
    )
    _require(evidence["evaluation_id"] == expected_id,
             "evaluation identity mismatch")
    _require(
        evidence["evidence_ref"] == "local-evaluation:" + evidence["evaluation_id"],
        "missing evidence reference",
    )
    _require(
        isinstance(evidence["evidence_sha256"], str)
        and SHA256.fullmatch(evidence["evidence_sha256"])
        and evidence["evidence_sha256"] == _evidence_digest(evidence),
        "evidence digest mismatch",
    )
    return evidence


def validate_evidence(evidence, cases, practices, *, expected_commit=None, git_root=ROOT):
    if isinstance(evidence, dict) and evidence.get("schema_version") == 2:
        return _validate_evidence_v2(
            evidence,
            cases,
            practices,
            expected_commit=expected_commit,
            git_root=git_root,
        )
    _require(isinstance(evidence, dict) and set(evidence) == EVIDENCE_FIELDS,
             "invalid evidence fields")
    _require(type(evidence["schema_version"]) is int and evidence["schema_version"] == 1,
             "invalid evidence schema")
    _require(evidence["provenance"] == "local_execution", "synthetic evidence cannot be accepted")
    case = _case_by_id(evidence["case_id"], cases)
    _require(
        case["method"] == "static_instruction_artifact_check",
        "Evidence schema v1 requires a static instruction artifact Case",
    )
    _validate_evidence_context(evidence, case, practices, expected_commit)
    committed_raw = read_case_blob(git_root, evidence["target_commit"], case["input"]["path"])
    input_sha256 = _sha256(committed_raw)
    _require(input_sha256 == case["input"]["sha256"]
             and evidence["input_sha256"] == input_sha256,
             "input identity mismatch with target commit blob")
    _validate_observations(evidence, case, committed_raw)
    _validate_evidence_digests(evidence)
    return evidence


def registry_candidate(evidence, cases, practices, *, git_root=ROOT):
    validate_evidence(evidence, cases, practices, git_root=git_root)
    evidence_kind = evidence.get("evidence_kind", "static_artifact")
    is_local_execution = evidence.get("schema_version") == 1
    return {
        "schema_version": 1,
        "practice_id": evidence["practice_id"],
        "case_id": evidence["case_id"],
        "evidence_kind": evidence_kind,
        "case_result": evidence["result"],
        "decision": "no_change",
        "practice_local_eval": practices[evidence["practice_id"]]["local_eval"],
        "reason": "case-level result does not change Practice-wide state",
        "deterministic_reproduction": (
            "verified"
            if is_local_execution and evidence["execution_status"] == "executed"
            else "not_performed"
        ),
        "execution_attestation": evidence.get("execution_attestation", "unverified"),
        "evidence_ref": evidence["evidence_ref"],
        "evidence": {
            **{
                key: evidence[key]
                for key in (
                    "evaluation_id", "claim", "scope", "method", "execution_status",
                    "result", "target_commit", "environment", "input_sha256",
                    "observations_sha256", "evidence_sha256", "limitations", "reproduction",
                )
            },
            **({
                "evidence_kind": evidence["evidence_kind"],
                "execution_attestation": evidence["execution_attestation"],
                "observations": evidence["observations"],
            } if not is_local_execution else {}),
        },
        "automatic_write": False,
        "production_registry_modified": False,
    }


def current_environment():
    return {
        "python": ".".join(str(part) for part in sys.version_info[:3]),
        "os": platform.system(),
        "os_release": platform.release(),
    }
