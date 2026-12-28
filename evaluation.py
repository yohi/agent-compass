"""Offline, evidence-bound local evaluations; never mutates Practice state."""

from datetime import datetime, timezone
import hashlib
import json
import platform
from pathlib import Path
import re
import sys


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
STATUSES = {"executed", "NOT_RUN", "failed", "UNKNOWN"}
RESULTS = {"supported", "mixed", "contradicted", "not_verified"}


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
             and data["schema_version"] == 1 and isinstance(data["cases"], list),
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
        _require(case["scope"] == {"kind": "repository_root", "path": "AGENTS.md"},
                 "unsupported evaluation scope")
        _require(case["method"] == "static_instruction_artifact_check",
                 "unsupported evaluation method")
        input_identity = case["input"]
        _require(isinstance(input_identity, dict)
                 and set(input_identity) == {"path", "sha256"}
                 and input_identity.get("path") == "AGENTS.md"
                 and isinstance(input_identity.get("sha256"), str)
                 and SHA256.fullmatch(input_identity["sha256"]),
                 "invalid evaluation input identity")
        _require(isinstance(case["checks"], list) and case["checks"], "evaluation checks are required")
        check_ids = set()
        for check in case["checks"]:
            _require(isinstance(check, dict) and set(check) == {"id", "contains"}
                     and isinstance(check["id"], str) and check["id"]
                     and check["id"] not in check_ids
                     and isinstance(check["contains"], str) and check["contains"].strip(),
                     "invalid evaluation check")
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
    _require(isinstance(cases, dict) and cases.get("schema_version") == 1
             and isinstance(cases.get("cases"), list), "invalid evaluation case registry")
    matches = [case for case in cases["cases"] if case.get("id") == case_id]
    _require(len(matches) == 1, "unknown evaluation case")
    return matches[0]


def run_case(case_id, root, *, commit, environment):
    cases = load_cases(ROOT / "registry/evaluation-cases.json")
    case = _case_by_id(case_id, cases)
    _require(isinstance(commit, str) and COMMIT.fullmatch(commit), "invalid target commit")
    _require(isinstance(environment, dict) and environment
             and all(isinstance(key, str) and isinstance(value, str) and value
                     for key, value in environment.items()), "invalid execution environment")
    root_path = Path(root).resolve()
    path = (root_path / case["input"]["path"]).resolve(strict=True)
    try:
        path.relative_to(root_path)
    except ValueError as exc:
        raise ValueError("evaluation input must stay within root") from exc
    raw = path.read_bytes()
    input_sha256 = _sha256(raw)
    _require(input_sha256 == case["input"]["sha256"], "evaluation input identity mismatch")
    text = raw.decode("utf-8")
    observations = [
        {"id": check["id"], "passed": check["contains"] in text}
        for check in case["checks"]
    ]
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
    evidence = {
        "schema_version": 1,
        "evaluation_id": evaluation_id,
        "practice_id": case["practice_id"],
        "case_id": case_id,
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
    evidence["evidence_sha256"] = _evidence_digest(evidence)
    return evidence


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
    _require(isinstance(evidence["environment"], dict) and evidence["environment"]
             and all(isinstance(key, str) and isinstance(value, str) and value
                     for key, value in evidence["environment"].items()),
             "invalid execution environment")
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


def _validate_observations(evidence, case):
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


def validate_evidence(evidence, cases, practices, *, expected_commit=None):
    _require(isinstance(evidence, dict) and set(evidence) == EVIDENCE_FIELDS,
             "invalid evidence fields")
    _require(type(evidence["schema_version"]) is int and evidence["schema_version"] == 1,
             "invalid evidence schema")
    _require(evidence["provenance"] == "local_execution", "synthetic evidence cannot be accepted")
    case = _case_by_id(evidence["case_id"], cases)
    _validate_evidence_context(evidence, case, practices, expected_commit)
    _validate_observations(evidence, case)
    _validate_evidence_digests(evidence)
    return evidence


def registry_candidate(evidence, cases, practices):
    validate_evidence(evidence, cases, practices)
    return {
        "schema_version": 1,
        "practice_id": evidence["practice_id"],
        "case_id": evidence["case_id"],
        "proposed_local_eval": evidence["result"],
        "evidence_ref": evidence["evidence_ref"],
        "evidence": {
            key: evidence[key]
            for key in (
                "evaluation_id", "claim", "scope", "method", "execution_status",
                "result", "target_commit", "environment", "input_sha256",
                "observations_sha256", "evidence_sha256", "limitations", "reproduction",
            )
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
