"""Closed, JSON-serializable types for autonomous knowledge candidates."""
from copy import deepcopy
from enum import StrEnum
import hashlib
import json
import math
import re
from typing import NotRequired, TypedDict


MAX_CANDIDATE_BYTES = 64 * 1024
MAX_TEXT_CHARS = 16 * 1024
MAX_REASON_CHARS = 600
MAX_EVIDENCE = 32
MAX_DEPENDENCIES = 64

SHA256 = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
DOCUMENT_SUFFIXES = frozenset({".html", ".htm", ".md", ".mdx", ".pdf", ".rst", ".txt"})


def valid_model_mention(value, prefixes):
    """Recognize a bounded model-like token, not an obvious document filename."""
    return (
        isinstance(value, str)
        and len(value) <= 80
        and any(value.startswith(prefix) for prefix in prefixes)
        and re.search(r"\d", value) is not None
        and not value.casefold().endswith(tuple(DOCUMENT_SUFFIXES))
    )


class SemanticRisk(StrEnum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"
    INVALID = "INVALID"


class CandidateType(StrEnum):
    PRACTICE_ADD = "PRACTICE_ADD"
    PRACTICE_UPDATE = "PRACTICE_UPDATE"
    PRACTICE_RETIRE = "PRACTICE_RETIRE"
    SOURCE_REGISTER = "SOURCE_REGISTER"
    SOURCE_UPDATE = "SOURCE_UPDATE"
    MODEL_REGISTER = "MODEL_REGISTER"
    MODEL_LIFECYCLE_UPDATE = "MODEL_LIFECYCLE_UPDATE"
    SELECTION_EVIDENCE_ADD = "SELECTION_EVIDENCE_ADD"
    SELECTION_EVIDENCE_UPDATE = "SELECTION_EVIDENCE_UPDATE"
    SELECTION_EVIDENCE_WITHDRAW = "SELECTION_EVIDENCE_WITHDRAW"


class OperationKind(StrEnum):
    SEMANTIC = "SEMANTIC"
    SUPPRESS = "SUPPRESS"
    REFRESH = "REFRESH"
    RESTORE = "RESTORE"


class CandidateState(StrEnum):
    DISCOVERED = "DISCOVERED"
    EXTRACTED = "EXTRACTED"
    VALIDATED = "VALIDATED"
    CURATED = "CURATED"
    READY = "READY"
    BATCHED = "BATCHED"
    MERGED = "MERGED"
    PUBLISHED = "PUBLISHED"
    RECOVERABLE = "RECOVERABLE"
    OWNER_REQUIRED = "OWNER_REQUIRED"
    EXHAUSTED = "EXHAUSTED"
    REJECTED = "REJECTED"
    DUPLICATE = "DUPLICATE"
    SUPERSEDED = "SUPERSEDED"


class EvidenceLocator(TypedDict):
    unit: str
    start: int
    end: int
    excerpt_sha256: str


class Evidence(TypedDict):
    source_id: str
    source_sha256: str
    locator: EvidenceLocator


class Attempts(TypedDict):
    extraction: int
    curation: int
    recovery: int
    revision: int
    evidence: int


class CurationProgress(TypedDict):
    pending_operation: str | None
    next_purpose: str | None
    receipt_reservation_id: str | None


class Candidate(TypedDict):
    schema_version: int
    candidate_id: str
    revision: int
    type: str
    operation_kind: str
    target: str
    source_id: str
    source_sha256: str | None
    evidence: list[Evidence]
    proposed: dict
    expected_record_digest: str | None
    dependencies: list[str]
    risk: str
    state: str
    attempts: Attempts
    provenance: dict
    curation_progress: CurationProgress


class Revision(TypedDict):
    schema_version: int
    candidate_id: str
    revision: int
    type: str
    operation_kind: str
    target: str
    source_id: str
    source_sha256: str | None
    evidence: list[Evidence]
    proposed: dict
    expected_record_digest: str | None
    dependencies: list[str]
    risk: str
    state: str
    attempts: Attempts
    provenance: dict
    curation_progress: CurationProgress


class CuratorDecision(TypedDict):
    candidate_id: str
    revision_digest: str
    verdict: str
    semantic_risk: str
    risk_reason: str
    reason: str
    revision_or_null: Revision | None
    evidence_requests: list[str]


class Disposition(StrEnum):
    READY = "READY"
    OWNER_REQUIRED = "OWNER_REQUIRED"
    REJECTED = "REJECTED"
    DUPLICATE = "DUPLICATE"
    RECOVERABLE = "RECOVERABLE"
    EXHAUSTED = "EXHAUSTED"


class Control(TypedDict):
    schema_version: int
    epoch: int
    writer_authority: str
    pipeline_mode: str


class ReceiptPointer(TypedDict):
    issue_number: int
    comment_id: int
    receipt_sha256: str


class DecisionReceipt(TypedDict):
    schema_version: int
    kind: str
    repository: str
    candidate_id: str
    revision_digest: str
    evidence_digest: str
    context_digest: str
    policy_identity: str
    verdict: str
    semantic_risk: str
    risk_reason: str
    reason: str
    revision_or_null: Revision | None
    evidence_requests: list[str]
    provider: str
    model: str
    reservation_id: str
    master_sha: str
    workflow_path: str
    workflow_blob_sha: str
    run_id: int
    run_attempt: int
    job_id: int
    control_epoch: int


class MaintenanceReceipt(TypedDict):
    schema_version: int
    kind: str
    repository: str
    candidate_id: str
    revision_digest: str
    evidence_digest: str
    context_digest: str
    policy_identity: str
    master_sha: str
    workflow_path: str
    workflow_blob_sha: str
    run_id: int
    run_attempt: int
    job_id: int
    control_epoch: int
    operation_kind: str
    observation_id: str
    fetch_status: str
    prior_decision_pointer: ReceiptPointer | None
    source_sha256: str | None
    locator_digest: str | None
    reason: str

class BatchPlan(TypedDict, total=False):
    schema_version: int
    batch_id: str
    base: str
    items: list[dict]
    expected_tree: str
    policy_identity: str


class StateAttempt(TypedDict):
    reservation_id: str
    candidate_id: str | None
    kind: str
    provider: str
    model: str
    purpose: str
    role: str | None
    reserved_at: str
    status: str
    work_id: NotRequired[str]


class CuratorBudget(TypedDict):
    day_utc: str
    month_utc: str
    daily: int
    monthly: int
    last_request: int
    blocked: list[str]
    reconciliation_required: bool


class ExtractorBudget(TypedDict):
    day_pacific: str
    usage: dict[str, int]
    last_request: int
    blocked: list[str]
    reconciliation_required: bool


class KnowledgeBudgets(TypedDict):
    curator: CuratorBudget
    extractor: ExtractorBudget


class LegacyDisposition(TypedDict):
    candidate_pr: int | None
    candidate_state: str | None
    curation_pr: int | None
    curation_state: str | None
    practice_id: str | None
    disposition: str


class MigrationReport(TypedDict):
    adopted_identities: int
    closed_unadopted: int
    imported_advisory_attempts: int
    curator_reconciliation_required: bool
    extractor_reconciliation_required: bool


class KnowledgeMigration(TypedDict):
    identity_map: dict[str, str]
    legacy_dispositions: dict[str, LegacyDisposition]
    closed_unadopted: list[str]
    source_cursors: dict[str, dict]
    legacy_attempts: list[str]
    report: MigrationReport


class KnowledgeState(TypedDict):
    schema_version: int
    candidates: dict[str, Candidate]
    attempts: dict[str, StateAttempt]
    batches: dict[str, dict]
    budgets: KnowledgeBudgets
    migration: KnowledgeMigration
    drain_obligations: NotRequired[dict[str, dict]]
    extraction_work: NotRequired[dict[str, dict]]
    extraction_progress: NotRequired[dict[str, dict]]


_TOP_LEVEL_FIELDS = frozenset(Candidate.__annotations__)
_LEGACY_TOP_LEVEL_FIELDS = _TOP_LEVEL_FIELDS - {"curation_progress"}
_EMPTY_CURATION_PROGRESS = {
    "pending_operation": None,
    "next_purpose": None,
    "receipt_reservation_id": None,
}
_EVIDENCE_FIELDS = frozenset({"source_id", "source_sha256", "locator"})
_LOCATOR_FIELDS = frozenset({"unit", "start", "end", "excerpt_sha256"})
_ATTEMPT_FIELDS = frozenset({"extraction", "curation", "recovery", "revision", "evidence"})
_PROVENANCE_FIELDS = frozenset({
    "origin", "source_snapshot", "registry_sha256", "checked_at", "model_route",
    "parent_revision_digest",
})
_UNSAFE_PAYLOAD_KEYS = frozenset({
    "path", "file", "filename", "file_path", "command", "cmd", "shell", "script", "patch", "diff",
})


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def _validate_json_value(value, *, depth=0, max_object_items=1024, max_list_items=1024,
                         max_text_chars=MAX_TEXT_CHARS):
    _require(depth <= 32, "json_depth")
    if value is None or type(value) in (bool, int):
        return
    if type(value) is float:
        _require(math.isfinite(value), "non_finite_number")
        return
    if isinstance(value, str):
        _require(len(value) <= max_text_chars, "text_size")
        _require(not any(0xD800 <= ord(char) <= 0xDFFF for char in value), "invalid_unicode")
        _require(not any(ord(char) < 32 and char not in "\n\r\t" for char in value), "control_character")
        return
    if isinstance(value, list):
        _require(len(value) <= max_list_items, "list_size")
        for item in value:
            _validate_json_value(
                item, depth=depth + 1,
                max_object_items=max_object_items, max_list_items=max_list_items,
                max_text_chars=max_text_chars,
            )
        return
    if isinstance(value, dict):
        _require(len(value) <= max_object_items, "object_size")
        for key, item in value.items():
            _require(isinstance(key, str), "object_key")
            _validate_json_value(
                key, depth=depth + 1,
                max_object_items=max_object_items, max_list_items=max_list_items,
                max_text_chars=max_text_chars,
            )
            _validate_json_value(
                item, depth=depth + 1,
                max_object_items=max_object_items, max_list_items=max_list_items,
                max_text_chars=max_text_chars,
            )
        return
    raise ValueError("unsupported_json_type")


def canonical(value, *, max_object_items=1024, max_list_items=1024,
              max_text_chars=MAX_TEXT_CHARS):
    """Return compact UTF-8 JSON with stable key order and JSON-only values."""
    _validate_json_value(
        value, max_object_items=max_object_items, max_list_items=max_list_items,
        max_text_chars=max_text_chars,
    )
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("canonical_json") from None


def _ascii_id(value, code):
    _require(isinstance(value, str) and SAFE_ID.fullmatch(value) is not None, code)


def _sha256(value, code):
    _require(isinstance(value, str) and SHA256.fullmatch(value) is not None, code)


def _validate_payload(value, *, depth=0):
    _validate_json_value(value, depth=depth)
    if isinstance(value, dict):
        for key, child in value.items():
            lowered = key.lower()
            _require(
                lowered not in _UNSAFE_PAYLOAD_KEYS
                and not any(token in lowered for token in ("path", "command", "shell", "script", "patch", "diff")),
                "unsafe_payload_key",
            )
            _validate_payload(child, depth=depth + 1)
    elif isinstance(value, list):
        for child in value:
            _validate_payload(child, depth=depth + 1)


def validate_candidate(value):
    """Validate and copy a version-1 candidate; unknown data is never passed through."""
    _require(
        isinstance(value, dict)
        and frozenset(value) in {_TOP_LEVEL_FIELDS, _LEGACY_TOP_LEVEL_FIELDS},
        "candidate_fields",
    )
    _validate_json_value(value)
    _require(type(value["schema_version"]) is int and value["schema_version"] == 1,
             "candidate_schema")
    _sha256(value["candidate_id"], "candidate_id")
    _require(type(value["revision"]) is int and value["revision"] >= 1, "candidate_revision")
    _require(isinstance(value["type"], str)
             and value["type"] in CandidateType._value2member_map_, "candidate_type")
    _require(isinstance(value["operation_kind"], str)
             and value["operation_kind"] in OperationKind._value2member_map_, "operation_kind")
    _require(isinstance(value["state"], str)
             and value["state"] in CandidateState._value2member_map_, "candidate_state")
    _require(isinstance(value["risk"], str)
             and value["risk"] in SemanticRisk._value2member_map_, "candidate_risk")
    _ascii_id(value["target"], "candidate_target")
    _ascii_id(value["source_id"], "candidate_source")

    source_hash = value["source_sha256"]
    if source_hash is None:
        _require(value["operation_kind"] == OperationKind.SUPPRESS, "missing_source_hash")
        _require(not value["evidence"], "unverified_suppression_evidence")
    else:
        _sha256(source_hash, "source_sha256")

    expected_digest = value["expected_record_digest"]
    if expected_digest is not None:
        _sha256(expected_digest, "expected_record_digest")

    _require(isinstance(value["evidence"], list) and len(value["evidence"]) <= MAX_EVIDENCE,
             "candidate_evidence")
    for evidence in value["evidence"]:
        _require(isinstance(evidence, dict) and set(evidence) == _EVIDENCE_FIELDS, "evidence_fields")
        _ascii_id(evidence["source_id"], "evidence_source")
        _sha256(evidence["source_sha256"], "evidence_source_hash")
        locator = evidence["locator"]
        _require(isinstance(locator, dict) and set(locator) == _LOCATOR_FIELDS, "evidence_locator")
        _require(isinstance(locator["unit"], str)
                 and locator["unit"] in {"unicode-codepoint", "byte", "line"}, "evidence_unit")
        _require(type(locator["start"]) is int and locator["start"] >= 0, "evidence_start")
        _require(type(locator["end"]) is int and locator["end"] > locator["start"], "evidence_end")
        _sha256(locator["excerpt_sha256"], "evidence_excerpt_hash")

    _require(isinstance(value["proposed"], dict), "candidate_proposed")
    _validate_payload(value["proposed"])
    _require(isinstance(value["dependencies"], list)
             and len(value["dependencies"]) <= MAX_DEPENDENCIES, "candidate_dependencies")
    for dependency in value["dependencies"]:
        _sha256(dependency, "candidate_dependency")
    _require(len(set(value["dependencies"])) == len(value["dependencies"]), "duplicate_dependency")

    attempts = value["attempts"]
    _require(isinstance(attempts, dict) and set(attempts) == _ATTEMPT_FIELDS, "candidate_attempts")
    for name, count in attempts.items():
        _require(type(count) is int and 0 <= count <= 4, "candidate_attempt_count")

    provenance = value["provenance"]
    _require(isinstance(provenance, dict) and set(provenance) == _PROVENANCE_FIELDS,
             "candidate_provenance")
    _ascii_id(provenance["origin"], "candidate_origin")
    snapshot = provenance["source_snapshot"]
    _require(isinstance(snapshot, dict) and set(snapshot) == {"sha256", "chunk"},
             "candidate_snapshot")
    if source_hash is None:
        _require(snapshot["sha256"] is None and value["operation_kind"] == OperationKind.SUPPRESS,
                 "candidate_snapshot_hash")
    else:
        _sha256(snapshot["sha256"], "candidate_snapshot_hash")
        _require(snapshot["sha256"] == source_hash, "candidate_snapshot_source_mismatch")
    chunk = snapshot["chunk"]
    if source_hash is None:
        _require(chunk is None and value["operation_kind"] == OperationKind.SUPPRESS,
                 "candidate_chunk")
    else:
        _require(isinstance(chunk, dict) and set(chunk) == {"start", "end"}, "candidate_chunk")
        _require(type(chunk["start"]) is int and chunk["start"] >= 0, "candidate_chunk_start")
        _require(type(chunk["end"]) is int and chunk["end"] > chunk["start"], "candidate_chunk_end")
    _sha256(provenance["registry_sha256"], "candidate_registry_hash")
    _require(isinstance(provenance["checked_at"], str)
             and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", provenance["checked_at"]) is not None,
             "candidate_checked_at")
    route = provenance["model_route"]
    _require(isinstance(route, dict) and set(route) == {"provider", "model"}, "candidate_model_route")
    _ascii_id(route["provider"], "candidate_provider")
    _require(isinstance(route["model"], str) and 1 <= len(route["model"]) <= 256,
             "candidate_model")
    _require(not any(ord(char) < 32 for char in route["model"]), "candidate_model")
    parent_digest = provenance["parent_revision_digest"]
    if parent_digest is not None:
        _sha256(parent_digest, "parent_revision_digest")
    for item in value["evidence"]:
        if item["source_id"] == value["source_id"] and source_hash is not None:
            _require(item["source_sha256"] == source_hash, "evidence_source_mismatch")

    result = deepcopy(value)
    progress = result.get("curation_progress", _EMPTY_CURATION_PROGRESS)
    _require(
        isinstance(progress, dict)
        and set(progress) == {
            "pending_operation", "next_purpose", "receipt_reservation_id",
        },
        "candidate_curation_progress",
    )
    _require(
        progress["pending_operation"] in (None, "REVISE", "NEED_EVIDENCE")
        and progress["next_purpose"] in (None, "confirmation", "evidence")
        and (
            progress["receipt_reservation_id"] is None
            or isinstance(progress["receipt_reservation_id"], str)
            and SHA256.fullmatch(progress["receipt_reservation_id"]) is not None
        ),
        "candidate_curation_progress",
    )
    if progress["pending_operation"] is None:
        _require(
            progress["receipt_reservation_id"] is None,
            "candidate_curation_progress",
        )
    else:
        expected_purpose = (
            "confirmation" if progress["pending_operation"] == "REVISE" else "evidence"
        )
        _require(
            progress["next_purpose"] == expected_purpose
            and progress["receipt_reservation_id"] is not None,
            "candidate_curation_progress",
        )
    result["curation_progress"] = deepcopy(progress)
    _require(len(canonical(result)) <= MAX_CANDIDATE_BYTES, "candidate_size")
    return result


def revision_digest(candidate):
    """Hash immutable candidate content; lifecycle state and counters are deliberately excluded."""
    value = validate_candidate(candidate)
    content = {
        key: value[key]
        for key in (
            "candidate_id", "revision", "type", "operation_kind", "target", "source_id",
            "source_sha256", "evidence", "proposed", "expected_record_digest", "dependencies",
            "risk", "provenance",
        )
    }
    return hashlib.sha256(canonical(content)).hexdigest()
