"""Durable, bounded state and authenticated receipts for the offline knowledge pipeline.

The Git adapter is deliberately data-only. It never creates or initializes a
branch; callers must supply an existing ref and an API adapter.
"""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Protocol
from zoneinfo import ZoneInfo

import advisory
import maintenance
from knowledge_types import (
    DecisionReceipt,
    KnowledgeState,
    MaintenanceReceipt,
    ReceiptPointer,
    SemanticRisk,
    canonical,
    revision_digest,
    validate_candidate,
)


SCHEMA_VERSION = 1
STATE_REF = "refs/heads/knowledge-state/v1"
MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_RECORD_BYTES = 64 * 1024
MAX_STATE_ITEMS = 5000
# Operating limits are per invocation; these independent structural ceilings
# bound durable counters even after an Owner lowers the configured limit.
DEFAULT_CURATOR_QUOTA = (10, 300)
MAX_CURATOR_DAILY = 30
MAX_CURATOR_MONTHLY = 300
MAX_DRAIN_OBLIGATIONS = 128
MAX_RECEIPT_BYTES = 64 * 1024
MAX_RECEIPT_LOOKUP = 100
MAX_RECEIPT_LOOKUP_PAGES = 100
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

RECEIPT_MARKER = "<!-- agent-compass-knowledge-receipt-v1\n"
DECISION_STEP = "Curate and attest decision"
MAINTENANCE_STEP = "Maintain and attest evidence"
DECISION_FIELDS = frozenset({
    "schema_version", "kind", "repository", "candidate_id", "revision_digest",
    "evidence_digest", "context_digest", "policy_identity", "verdict",
    "semantic_risk", "risk_reason", "reason", "revision_or_null",
    "evidence_requests", "provider", "model", "reservation_id", "master_sha",
    "workflow_path", "workflow_blob_sha", "run_id", "run_attempt", "job_id",
    "control_epoch",
})
MAINTENANCE_FIELDS = frozenset({
    "schema_version", "kind", "repository", "candidate_id", "revision_digest",
    "evidence_digest", "context_digest", "policy_identity", "master_sha",
    "workflow_path", "workflow_blob_sha", "run_id", "run_attempt", "job_id",
    "control_epoch", "operation_kind", "observation_id", "fetch_status",
    "prior_decision_pointer", "source_sha256", "locator_digest", "reason",
})
CURATOR_PURPOSES = frozenset({
    "initial", "technical", "evidence", "revision", "confirmation",
    "recovery", "legacy_import",
})
MAINTENANCE_KINDS = frozenset({"SUPPRESS", "REFRESH", "RESTORE"})
MAINTENANCE_FETCH_STATUSES = frozenset({
    "VERIFIED_UNCHANGED", "VERIFIED_CHANGED", "VERIFIED_WITHDRAWN",
    "UNAVAILABLE", "INCOMPLETE", "SUPPRESSED", "STALE", "WITHDRAWN",
    "ACTIVE", "UNVERIFIED",
})


def _require(condition, code):
    if not condition:
        raise ValueError(code)


PUBLICATION_APPROVAL_FIELDS = frozenset({
    "schema_version", "repository", "operation", "batch_id",
    "batch_identity_sha256", "merge_sha", "state_head", "master_sha",
    "control_epoch", "dispatch_attempt", "expected_manifest_sha256",
    "pages_workflow_id", "pages_run_id", "pages_run_attempt",
    "health_workflow_id", "health_run_id", "health_run_attempt",
    "artifact_id", "artifact_archive_sha256", "manifest_sha256",
    "build_date", "model_variables",
})


def publication_approval_digest(payload):
    """Hash one closed, deterministic Owner approval identity."""
    _require(
        isinstance(payload, dict)
        and set(payload) == PUBLICATION_APPROVAL_FIELDS
        and type(payload.get("schema_version")) is int
        and payload["schema_version"] == 1
        and payload.get("repository") == "yohi/agent-compass"
        and payload.get("operation") == "reconcile-publication",
        "publication_approval_shape",
    )
    for field in (
        "batch_id", "batch_identity_sha256", "expected_manifest_sha256",
        "artifact_archive_sha256", "manifest_sha256",
    ):
        _require(
            isinstance(payload.get(field), str)
            and SHA256_RE.fullmatch(payload[field]) is not None,
            "publication_approval_digest",
        )
    for field in ("merge_sha", "state_head", "master_sha"):
        _require(
            isinstance(payload.get(field), str)
            and GIT_SHA_RE.fullmatch(payload[field]) is not None,
            "publication_approval_sha",
        )
    for field in (
        "control_epoch", "dispatch_attempt", "pages_workflow_id",
        "pages_run_id", "pages_run_attempt", "health_workflow_id",
        "health_run_id", "health_run_attempt", "artifact_id",
    ):
        _require(
            type(payload.get(field)) is int and payload[field] > 0,
            "publication_approval_id",
        )
    try:
        _valid_day(payload.get("build_date"), "publication_approval_date")
    except (TypeError, ValueError):
        raise ValueError("publication_approval_date") from None
    variables = payload.get("model_variables")
    _require(
        isinstance(variables, dict)
        and set(variables) == {
            "expected_sha256", "published_sha256",
            "difference_paths", "values_sha256",
        }
        and all(
            isinstance(variables.get(field), str)
            and SHA256_RE.fullmatch(variables[field]) is not None
            for field in ("expected_sha256", "published_sha256", "values_sha256")
        )
        and variables.get("difference_paths")
        == ["api/v1/model-variables.json"],
        "publication_approval_model_variables",
    )
    return hashlib.sha256(
        b"agent-compass-owner-publication-recovery-v1\n" + canonical(payload),
    ).hexdigest()


def validate_curator_quota(limits):
    """Validate immutable (daily, monthly) limits independently of state."""
    _require(type(limits) is tuple and len(limits) == 2, "curator_quota")
    daily, monthly = limits
    _require(type(daily) is int and type(monthly) is int
             and 1 <= daily <= MAX_CURATOR_DAILY
             and daily <= monthly <= MAX_CURATOR_MONTHLY, "curator_quota")
    return limits


def curator_quota_from_environment(env):
    """Resolve the trusted job environment once; unset Actions vars are empty."""
    values = []
    for name, default in zip(
        ("KNOWLEDGE_CURATOR_DAILY_LIMIT", "KNOWLEDGE_CURATOR_MONTHLY_LIMIT"),
        DEFAULT_CURATOR_QUOTA,
    ):
        raw = env.get(name, "")
        if raw == "":
            values.append(default)
        else:
            _require(isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,2}", raw),
                     "curator_quota")
            values.append(int(raw))
    return validate_curator_quota(tuple(values))


def _sha256(value, code):
    _require(isinstance(value, str) and SHA256_RE.fullmatch(value) is not None, code)


def _git_sha(value, code):
    _require(isinstance(value, str) and GIT_SHA_RE.fullmatch(value) is not None, code)


def _canonical_bytes(value, *, max_object_items=1024, max_list_items=1024):
    return canonical(
        value, max_object_items=max_object_items, max_list_items=max_list_items,
    )


def _record_size(value, code="state_record_size"):
    size = len(_canonical_bytes(value))
    _require(size <= MAX_RECORD_BYTES, code)
    return size


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _decode_json(body, code="state_json", *, max_object_items=1024, max_list_items=1024):
    _require(isinstance(body, (bytes, bytearray)), code)
    try:
        text = bytes(body).decode("utf-8", errors="strict")
        value = json.loads(text, object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise ValueError(code) from None
    _require(isinstance(value, dict), code)
    _require(
        _canonical_bytes(
            value, max_object_items=max_object_items, max_list_items=max_list_items,
        ) == bytes(body),
        "noncanonical_json",
    )
    return value


def _empty_budgets():
    return {
        "curator": {
            "day_utc": "",
            "month_utc": "",
            "daily": 0,
            "monthly": 0,
            "last_request": 0,
            "blocked": [],
            "reconciliation_required": False,
        },
        "extractor": {
            "day_pacific": "",
            "usage": {},
            "last_request": 0,
            "blocked": [],
            "reconciliation_required": False,
        },
    }


def empty_state() -> KnowledgeState:
    """Return a fresh schema-v1 state with empty budgets and no candidate data."""
    return {
        "schema_version": SCHEMA_VERSION,
        "candidates": {},
        "attempts": {},
        "batches": {},
        "budgets": _empty_budgets(),
        "migration": {
            "identity_map": {},
            "legacy_dispositions": {},
            "closed_unadopted": [],
            "source_cursors": {},
            "legacy_attempts": [],
            "report": {
                "adopted_identities": 0,
                "closed_unadopted": 0,
                "imported_advisory_attempts": 0,
                "curator_reconciliation_required": False,
                "extractor_reconciliation_required": False,
            },
        },
        "drain_obligations": {},
    }


def _valid_day(value, code, *, allow_empty=False):
    if allow_empty and value == "":
        return
    _require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), code)
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(code) from None


def _validate_budget(state):
    _require(isinstance(state["budgets"], dict)
             and set(state["budgets"]) == {"curator", "extractor"}, "state_budgets")
    curator = state["budgets"]["curator"]
    curator_fields = {
        "day_utc", "month_utc", "daily", "monthly", "last_request", "blocked",
        "reconciliation_required",
    }
    _require(isinstance(curator, dict) and set(curator) == curator_fields, "curator_budget_shape")
    _valid_day(curator["day_utc"], "curator_day", allow_empty=True)
    _require(curator["month_utc"] == "" or
             isinstance(curator["month_utc"], str)
             and re.fullmatch(r"\d{4}-\d{2}", curator["month_utc"]) is not None,
             "curator_month")
    _require(curator["day_utc"] == "" or curator["month_utc"] == curator["day_utc"][:7],
             "curator_day_month")
    _require(type(curator["daily"]) is int and 0 <= curator["daily"] <= MAX_CURATOR_DAILY
             and type(curator["monthly"]) is int and 0 <= curator["monthly"] <= MAX_CURATOR_MONTHLY
             and curator["daily"] <= curator["monthly"], "curator_counters")
    _require(type(curator["last_request"]) is int and curator["last_request"] >= 0,
             "curator_last_request")
    _validate_blocked(curator["blocked"], "curator_blocked")
    _require(type(curator["reconciliation_required"]) is bool, "curator_reconciliation_flag")
    _require(curator["day_utc"] or not curator["daily"] and not curator["monthly"]
             or curator["reconciliation_required"], "curator_missing_day")
    _require(curator["month_utc"] or not curator["monthly"]
             or curator["reconciliation_required"], "curator_missing_month")

    extractor = state["budgets"]["extractor"]
    extractor_fields = {
        "day_pacific", "usage", "last_request", "blocked", "reconciliation_required",
    }
    _require(isinstance(extractor, dict) and set(extractor) == extractor_fields,
             "extractor_budget_shape")
    _valid_day(extractor["day_pacific"], "extractor_day", allow_empty=True)
    _require(type(extractor["last_request"]) is int and extractor["last_request"] >= 0,
             "extractor_last_request")
    usage = extractor["usage"]
    _require(isinstance(usage, dict) and len(usage) <= len(maintenance.CAPS),
             "extractor_usage_shape")
    for model, count in usage.items():
        _require(maintenance.valid_model(model)
                 and type(count) is int and 0 <= count <= maintenance.model_cap(model),
                 "extractor_usage_count")
    _require(sum(usage.values()) <= sum(maintenance.CAPS.values()), "extractor_daily_total")
    _validate_blocked(extractor["blocked"], "extractor_blocked", extractor=True)
    _require(type(extractor["reconciliation_required"]) is bool, "extractor_reconciliation_flag")
    _require(extractor["day_pacific"] or not extractor["usage"]
             or extractor["reconciliation_required"], "extractor_missing_day")


def _validate_operational_budget(row):
    """Optional, separate free-only operational budget; old state stays readable."""
    _require(isinstance(row, dict) and set(row) == {
        "day_utc", "daily", "monthly", "run_id", "master_sha", "epoch", "status",
    }, "operational_budget_shape")
    _valid_day(row["day_utc"], "operational_budget_day")
    _require(type(row["daily"]) is int and row["daily"] == 1
             and type(row["monthly"]) is int and 1 <= row["monthly"] <= 10
             and type(row["run_id"]) is int and row["run_id"] > 0
             and type(row["epoch"]) is int and row["epoch"] > 0
             and isinstance(row["status"], str) and row["status"] in {"RESERVED", "FINISHED", "CHARGED_UNKNOWN"},
             "operational_budget_values")
    _git_sha(row["master_sha"], "operational_budget_master")


OPERATIONAL_TERMINAL_CONCLUSIONS = frozenset({
    "success", "failure", "cancelled", "timed_out", "action_required",
    "neutral", "skipped", "stale", "startup_failure",
})


def operational_reservation_id(row):
    """Bind the entire charged reservation to this repository and purpose."""
    _validate_operational_budget(row)
    _require(row["status"] == "RESERVED", "operational_reservation_status")
    return hashlib.sha256(canonical({
        "schema_version": 1, "kind": "operational_advice",
        "repository": "yohi/agent-compass", "reservation": row,
    })).hexdigest()


def _validate_operational_reconciliations(state):
    history = state.get("operational_reconciliations", {})
    _require(isinstance(history, dict) and len(history) <= MAX_STATE_ITEMS,
             "operational_reconciliation_history")
    for ident, record in history.items():
        _require(isinstance(record, dict) and set(record) == {
            "reservation", "outcome", "approval_run_id", "approval_run_attempt",
            "owner_id", "stop_master_sha", "stop_epoch", "target_run_attempt",
            "target_conclusion",
        }, "operational_reconciliation_shape")
        _require(ident == operational_reservation_id(record["reservation"])
                 and record["outcome"] == "CHARGED_UNKNOWN",
                 "operational_reconciliation_identity")
        for field in ("approval_run_id", "approval_run_attempt", "owner_id",
                      "stop_epoch", "target_run_attempt"):
            _require(type(record[field]) is int and record[field] > 0,
                     "operational_reconciliation_integer")
        _git_sha(record["stop_master_sha"], "operational_reconciliation_master")
        _require(record["stop_epoch"] > record["reservation"]["epoch"]
                 and record["approval_run_id"] != record["reservation"]["run_id"]
                 and isinstance(record["target_conclusion"], str)
                 and record["target_conclusion"] in OPERATIONAL_TERMINAL_CONCLUSIONS,
                 "operational_reconciliation_proof")
        _record_size(record)
    row = state.get("operational_budget")
    if history:
        _require(isinstance(row, dict), "operational_reconciliation_budget_missing")
        seen_runs, seen_days = set(), set()
        for record in history.values():
            prior = record["reservation"]
            _require(prior["run_id"] not in seen_runs and prior["day_utc"] not in seen_days,
                     "operational_reconciliation_duplicate")
            seen_runs.add(prior["run_id"])
            seen_days.add(prior["day_utc"])
            _require(
                (prior["run_id"] < row["run_id"] and prior["day_utc"] < row["day_utc"])
                or (row["status"] == "CHARGED_UNKNOWN"
                    and prior == {**row, "status": "RESERVED"}),
                "operational_reconciliation_order",
            )
    if isinstance(row, dict) and row.get("status") == "CHARGED_UNKNOWN":
        original = {**row, "status": "RESERVED"}
        _require(operational_reservation_id(original) in history,
                 "operational_reconciliation_missing")


def reserve_operational_advice(state, runtime, now):
    """Charge one request before sending; never refund or replay an uncertain request."""
    validate_state(state)
    instant = _utc_datetime(now)
    day = instant.date().isoformat()
    old = state.get("operational_budget")
    run_id = runtime.get("run_id")
    _require(type(run_id) is int and run_id > 0, "operational_run_id")
    if old is not None:
        if old["status"] == "RESERVED":
            return "RECONCILIATION_REQUIRED"
        if run_id <= old["run_id"] or day <= old["day_utc"]:
            return "WAIT_QUOTA"
        monthly = old["monthly"] if day[:7] == old["day_utc"][:7] else 0
        if monthly >= 10:
            return "WAIT_QUOTA"
    else:
        monthly = 0
    row = {
        "day_utc": day, "daily": 1, "monthly": monthly + 1, "run_id": run_id,
        "master_sha": runtime["master_sha"], "epoch": runtime["control_epoch"],
        "status": "RESERVED",
    }
    _validate_operational_budget(row)
    state["operational_budget"] = row
    return "RESERVED"


def _validate_blocked(value, code, *, extractor=False):
    _require(isinstance(value, list) and len(value) <= 71
             and all(isinstance(item, str) for item in value)
             and len(value) == len(set(value)), code)
    if extractor:
        _require(all(item == "all" or maintenance.valid_model(item) for item in value), code)
    else:
        _require(all(
            item == "all" or item in advisory.ENDPOINTS
            or any(advisory.valid_model(provider, item) for provider in advisory.ENDPOINTS)
            for item in value
        ), code)


def _validate_attempts(attempts, candidates, work):
    _require(isinstance(attempts, dict) and len(attempts) <= MAX_STATE_ITEMS,
             "state_attempts")
    fields = {
        "reservation_id", "candidate_id", "kind", "provider", "model", "purpose",
        "role", "reserved_at", "status",
    }
    for ident, row in attempts.items():
        _sha256(ident, "attempt_id")
        _require(isinstance(row, dict) and set(row) in (fields, fields | {"work_id"}),
                 "attempt_shape")
        _require(row["reservation_id"] == ident, "attempt_id_mismatch")
        candidate_id = row["candidate_id"]
        _require(candidate_id is None or isinstance(candidate_id, str)
                 and candidate_id in candidates, "attempt_candidate")
        _require(isinstance(row["kind"], str) and row["kind"] in {"curator", "extractor"},
                 "attempt_kind")
        if "work_id" in row:
            _sha256(row["work_id"], "attempt_work_id")
            _require(row["kind"] == "extractor" and candidate_id is None
                     and row["work_id"] in work
                     and row["role"] == work[row["work_id"]]["stage"],
                     "attempt_work")
        _require(isinstance(row["provider"], str) and 0 < len(row["provider"]) <= 96
                 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", row["provider"]),
                 "attempt_provider")
        _require(isinstance(row["model"], str) and 0 < len(row["model"]) <= 256
                 and not any(ord(char) < 32 for char in row["model"]), "attempt_model")
        _require(isinstance(row["purpose"], str)
                 and (row["purpose"] in CURATOR_PURPOSES or SAFE_ID_RE.fullmatch(row["purpose"])),
                 "attempt_purpose")
        _require(row["role"] is None or isinstance(row["role"], str)
                 and row["role"] in {"classify", "analyze", "complex", "alternate"},
                 "attempt_role")
        _require(isinstance(row["reserved_at"], str)
                 and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z",
                                  row["reserved_at"]), "attempt_time")
        _require(isinstance(row["status"], str)
                 and row["status"] in {"RESERVED", "CONSUMED", "FINISHED", "LEGACY_IMPORTED"},
                 "attempt_status")
        _require(row["status"] != "FINISHED" or "work_id" in row, "attempt_finished_kind")
        _record_size(row)


def _validate_drain_obligations(obligations):
    _require(isinstance(obligations, dict)
             and len(obligations) <= MAX_DRAIN_OBLIGATIONS,
             "state_drain_obligations")
    for run_key, obligation in obligations.items():
        _require(isinstance(run_key, str)
                 and re.fullmatch(r"[1-9][0-9]*", run_key) is not None
                 and isinstance(obligation, dict)
                 and set(obligation) == {"run_id", "workflow_id"}
                 and type(obligation["run_id"]) is int and obligation["run_id"] > 0
                 and type(obligation["workflow_id"]) is int
                 and obligation["workflow_id"] > 0
                 and str(obligation["run_id"]) == run_key,
                 "state_drain_obligation")


def retirement_approval_text(batch, master_sha):
    """Exact, single-purpose Owner comment; never execute free-form PR text."""
    _require(isinstance(batch, dict), "retirement_approval_batch")
    _sha256(batch.get("batch_id"), "retirement_approval_batch")
    for field in ("base", "head"):
        _git_sha(batch.get(field), "retirement_approval_identity")
    _git_sha(master_sha, "retirement_approval_master")
    _require(master_sha != batch["base"], "retirement_approval_stale")
    for field in ("pr_number", "control_epoch"):
        _require(type(batch.get(field)) is int and batch[field] > 0,
                 "retirement_approval_identity")
    payload = {
        "schema_version": 1, "kind": "RETIRE_STALE_MAINTENANCE_BATCH",
        "batch_id": batch["batch_id"], "base": batch["base"],
        "head": batch["head"], "pr_number": batch["pr_number"],
        "control_epoch": batch["control_epoch"], "master_sha": master_sha,
    }
    return "KNOWLEDGE_RETIREMENT_APPROVAL " + _canonical_bytes(payload).decode("utf-8")


def semantic_recovery_approval_text(batch, master_sha):
    """Exact Owner approval for retiring a stale semantic batch."""
    _require(isinstance(batch, dict), "semantic_recovery_approval_batch")
    _sha256(batch.get("batch_id"), "semantic_recovery_approval_batch")
    for field in ("base", "head"):
        _git_sha(batch.get(field), "semantic_recovery_approval_identity")
    _git_sha(master_sha, "semantic_recovery_approval_master")
    _require(master_sha != batch["base"], "semantic_recovery_approval_stale")
    for field in ("pr_number", "control_epoch"):
        _require(type(batch.get(field)) is int and batch[field] > 0,
                 "semantic_recovery_approval_identity")
    payload = {
        "schema_version": 1, "kind": "RETIRE_STALE_SEMANTIC_BATCH",
        "batch_id": batch["batch_id"], "base": batch["base"],
        "head": batch["head"], "pr_number": batch["pr_number"],
        "control_epoch": batch["control_epoch"], "master_sha": master_sha,
    }
    return (
        "KNOWLEDGE_SEMANTIC_RECOVERY_APPROVAL "
        + _canonical_bytes(payload).decode("utf-8")
    )


def validate_state(state: dict) -> KnowledgeState:
    """Validate the complete canonical state and all bounded per-record maps."""
    root_fields = {
        "schema_version", "candidates", "attempts", "batches", "budgets", "migration",
    }
    optional_fields = {"drain_obligations", "extraction_work", "extraction_progress",
                       "operational_budget", "operational_reconciliations"}
    _require(isinstance(state, dict) and root_fields <= set(state)
             and set(state) <= root_fields | optional_fields, "state_shape")
    _require(type(state["schema_version"]) is int and state["schema_version"] == SCHEMA_VERSION,
             "state_schema")
    try:
        encoded = _canonical_bytes(
            state, max_object_items=MAX_STATE_ITEMS, max_list_items=MAX_STATE_ITEMS,
        )
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("state_json") from None
    _require(len(encoded) <= MAX_STATE_BYTES, "state_size")

    candidates = state["candidates"]
    _require(isinstance(candidates, dict) and len(candidates) <= MAX_STATE_ITEMS,
             "state_candidates")
    for ident, value in candidates.items():
        _sha256(ident, "state_candidate_id")
        candidate = validate_candidate(value)
        _require(candidate["candidate_id"] == ident, "state_candidate_key")
        _record_size(candidate, "candidate_record_size")

    work = state.get("extraction_work", {})
    _require(isinstance(work, dict) and len(work) <= MAX_STATE_ITEMS, "extraction_work")
    for ident, row in work.items():
        work_fields = {
            "source_id", "source_sha256", "chunk_start", "chunk_end", "stage", "attempts",
        }
        _require(isinstance(row, dict) and set(row) in (
            work_fields, work_fields | {"disposition", "completed_reservation"},
        ), "extraction_work_shape")
        _require(ident == extraction_work_identity(
            row["source_id"], row["source_sha256"], row["chunk_start"],
            row["chunk_end"], row["stage"]), "extraction_work_identity")
        _require(type(row["attempts"]) is int and 0 <= row["attempts"] <= 4,
                 "extraction_work_attempts")
        _record_size(row)
    _validate_attempts(state["attempts"], candidates, work)
    work_counts = {ident: 0 for ident in work}
    for attempt in state["attempts"].values():
        if "work_id" in attempt:
            work_counts[attempt["work_id"]] += 1
    for ident, row in work.items():
        _require(row["attempts"] == work_counts[ident], "extraction_work_attempt_count")
        if "disposition" in row:
            _sha256(row["completed_reservation"], "extraction_work_reservation")
            reservation = state["attempts"].get(row["completed_reservation"])
            _require(isinstance(row["disposition"], str)
                     and row["disposition"] in {"NO_ACTION", "NO_PROPOSAL", "CANDIDATES"}
                     and isinstance(reservation, dict) and reservation.get("work_id") == ident
                     and reservation.get("status") == "FINISHED", "extraction_work_disposition")
    progress = state.get("extraction_progress", {})
    _require(isinstance(progress, dict) and len(progress) <= MAX_STATE_ITEMS,
             "extraction_progress")
    for source_id, row in progress.items():
        _require(isinstance(source_id, str) and SAFE_ID_RE.fullmatch(source_id)
                 and isinstance(row, dict) and set(row) == {
                     "source_sha256", "cursor", "stage", "status",
                     "work_id", "reservation_id", "next_cursor", "failure", "completed", "history",
                 }, "extraction_progress_shape")
        _sha256(row["source_sha256"], "extraction_progress_hash")
        history = row["history"]
        _require(isinstance(history, list) and len(history) <= 32, "extraction_progress_history")
        for prior in history:
            _require(isinstance(prior, dict) and set(prior) == {
                "source_sha256", "cursor", "stage", "status", "work_id",
                "reservation_id", "next_cursor", "failure", "completed",
            } and type(prior["cursor"]) is int and prior["cursor"] >= 0
                and isinstance(prior["status"], str)
                and prior["status"] in {"PENDING", "COMPLETE"}
                and isinstance(prior["stage"], str)
                and prior["stage"] in {"classify", "analyze", "complex", "alternate", "done"},
                "extraction_progress_history_record")
            _sha256(prior["source_sha256"], "extraction_progress_history_hash")
            for field in ("work_id", "reservation_id"):
                if prior[field] is not None:
                    _sha256(prior[field], "extraction_progress_history_reference")
            _require(prior["next_cursor"] is None or type(prior["next_cursor"]) is int
                     and prior["next_cursor"] > prior["cursor"], "extraction_progress_history_next")
            prior_failure = prior["failure"]
            if prior_failure is not None:
                _require(isinstance(prior_failure, dict) and set(prior_failure) == {
                    "code", "day", "time", "stage", "count", "reservation_id",
                } and isinstance(prior_failure["code"], str)
                    and prior_failure["code"] in {"http_401", "http_403", "http_404",
                                                 "http_429", "http_503", "schema", "network", "other"}
                    and isinstance(prior_failure["stage"], str)
                    and prior_failure["stage"] in {"classify", "analyze", "complex", "alternate"}
                    and type(prior_failure["time"]) is int and prior_failure["time"] >= 0
                    and type(prior_failure["count"]) is int and 1 <= prior_failure["count"] <= 2,
                    "extraction_progress_history_failure")
                _valid_day(prior_failure["day"], "extraction_progress_history_day")
                _sha256(prior_failure["reservation_id"], "extraction_progress_history_reservation")
            prior_completed = prior["completed"]
            if prior_completed is not None:
                _require(isinstance(prior_completed, dict) and set(prior_completed) == {
                    "work_id", "reservation_id", "disposition", "chunk_end",
                } and isinstance(prior_completed["disposition"], str)
                    and prior_completed["disposition"] in {"NO_ACTION", "NO_PROPOSAL", "CANDIDATES"}
                    and type(prior_completed["chunk_end"]) is int
                    and 0 < prior_completed["chunk_end"] <= prior["cursor"],
                    "extraction_progress_history_completed")
                _sha256(prior_completed["work_id"], "extraction_progress_history_work")
                _sha256(prior_completed["reservation_id"], "extraction_progress_history_reservation")
            _record_size(prior, "extraction_progress_history_size")
        _require(type(row["cursor"]) is int and row["cursor"] >= 0
                 and isinstance(row["stage"], str)
                 and row["stage"] in {"classify", "analyze", "complex", "alternate", "done"}
                 and isinstance(row["status"], str)
                 and row["status"] in {"PENDING", "COMPLETE"}, "extraction_progress_value")
        failure = row["failure"]
        if failure is not None:
            _require(isinstance(failure, dict) and set(failure) == {
                         "code", "day", "time", "stage", "count", "reservation_id",
                     }
                      and isinstance(failure["code"], str)
                      and failure["code"] in {"http_401", "http_403", "http_404", "http_429",
                                              "http_503", "schema", "network", "other"}
                      and isinstance(failure["stage"], str)
                      and failure["stage"] in {"classify", "analyze", "complex", "alternate"}
                     and type(failure["time"]) is int and failure["time"] >= 0
                     and type(failure["count"]) is int and 1 <= failure["count"] <= 2,
                     "extraction_progress_failure")
            _valid_day(failure["day"], "extraction_progress_failure_day")
            _sha256(failure["reservation_id"], "extraction_progress_failure_reservation")
            _require(failure["reservation_id"] in state["attempts"], "extraction_progress_failure_reservation")
        _require(row["next_cursor"] is None or type(row["next_cursor"]) is int
                 and row["next_cursor"] > row["cursor"], "extraction_progress_next")
        for field in ("work_id", "reservation_id"):
            if row[field] is not None:
                _sha256(row[field], "extraction_progress_reference")
        if row["work_id"] is not None:
            _require(row["work_id"] in work and work[row["work_id"]]["source_id"] == source_id
                     and work[row["work_id"]]["source_sha256"] == row["source_sha256"]
                     and work[row["work_id"]]["chunk_start"] == row["cursor"]
                     and work[row["work_id"]]["chunk_end"] == row["next_cursor"]
                     and work[row["work_id"]]["stage"] == row["stage"]
                     and row["reservation_id"] is not None and row["status"] == "PENDING",
                     "extraction_progress_work")
        else:
            _require(row["reservation_id"] is None and row["next_cursor"] is None,
                     "extraction_progress_work")
        if row["reservation_id"] is not None:
            attempt = state["attempts"].get(row["reservation_id"])
            _require(isinstance(attempt, dict) and attempt.get("work_id") == row["work_id"],
                     "extraction_progress_reservation")
        completed = row["completed"]
        _require((row["status"] == "COMPLETE") == (row["stage"] == "done")
                 and (row["status"] != "COMPLETE" or completed is not None),
                 "extraction_progress_disposition")
        if completed is not None:
            _require(isinstance(completed, dict) and set(completed) == {
                "work_id", "reservation_id", "disposition", "chunk_end",
            }, "extraction_progress_completed_shape")
            _sha256(completed["work_id"], "extraction_progress_completed_work")
            _sha256(completed["reservation_id"], "extraction_progress_completed_reservation")
            _require(isinstance(completed["disposition"], str)
                and completed["disposition"] in {"NO_ACTION", "NO_PROPOSAL", "CANDIDATES"}
                and type(completed["chunk_end"]) is int
                and completed["work_id"] in work
                and completed["reservation_id"] in state["attempts"]
                and state["attempts"][completed["reservation_id"]].get("work_id") == completed["work_id"]
                and state["attempts"][completed["reservation_id"]]["status"] == "FINISHED"
                and work[completed["work_id"]]["source_id"] == source_id
                and work[completed["work_id"]]["source_sha256"] == row["source_sha256"]
                and completed["chunk_end"] == work[completed["work_id"]]["chunk_end"]
                and completed["chunk_end"] <= row["cursor"], "extraction_progress_completed")
    batches = state["batches"]
    _require(isinstance(batches, dict) and len(batches) <= MAX_STATE_ITEMS, "state_batches")
    for ident, value in batches.items():
        _sha256(ident, "batch_id")
        _require(isinstance(value, dict), "batch_record")
        if value.get("status") == "RETIRED" or "retirement" in value:
            marker = value.get("retirement")
            _require(value.get("status") == "RETIRED"
                     and value.get("batch_id") == ident
                     and isinstance(marker, dict)
                      and (
                          (set(marker) == {"master_sha", "pr_number", "head", "reason"}
                           and marker.get("reason") == "owner_closed_unmerged_branch_deleted")
                         or (set(marker) == {
                             "master_sha", "pr_number", "head", "reason",
                             "approval_comment_id", "approval_sha256",
                         } and marker.get("reason") == "owner_comment_closed_unmerged_branch_deleted"
                            and type(marker.get("approval_comment_id")) is int
                            and marker["approval_comment_id"] > 0
                             and marker.get("approval_sha256") == hashlib.sha256(
                                 retirement_approval_text(value, marker["master_sha"]).encode("utf-8"),
                             ).hexdigest())
                          or (set(marker) == {
                              "master_sha", "pr_number", "head", "reason",
                              "approval_comment_id", "approval_sha256",
                              "retired_reservations",
                          } and marker.get("reason")
                             == "owner_comment_closed_unmerged_semantic_branch_deleted"
                             and type(marker.get("approval_comment_id")) is int
                             and marker["approval_comment_id"] > 0
                             and marker.get("approval_sha256") == hashlib.sha256(
                                 semantic_recovery_approval_text(
                                     value, marker["master_sha"],
                                 ).encode("utf-8"),
                             ).hexdigest()
                             and isinstance(marker.get("retired_reservations"), dict))
                      )
                     and type(marker.get("pr_number")) is int
                     and marker["pr_number"] > 0
                     and marker["pr_number"] == value.get("pr_number")
                     and marker["head"] == value.get("head")
                     and marker["master_sha"] != value.get("base")
                     and not any(field in value for field in (
                         "merge_sha", "publication_manifest_sha256", "publication_dispatch",
                      )), "batch_retirement_shape")
            _git_sha(marker["master_sha"], "batch_retirement_master")
            _git_sha(marker["head"], "batch_retirement_head")
            _git_sha(value.get("base"), "batch_retirement_base")
            if marker.get("reason") \
                    == "owner_comment_closed_unmerged_semantic_branch_deleted":
                items = value.get("items", [])
                _require(isinstance(items, list), "batch_semantic_retirement_items")
                for item in items:
                    if isinstance(item, dict) and item.get("decision_kind") == "CURATOR":
                        _require(
                            isinstance(item.get("candidate_id"), str),
                            "batch_semantic_retirement_candidate_id",
                        )
                semantic_candidate_ids = {
                    item.get("candidate_id")
                    for item in items
                    if isinstance(item, dict) and item.get("decision_kind") == "CURATOR"
                }
                retired_reservations = marker["retired_reservations"]
                _require(
                    semantic_candidate_ids
                    and len(semantic_candidate_ids) == len(items)
                    and set(retired_reservations) == semantic_candidate_ids,
                    "batch_semantic_retirement_candidates",
                )
                seen_reservations = set()
                for candidate_id, reservation_ids in retired_reservations.items():
                    _sha256(candidate_id, "batch_semantic_retirement_candidate")
                    _require(
                        isinstance(reservation_ids, list) and reservation_ids,
                        "batch_semantic_retirement_reservations",
                    )
                    for reservation_id in reservation_ids:
                        _sha256(reservation_id, "batch_semantic_retirement_reservation")
                        _require(
                            reservation_id not in seen_reservations
                            and reservation_id in state["attempts"]
                            and state["attempts"][reservation_id].get("kind") == "curator"
                            and state["attempts"][reservation_id].get("candidate_id")
                            == candidate_id
                            and state["attempts"][reservation_id].get("status") == "CONSUMED",
                            "batch_semantic_retirement_reservation_binding",
                        )
                        seen_reservations.add(reservation_id)
        if "publication_manifest_sha256" in value:
            _sha256(
                value["publication_manifest_sha256"],
                "batch_publication_manifest",
            )
        if "publication_dispatch" in value:
            marker = value["publication_dispatch"]
            _require(
                value.get("status") == "MERGED"
                and isinstance(marker, dict)
                and set(marker) == {
                    "merge_sha", "manifest_sha256", "build_date",
                    "attempt", "run_id",
                },
                "batch_publication_dispatch_shape",
            )
            _git_sha(marker["merge_sha"], "batch_publication_dispatch_merge")
            _require(
                marker["merge_sha"] == value.get("merge_sha"),
                "batch_publication_dispatch_merge",
            )
            _sha256(
                marker["manifest_sha256"],
                "batch_publication_dispatch_manifest",
            )
            _valid_day(
                marker["build_date"],
                "batch_publication_dispatch_date",
            )
            _require(
                type(marker["attempt"]) is int and marker["attempt"] > 0,
                "batch_publication_dispatch_attempt",
            )
            _require(
                marker["run_id"] is None
                or type(marker["run_id"]) is int and marker["run_id"] > 0,
                "batch_publication_dispatch_run",
            )
        scheduled_markers = {
            "publication_dispatch_history", "published_manifest_sha256",
        }
        evidence_value = value.get("publication_evidence")
        if isinstance(evidence_value, dict) \
                and evidence_value.get("kind") \
                == "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION":
            scheduled_markers.add("publication_evidence")
        if scheduled_markers & set(value):
            _require(
                {
                    "publication_dispatch_history",
                    "published_manifest_sha256",
                    "publication_evidence",
                    "published_build_date",
                    "published_run_id",
                    "published_run_attempt",
                    "publication_manifest_sha256",
                } <= set(value),
                "batch_scheduled_publication_fields",
            )
        if "publication_dispatch_history" in value:
            marker = value["publication_dispatch_history"]
            _require(
                value.get("status") == "PUBLISHED"
                and isinstance(marker, dict)
                and set(marker) == {
                    "merge_sha", "manifest_sha256", "build_date",
                    "attempt", "run_id",
                }
                and marker.get("merge_sha") == value.get("merge_sha")
                and marker.get("run_id") is None
                and type(marker.get("attempt")) is int
                and marker["attempt"] > 0,
                "batch_publication_dispatch_history",
            )
            _sha256(marker["manifest_sha256"], "batch_publication_dispatch_history")
            _valid_day(marker["build_date"], "batch_publication_dispatch_history")
        if "published_build_date" in value:
            _require(
                value.get("status") == "PUBLISHED"
                and "publication_dispatch" not in value
                and "publication_manifest_sha256" in value,
                "batch_published_date_state",
            )
            _valid_day(
                value["published_build_date"],
                "batch_published_date",
            )
        if "published_run_id" in value or "published_run_attempt" in value:
            _require(
                value.get("status") == "PUBLISHED"
                and "publication_manifest_sha256" in value
                and type(value.get("published_run_id")) is int
                and value["published_run_id"] > 0
                and type(value.get("published_run_attempt")) is int
                and value["published_run_attempt"] > 0,
                "batch_published_run",
            )
        if "published_manifest_sha256" in value:
            _require(
                value.get("status") == "PUBLISHED",
                "batch_published_manifest_state",
            )
            _sha256(value["published_manifest_sha256"], "batch_published_manifest")
        if "publication_evidence" in value:
            evidence = value["publication_evidence"]
            evidence_fields = {
                "kind", "manifest_sha256", "build_date", "run_id",
                "run_attempt", "health_run_id", "health_run_attempt",
                "artifact_id", "artifact_sha256", "pages_workflow_id",
                "health_workflow_id",
            }
            manual = (
                isinstance(evidence, dict)
                and set(evidence) == evidence_fields
                and evidence.get("kind") == "OWNER_MANUAL_PAGES"
                and evidence.get("manifest_sha256")
                == value.get("publication_manifest_sha256")
                and "publication_dispatch_history" not in value
            )
            scheduled_fields = evidence_fields | {
                "expected_manifest_sha256", "model_variables", "approval",
            }
            scheduled = (
                isinstance(evidence, dict)
                and set(evidence) == scheduled_fields
                and evidence.get("kind")
                == "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION"
                and evidence.get("expected_manifest_sha256")
                == value.get("publication_manifest_sha256")
                and evidence.get("manifest_sha256")
                == value.get("published_manifest_sha256")
                and "publication_dispatch_history" in value
                and value["publication_dispatch_history"].get(
                    "manifest_sha256",
                ) == evidence.get("expected_manifest_sha256")
                and value["publication_dispatch_history"].get(
                    "build_date",
                ) == evidence.get("build_date")
            )
            _require(
                value.get("status") == "PUBLISHED"
                and "publication_dispatch" not in value
                and (manual or scheduled)
                and evidence.get("build_date") == value.get("published_build_date")
                and evidence.get("run_id") == value.get("published_run_id")
                and evidence.get("run_attempt")
                == value.get("published_run_attempt"),
                "batch_publication_evidence_shape",
            )
            _valid_day(evidence["build_date"], "batch_publication_evidence_date")
            for field in (
                "manifest_sha256", "artifact_sha256",
            ):
                _sha256(evidence[field], "batch_publication_evidence_digest")
            for field in (
                "run_id", "run_attempt", "health_run_id",
                "health_run_attempt", "artifact_id", "pages_workflow_id",
                "health_workflow_id",
            ):
                _require(
                    type(evidence[field]) is int and evidence[field] > 0,
                    "batch_publication_evidence_id",
                )
            if scheduled:
                variables = evidence["model_variables"]
                _require(
                    isinstance(variables, dict)
                    and set(variables) == {
                        "expected_sha256", "published_sha256",
                        "difference_paths", "values_sha256",
                    }
                    and variables.get("difference_paths")
                    == ["api/v1/model-variables.json"],
                    "batch_publication_model_variables",
                )
                for field in (
                    "expected_sha256", "published_sha256", "values_sha256",
                ):
                    _sha256(variables[field], "batch_publication_model_variables")
                approval = evidence["approval"]
                _require(
                    isinstance(approval, dict)
                    and set(approval) == {
                        "digest", "payload", "owner_id", "run_id",
                        "run_attempt", "workflow_id",
                    }
                    and approval.get("digest")
                    == publication_approval_digest(approval.get("payload")),
                    "batch_publication_approval",
                )
                payload = approval["payload"]
                identity_digest = hashlib.sha256(canonical({
                    field: value.get(field)
                    for field in (
                        "batch_id", "base", "head", "pr_number", "items",
                        "record_digests", "file_digests", "expected_tree",
                        "policy_identity", "control_epoch", "merge_sha",
                    )
                })).hexdigest()
                _require(
                    payload.get("batch_id") == value.get("batch_id")
                    and payload.get("batch_identity_sha256") == identity_digest
                    and payload.get("merge_sha") == value.get("merge_sha")
                    and payload.get("control_epoch") == value.get("control_epoch")
                    and payload.get("dispatch_attempt")
                    == value["publication_dispatch_history"]["attempt"]
                    and payload.get("expected_manifest_sha256")
                    == evidence.get("expected_manifest_sha256")
                    and payload.get("manifest_sha256")
                    == evidence.get("manifest_sha256")
                    and payload.get("build_date") == evidence.get("build_date")
                    and payload.get("pages_workflow_id")
                    == evidence.get("pages_workflow_id")
                    and payload.get("pages_run_id") == evidence.get("run_id")
                    and payload.get("pages_run_attempt")
                    == evidence.get("run_attempt")
                    and payload.get("health_workflow_id")
                    == evidence.get("health_workflow_id")
                    and payload.get("health_run_id")
                    == evidence.get("health_run_id")
                    and payload.get("health_run_attempt")
                    == evidence.get("health_run_attempt")
                    and payload.get("artifact_id") == evidence.get("artifact_id")
                    and payload.get("artifact_archive_sha256")
                    == evidence.get("artifact_sha256")
                    and payload.get("model_variables")
                    == evidence.get("model_variables"),
                    "batch_publication_approval_binding",
                )
                for field in ("owner_id", "run_id", "run_attempt", "workflow_id"):
                    _require(
                        type(approval.get(field)) is int and approval[field] > 0,
                        "batch_publication_approval_identity",
                    )
        _record_size(value, "batch_record_size")

    _validate_budget(state)
    if "operational_budget" in state:
        _validate_operational_budget(state["operational_budget"])
    _validate_operational_reconciliations(state)
    if "drain_obligations" in state:
        _validate_drain_obligations(state["drain_obligations"])
    migration = state["migration"]
    migration_fields = {
        "identity_map", "legacy_dispositions", "closed_unadopted",
        "source_cursors", "legacy_attempts", "report",
    }
    _require(isinstance(migration, dict) and set(migration) == migration_fields,
             "migration_shape")
    identity_map = migration["identity_map"]
    _require(isinstance(identity_map, dict) and len(identity_map) <= MAX_STATE_ITEMS,
             "migration_identity_map")
    for identity, practice_id in identity_map.items():
        _require(isinstance(identity, str) and SAFE_ID_RE.fullmatch(identity)
                 and isinstance(practice_id, str)
                 and re.fullmatch(r"BP-\d{3}", practice_id), "migration_identity")
    dispositions = migration["legacy_dispositions"]
    _require(isinstance(dispositions, dict) and len(dispositions) <= MAX_STATE_ITEMS,
             "migration_dispositions")
    disposition_fields = {
        "candidate_pr", "candidate_state", "curation_pr", "curation_state",
        "practice_id", "disposition",
    }
    for identity, row in dispositions.items():
        _require(isinstance(identity, str) and SAFE_ID_RE.fullmatch(identity)
                 and isinstance(row, dict) and set(row) == disposition_fields,
                 "migration_disposition")
        for field in ("candidate_pr", "curation_pr"):
            _require(row[field] is None or type(row[field]) is int and row[field] > 0,
                     "migration_disposition_pr")
        for field in ("candidate_state", "curation_state"):
            _require(row[field] is None or isinstance(row[field], str)
                     and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", row[field]),
                     "migration_disposition_state")
        _require(row["practice_id"] is None or isinstance(row["practice_id"], str)
                 and re.fullmatch(r"BP-\d{3}", row["practice_id"]),
                 "migration_disposition_practice")
        _require(isinstance(row["disposition"], str) and row["disposition"] in {
            "LEGACY_ADOPTED", "CLOSED_UNADOPTED", "PENDING", "UNKNOWN",
        }, "migration_disposition_status")
    closed = migration["closed_unadopted"]
    _require(isinstance(closed, list) and len(closed) <= MAX_STATE_ITEMS
             and len(closed) == len(set(closed))
             and all(isinstance(value, str) and SAFE_ID_RE.fullmatch(value) for value in closed),
             "migration_closed")
    cursors = migration["source_cursors"]
    _require(isinstance(cursors, dict) and len(cursors) <= MAX_STATE_ITEMS,
             "migration_cursors")
    for source_id, cursor in cursors.items():
        _require(isinstance(source_id, str) and SAFE_ID_RE.fullmatch(source_id)
                 and isinstance(cursor, dict), "migration_cursor")
        _record_size(cursor, "migration_cursor_size")
    legacy_attempts = migration["legacy_attempts"]
    _require(isinstance(legacy_attempts, list) and len(legacy_attempts) <= 300
             and len(legacy_attempts) == len(set(legacy_attempts)), "migration_attempts")
    for ident in legacy_attempts:
        _sha256(ident, "migration_attempt_id")
    report = migration["report"]
    report_fields = {
        "adopted_identities", "closed_unadopted", "imported_advisory_attempts",
        "curator_reconciliation_required", "extractor_reconciliation_required",
    }
    _require(isinstance(report, dict) and set(report) == report_fields, "migration_report")
    for field in ("adopted_identities", "closed_unadopted", "imported_advisory_attempts"):
        _require(type(report[field]) is int and 0 <= report[field] <= MAX_STATE_ITEMS,
                 "migration_report_count")
    for field in ("curator_reconciliation_required", "extractor_reconciliation_required"):
        _require(type(report[field]) is bool, "migration_report_flag")
    return state


class Store(Protocol):
    """Optimistic store contract shared by Git and in-memory implementations."""

    def load(self) -> tuple[str, KnowledgeState]:
        ...

    def commit(self, expected_head: str, state: KnowledgeState) -> str:
        ...


class InMemoryStore:
    """Copying test store with the same expected-head semantics as the Git store."""

    def __init__(self, state: KnowledgeState | None = None):
        self._state = deepcopy(empty_state() if state is None else state)
        validate_state(self._state)
        self._head = hashlib.sha256(_canonical_bytes(
            self._state, max_object_items=MAX_STATE_ITEMS, max_list_items=MAX_STATE_ITEMS,
        )).hexdigest()
        self._sequence = 0

    def load(self) -> tuple[str, KnowledgeState]:
        return self._head, deepcopy(self._state)

    def commit(self, expected_head: str, state: KnowledgeState) -> str:
        if expected_head != self._head:
            raise ValueError("state_head_changed")
        updated = deepcopy(state)
        validate_state(updated)
        self._sequence += 1
        new_head = hashlib.sha256(
            expected_head.encode("ascii") + self._sequence.to_bytes(8, "big")
            + _canonical_bytes(
                updated, max_object_items=MAX_STATE_ITEMS, max_list_items=MAX_STATE_ITEMS,
            )
        ).hexdigest()
        self._state = updated
        self._head = new_head
        read_head, read_state = self.load()
        if read_head != new_head or read_state != updated:
            raise ValueError("state_readback_mismatch")
        return new_head


class GitStateBackend:
    """Git-backed CAS store over an injected, data-only Git API adapter."""

    def __init__(self, endpoint: object, ref: str = STATE_REF):
        self.endpoint = endpoint
        self.ref = ref

    @staticmethod
    def files_for(state: KnowledgeState) -> dict[str, bytes]:
        """Serialize a state as canonical, one-record-per-file tree data."""
        validate_state(state)
        meta = {
            "schema_version": state["schema_version"],
            "budgets": state["budgets"],
            "migration": state["migration"],
        }
        if "operational_budget" in state:
            meta["operational_budget"] = state["operational_budget"]
        if "operational_reconciliations" in state:
            meta["operational_reconciliations"] = state["operational_reconciliations"]
        if "drain_obligations" in state:
            meta["drain_obligations"] = state["drain_obligations"]
        if "extraction_progress" in state:
            meta["extraction_progress"] = state["extraction_progress"]
        if "extraction_work" in state:
            meta["extraction_work_present"] = True
        files = {
            "state/meta.json": _canonical_bytes(
                meta, max_object_items=MAX_STATE_ITEMS, max_list_items=MAX_STATE_ITEMS,
            )
        }
        for ident, value in state["candidates"].items():
            files[f"state/candidates/{ident}.json"] = _canonical_bytes(value)
        for ident, value in state["attempts"].items():
            files[f"state/attempts/{ident}.json"] = _canonical_bytes(value)
        for ident, value in state["batches"].items():
            files[f"state/batches/{ident}.json"] = _canonical_bytes(value)
        for ident, value in state.get("extraction_work", {}).items():
            files[f"state/extraction_work/{ident}.json"] = _canonical_bytes(value)
        _require(sum(len(body) for body in files.values()) <= MAX_STATE_BYTES, "state_size")
        return files

    def load(self) -> tuple[str, KnowledgeState]:
        head = self.endpoint.get_ref(self.ref)
        if head is None:
            raise FileNotFoundError("state_ref_missing")
        _git_sha(head, "state_head")
        tree = self.endpoint.get_tree(head)
        state = self._state_from_tree(tree)
        return head, state

    @staticmethod
    def _state_from_tree(tree):
        _require(isinstance(tree, dict) and "state/meta.json" in tree, "state_tree")
        _require(len(tree) <= MAX_STATE_ITEMS * 4 + 1, "state_tree_items")
        total = 0
        for path, body in tree.items():
            _require(isinstance(path, str) and path and not path.startswith("/")
                     and "\\" not in path and "\x00" not in path
                     and all(part not in {"", ".", ".."} for part in path.split("/")),
                     "state_tree_path")
            _require(path == "state/meta.json"
                     or re.fullmatch(r"state/(?:candidates|attempts|batches|extraction_work)/[0-9a-f]{64}\.json",
                                     path) is not None,
                     "state_tree_path")
            _require(isinstance(body, (bytes, bytearray)), "state_tree_content")
            total += len(body)
            _require(total <= MAX_STATE_BYTES, "state_tree_size")

        meta = _decode_json(
            tree["state/meta.json"],
            max_object_items=MAX_STATE_ITEMS,
            max_list_items=MAX_STATE_ITEMS,
        )
        # Older durable trees carry no drain obligations; the key stays
        # optional so states written before the field exist keep loading.
        meta_fields = {"schema_version", "budgets", "migration"}
        _require(meta_fields <= set(meta)
                 and set(meta) <= meta_fields | {
                     "drain_obligations", "extraction_progress", "extraction_work_present",
                     "operational_budget", "operational_reconciliations",
                 },
                 "state_meta_shape")
        if "extraction_work_present" in meta:
            _require(meta["extraction_work_present"] is True, "state_meta_work_present")
        state = {
            "schema_version": meta["schema_version"],
            "candidates": {},
            "attempts": {},
            "batches": {},
            "budgets": meta["budgets"],
            "migration": meta["migration"],
        }
        if "operational_budget" in meta:
            state["operational_budget"] = meta["operational_budget"]
        if "operational_reconciliations" in meta:
            state["operational_reconciliations"] = meta["operational_reconciliations"]
        if "drain_obligations" in meta:
            state["drain_obligations"] = meta["drain_obligations"]
        if "extraction_progress" in meta:
            state["extraction_progress"] = meta["extraction_progress"]
        if meta.get("extraction_work_present") is True:
            state["extraction_work"] = {}
        for path, body in tree.items():
            if path == "state/meta.json":
                continue
            match = re.fullmatch(r"state/(candidates|attempts|batches|extraction_work)/([0-9a-f]{64})\.json", path)
            _require(match is not None, "state_tree_path")
            collection, ident = match.groups()
            if collection == "extraction_work":
                state.setdefault(collection, {})
            _require(ident not in state[collection], "state_tree_duplicate")
            value = _decode_json(body)
            _record_size(value)
            state[collection][ident] = value
        validate_state(state)
        return state

    def commit(self, expected_head: str, state: KnowledgeState) -> str:
        _git_sha(expected_head, "expected_state_head")
        files = self.files_for(state)
        current = self.endpoint.get_ref(self.ref)
        if current != expected_head:
            raise ValueError("state_head_changed")
        new_head = self.endpoint.create_commit(expected_head, files)
        _git_sha(new_head, "new_state_head")
        updated = self.endpoint.update_ref(self.ref, expected_head, new_head, force=False)
        if updated is False:
            raise ValueError("state_ref_update_rejected")
        if updated is not True:
            raise ValueError("state_ref_update_unconfirmed")
        read_head, read_state = self.load()
        if read_head != new_head or read_state != state:
            raise ValueError("state_readback_mismatch")
        return new_head


def _utc_datetime(now):
    if isinstance(now, datetime):
        _require(now.tzinfo is not None and now.utcoffset() is not None, "reservation_time")
        value = now.astimezone(timezone.utc)
    else:
        raise ValueError("reservation_time")
    return value


def _timestamp(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _next_reservation_id(candidate_id, route, now, count):
    value = {
        "candidate_id": candidate_id,
        "route": {key: route[key] for key in sorted(route)
                  if key not in {"reservation_id", "secret", "token"}},
        "reserved_at": now.isoformat(timespec="microseconds"),
        "attempt_number": count + 1,
    }
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _roll_curator_window(budget, now):
    day = now.date().isoformat()
    month = day[:7]
    old_day, old_month = budget["day_utc"], budget["month_utc"]
    if old_day and day < old_day or old_month and month < old_month:
        raise ValueError("curator_clock_moved_backwards")
    if not old_day:
        budget["day_utc"], budget["month_utc"] = day, month
        budget["daily"], budget["monthly"] = 0, 0
        budget["blocked"] = []
    elif month > old_month:
        budget["day_utc"], budget["month_utc"] = day, month
        budget["daily"], budget["monthly"] = 0, 0
        budget["blocked"] = []
    elif day > old_day:
        budget["day_utc"], budget["daily"] = day, 0
        budget["blocked"] = []


def _roll_extractor_window(budget, now):
    day = now.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()
    old_day = budget["day_pacific"]
    if old_day and day < old_day:
        raise ValueError("extractor_clock_moved_backwards")
    if not old_day:
        budget["day_pacific"] = day
        budget["usage"] = {}
        budget["blocked"] = []
    elif day > old_day:
        budget["day_pacific"] = day
        budget["usage"] = {}
        budget["blocked"] = []


def _wait(reason):
    return {"status": "WAIT_QUOTA", "reason": reason}


def extraction_work_identity(source_id, source_sha256, chunk_start, chunk_end, stage):
    _require(isinstance(source_id, str) and SAFE_ID_RE.fullmatch(source_id),
             "extraction_source")
    _sha256(source_sha256, "extraction_source_hash")
    _require(type(chunk_start) is int and type(chunk_end) is int
             and 0 <= chunk_start < chunk_end, "extraction_chunk")
    _require(isinstance(stage, str)
             and stage in {"classify", "analyze", "complex", "alternate"},
             "extraction_stage")
    return hashlib.sha256(_canonical_bytes({
        "source_id": source_id, "source_sha256": source_sha256,
        "chunk_start": chunk_start, "chunk_end": chunk_end, "stage": stage,
    })).hexdigest()


def register_extraction_work(state, source_id, source_sha256, chunk_start, chunk_end, stage):
    validate_state(state)
    ident = extraction_work_identity(source_id, source_sha256, chunk_start, chunk_end, stage)
    state.setdefault("extraction_work", {}).setdefault(ident, {
        "source_id": source_id, "source_sha256": source_sha256,
        "chunk_start": chunk_start, "chunk_end": chunk_end, "stage": stage, "attempts": 0,
    })
    validate_state(state)
    return ident


def _extraction_start_row(state, source_id, source_sha256):
    """Plan the existing extraction transition without mutating validated state."""
    _require(isinstance(source_id, str) and SAFE_ID_RE.fullmatch(source_id),
             "extraction_source")
    _sha256(source_sha256, "extraction_source_hash")
    current = state.get("extraction_progress", {}).get(source_id)
    history = []
    if current is not None:
        if current["source_sha256"] == source_sha256:
            return current
        if len(current["history"]) >= 32:
            return None
        history = deepcopy(current["history"])
        history.append({key: deepcopy(value) for key, value in current.items() if key != "history"})
    legacy = state["migration"]["source_cursors"].get(source_id) if current is None else None
    cursor, stage = 0, "classify"
    if legacy is not None:
        old_hash = legacy.get("fingerprint")
        old_stage = legacy.get("stage")
        if not isinstance(old_stage, str) or old_stage == "ready" \
                or not isinstance(old_hash, str) or SHA256_RE.fullmatch(old_hash) is None:
            return None
        if old_hash == source_sha256:
            if old_stage == "done":
                return None
            if old_stage not in {"classify", "analyze", "complex", "alternate"} \
                    or type(legacy.get("cursor")) is not int or legacy["cursor"] < 0:
                return None
            cursor, stage = legacy["cursor"], old_stage
        elif old_stage != "done" and (
            old_stage not in {"classify", "analyze", "complex", "alternate"}
            or type(legacy.get("cursor")) is not int or legacy["cursor"] < 0
        ):
            return None
    row = {
        "source_sha256": source_sha256, "cursor": cursor, "stage": stage,
        "status": "PENDING", "work_id": None, "reservation_id": None,
        "next_cursor": None, "failure": None, "completed": None, "history": history,
    }
    return row


def extraction_snapshot_eligible(state, source_id, source_sha256):
    """Use the exact start/resume rules for selecting a verified snapshot.

    The caller supplies already validated state. This does not persist a cursor
    or reserve quota; begin_extraction rechecks the rules on the latest state.
    """
    row = _extraction_start_row(state, source_id, source_sha256)
    return row is not None and row["status"] == "PENDING"


def begin_extraction(state, source_id, source_sha256):
    """Resume a known snapshot without discarding migrated pending proposals."""
    validate_state(state)
    row = _extraction_start_row(state, source_id, source_sha256)
    if row is None or row is state.get("extraction_progress", {}).get(source_id):
        return row
    state.setdefault("extraction_progress", {})[source_id] = row
    validate_state(state)
    return row


def reserve(state: KnowledgeState, candidate_id: str, route: dict, now: datetime, *,
            curator_quota=DEFAULT_CURATOR_QUOTA) -> dict:
    """Reserve quota in the state before inference; reservations are never refunded."""
    validate_state(state)
    _sha256(candidate_id, "reservation_candidate")
    _require(isinstance(route, dict), "reservation_route")
    work = state.get("extraction_work", {}).get(candidate_id)
    is_work = work is not None and route.get("kind") == "extractor"
    _require(is_work or candidate_id in state["candidates"], "reservation_candidate_missing")
    instant = _utc_datetime(now)
    kind = route.get("kind")
    if kind == "curator":
        daily_limit, monthly_limit = validate_curator_quota(curator_quota)
        provider, model = route.get("provider"), route.get("model")
        if not isinstance(provider, str) or not isinstance(model, str) \
                or not advisory.valid_model(provider, model):
            raise ValueError("curator_route")
        if route.get("purpose") not in (None, *CURATOR_PURPOSES - {"legacy_import"}):
            raise ValueError("curator_purpose")
        budget = state["budgets"]["curator"]
        if budget["reconciliation_required"]:
            return _wait("reconciliation_required")
        _roll_curator_window(budget, instant)
        if "all" in budget["blocked"] or provider in budget["blocked"] \
                or model in budget["blocked"]:
            return _wait("curator_provider_blocked")
        if budget["daily"] >= daily_limit:
            return _wait("curator_daily_limit")
        if budget["monthly"] >= monthly_limit:
            return _wait("curator_monthly_limit")
        attempts = state["candidates"][candidate_id]["attempts"]["curation"]
        if attempts >= 4:
            return _wait("candidate_attempt_limit")
        if budget["last_request"] and instant.timestamp() - budget["last_request"] < 15:
            return _wait("curator_minimum_interval")
        role = None
        purpose = route.get("purpose", "initial")
    elif kind == "extractor":
        provider, model, role = route.get("provider"), route.get("model"), route.get("role")
        if provider != "google-ai-studio-free-tier" or not maintenance.valid_model(model):
            raise ValueError("extractor_route")
        if role not in {"classify", "analyze", "complex", "alternate"}:
            raise ValueError("extractor_role")
        if is_work:
            _require(role == work["stage"], "reservation_work_stage")
        budget = state["budgets"]["extractor"]
        if budget["reconciliation_required"]:
            return _wait("reconciliation_required")
        _roll_extractor_window(budget, instant)
        if is_work and any(
            prior.get("kind") == "extractor" and "work_id" in prior
            and prior.get("status") == "CONSUMED"
            and datetime.fromisoformat(prior["reserved_at"].replace("Z", "+00:00"))
                .astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()
                == budget["day_pacific"]
            for prior in state["attempts"].values()
        ):
            return _wait("extractor_inflight_unknown")
        if "all" in budget["blocked"] or model in budget["blocked"]:
            return _wait("extractor_provider_blocked")
        model_count = budget["usage"].get(model, 0)
        if is_work:
            maximum = {"classify": 50, "analyze": 10, "complex": 5, "alternate": 5}[role]
            role_limit = route.get("role_limit", maximum)
            _require(type(role_limit) is int and 1 <= role_limit <= maximum,
                     "extractor_role_limit")
            recorded_by_model = {}
            recorded_for_role = 0
            for prior in state["attempts"].values():
                if prior["kind"] != "extractor":
                    continue
                prior_time = datetime.fromisoformat(prior["reserved_at"].replace("Z", "+00:00"))
                if prior_time.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat() \
                        != budget["day_pacific"]:
                    continue
                recorded_by_model[prior["model"]] = recorded_by_model.get(prior["model"], 0) + 1
                recorded_for_role += prior["role"] == role
            # Migrated counters have no trustworthy role attribution, especially
            # when model overrides were used. Charge all unattributed attempts
            # conservatively against each role until the Pacific day rolls over.
            unattributed = sum(
                max(0, count - recorded_by_model.get(name, 0))
                for name, count in budget["usage"].items()
            )
            if recorded_for_role + unattributed >= role_limit:
                return _wait("extractor_role_limit")
        if model_count >= maintenance.model_cap(model):
            return _wait("extractor_model_limit")
        if sum(budget["usage"].values()) >= sum(maintenance.CAPS.values()):
            return _wait("extractor_daily_limit")
        attempts = work["attempts"] if is_work else state["candidates"][candidate_id]["attempts"]["extraction"]
        if attempts >= 4:
            return _wait("candidate_attempt_limit")
        interval = route.get("min_interval_seconds", 15) if is_work else 15
        _require(type(interval) is int and 15 <= interval <= 120, "extractor_interval")
        if budget["last_request"]:
            last_request = budget["last_request"]
            if is_work:
                matching = [
                    datetime.fromisoformat(item["reserved_at"].replace("Z", "+00:00")).timestamp()
                    for item in state["attempts"].values()
                    if item.get("kind") == "extractor" and "work_id" in item
                    and int(datetime.fromisoformat(
                        item["reserved_at"].replace("Z", "+00:00"),
                    ).timestamp()) == budget["last_request"]
                ]
                # Older ledgers stored only whole seconds. Conservatively wait
                # the rest of that second when no precise work timestamp exists.
                last_request = max(matching) if matching else last_request + 1
            if instant.timestamp() - last_request < interval:
                return _wait("extractor_minimum_interval")
        purpose = role
    else:
        raise ValueError("reservation_kind")

    reservation_id = route.get("reservation_id")
    if reservation_id is None:
        reservation_id = _next_reservation_id(
            candidate_id, route, instant,
            attempts,
        )
    _sha256(reservation_id, "reservation_id")
    if reservation_id in state["attempts"]:
        raise ValueError("duplicate_reservation_id")

    record = {
        "reservation_id": reservation_id,
        "candidate_id": None if is_work else candidate_id,
        "kind": kind,
        "provider": provider,
        "model": model,
        "purpose": purpose,
        "role": role,
        "reserved_at": instant.isoformat(timespec="microseconds").replace("+00:00", "Z")
        if is_work else _timestamp(instant),
        "status": "RESERVED",
    }
    if is_work:
        record["work_id"] = candidate_id
    _record_size(record)
    state["attempts"][reservation_id] = record
    key = "curation" if kind == "curator" else "extraction"
    if is_work:
        work["attempts"] += 1
    else:
        state["candidates"][candidate_id]["attempts"][key] += 1
    if kind == "curator":
        budget["daily"] += 1
        budget["monthly"] += 1
    else:
        budget["usage"][model] = budget["usage"].get(model, 0) + 1
    budget["last_request"] = int(instant.timestamp())
    validate_state(state)
    return {"status": "RESERVED", **deepcopy(record)}


def _legacy_counter(value, maximum, code):
    _require(type(value) is int and 0 <= value <= maximum, code)
    return value


def _safe_legacy_ids(rows):
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        identity = row.get("identity")
        if isinstance(identity, str) and SAFE_ID_RE.fullmatch(identity):
            result.append((identity, row))
    return result


def reconcile_legacy(observations: dict, canonical_registry: dict, ledgers: dict) -> KnowledgeState:
    """Convert legacy snapshots into state without writing or trusting old ADOPT advice."""
    _require(isinstance(observations, dict) and isinstance(canonical_registry, dict)
             and isinstance(ledgers, dict), "legacy_input")
    result = empty_state()
    budgets = result["budgets"]

    maintenance_ledger = ledgers.get("maintenance")
    if not isinstance(maintenance_ledger, dict) or not {
        "day", "usage", "last_request", "sources", "blocked",
    } <= set(maintenance_ledger):
        budgets["extractor"]["reconciliation_required"] = True
    else:
        day = maintenance_ledger["day"]
        _valid_day(day, "legacy_extractor_day", allow_empty=True)
        usage = maintenance_ledger["usage"]
        _require(isinstance(usage, dict), "legacy_extractor_usage")
        imported_usage = {}
        for model, count in usage.items():
            _require(maintenance.valid_model(model), "legacy_extractor_model")
            imported_usage[model] = _legacy_counter(count, maintenance.model_cap(model),
                                                    "legacy_extractor_count")
        _require(sum(imported_usage.values()) <= sum(maintenance.CAPS.values()),
                 "legacy_extractor_total")
        budget = budgets["extractor"]
        budget["day_pacific"] = day
        budget["usage"] = imported_usage
        budget["last_request"] = _legacy_counter(maintenance_ledger["last_request"],
                                                 2**63 - 1, "legacy_extractor_time")
        blocked = maintenance_ledger["blocked"]
        _validate_blocked(blocked, "legacy_extractor_blocked", extractor=True)
        budget["blocked"] = deepcopy(blocked)
        if not day and imported_usage:
            budget["reconciliation_required"] = True
    extractor_sources = None
    observation_maintenance = observations.get("maintenance")
    if isinstance(observation_maintenance, dict):
        extractor_sources = observation_maintenance.get("sources")
    if extractor_sources is None and isinstance(maintenance_ledger, dict):
        extractor_sources = maintenance_ledger.get("sources")
    if extractor_sources is not None:
        _require(isinstance(extractor_sources, dict), "legacy_source_cursors")
        result["migration"]["source_cursors"] = deepcopy(extractor_sources)

    advisory_ledger = ledgers.get("advisory")
    if not isinstance(advisory_ledger, dict) or not {
        "day", "month", "daily", "monthly", "attempted", "blocked", "last_request",
    } <= set(advisory_ledger):
        budgets["curator"]["reconciliation_required"] = True
    else:
        day, month = advisory_ledger["day"], advisory_ledger["month"]
        _valid_day(day, "legacy_curator_day", allow_empty=True)
        _require(month == "" or isinstance(month, str)
                 and re.fullmatch(r"\d{4}-\d{2}", month), "legacy_curator_month")
        if day:
            _require(month == day[:7], "legacy_curator_day_month")
        daily = _legacy_counter(advisory_ledger["daily"], 10, "legacy_curator_daily")
        monthly = _legacy_counter(advisory_ledger["monthly"], 300, "legacy_curator_monthly")
        _require(daily <= monthly, "legacy_curator_counters")
        attempts = advisory_ledger["attempted"]
        _require(isinstance(attempts, list) and len(attempts) <= 10
                 and len(attempts) == len(set(attempts)), "legacy_curator_attempts")
        for item in attempts:
            _git_sha(item, "legacy_curator_attempt")
        blocked = advisory_ledger["blocked"]
        _validate_blocked(blocked, "legacy_curator_blocked")
        budget = budgets["curator"]
        budget.update(day_utc=day, month_utc=month, daily=daily, monthly=monthly,
                      last_request=_legacy_counter(advisory_ledger["last_request"],
                                                   2**63 - 1, "legacy_curator_time"),
                      blocked=deepcopy(blocked))
        if not day and (daily or monthly) or not month and monthly:
            budget["reconciliation_required"] = True
        migration = result["migration"]
        for old_head in attempts:
            ident = hashlib.sha256(("legacy-curator\0" + old_head).encode("ascii")).hexdigest()
            migration["legacy_attempts"].append(ident)
            result["attempts"][ident] = {
                "reservation_id": ident,
                "candidate_id": None,
                "kind": "curator",
                "provider": "legacy",
                "model": "unknown",
                "purpose": "legacy_import",
                "role": None,
                "reserved_at": f"{day or '1970-01-01'}T00:00:00Z",
                "status": "LEGACY_IMPORTED",
            }

    # Keep stable source identities and dispositions, but never infer adoption
    # from a closed proposal PR. A merged curation record plus canonical ID is
    # the only legacy mapping condition.
    canonical_ids = canonical_registry.get("practice_ids", [])
    if isinstance(canonical_registry.get("practices"), list):
        canonical_ids = [
            row.get("id") for row in canonical_registry["practices"] if isinstance(row, dict)
        ]
    _require(isinstance(canonical_ids, list)
             and all(isinstance(item, str) and re.fullmatch(r"BP-\d{3}", item)
                     for item in canonical_ids), "legacy_canonical_ids")
    canonical_set = set(canonical_ids)
    identity_map, legacy_dispositions, closed_unadopted = {}, {}, []
    raw_candidates = observations.get("legacy_candidates", [])
    _require(isinstance(raw_candidates, list) and len(raw_candidates) <= MAX_STATE_ITEMS,
             "legacy_candidates")
    for identity, row in _safe_legacy_ids(raw_candidates):
        practice_id = row.get("practice_id")
        adopted = (
            row.get("curation_state") == "merged"
            and type(row.get("curation_pr")) is int and row["curation_pr"] > 0
            and isinstance(practice_id, str) and practice_id in canonical_set
        )
        if adopted:
            disposition = "LEGACY_ADOPTED"
        elif row.get("candidate_state") == "closed":
            disposition = "CLOSED_UNADOPTED"
        elif isinstance(row.get("candidate_state"), str) \
                and row["candidate_state"] in {"open", "pending"}:
            disposition = "PENDING"
        else:
            disposition = "UNKNOWN"
        record = {
            "candidate_pr": row.get("candidate_pr")
            if type(row.get("candidate_pr")) is int and row["candidate_pr"] > 0 else None,
            "candidate_state": row.get("candidate_state")
            if isinstance(row.get("candidate_state"), str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", row["candidate_state"]) else None,
            "curation_pr": row.get("curation_pr")
            if type(row.get("curation_pr")) is int and row["curation_pr"] > 0 else None,
            "curation_state": row.get("curation_state")
            if isinstance(row.get("curation_state"), str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", row["curation_state"]) else None,
            "practice_id": practice_id if isinstance(practice_id, str)
            and re.fullmatch(r"BP-\d{3}", practice_id) else None,
            "disposition": disposition,
        }
        prior = legacy_dispositions.get(identity)
        _require(prior is None or prior == record, "legacy_disposition_conflict")
        legacy_dispositions[identity] = record
        if adopted:
            existing = identity_map.get(identity)
            _require(existing is None or existing == practice_id, "legacy_identity_conflict")
            identity_map[identity] = practice_id
        elif row.get("candidate_state") == "closed":
            closed_unadopted.append(identity)
    result["migration"]["identity_map"] = identity_map
    result["migration"]["legacy_dispositions"] = legacy_dispositions
    result["migration"]["closed_unadopted"] = sorted(set(closed_unadopted))
    result["migration"]["report"].update(
        adopted_identities=len(identity_map),
        closed_unadopted=len(result["migration"]["closed_unadopted"]),
        imported_advisory_attempts=len(result["migration"]["legacy_attempts"]),
        curator_reconciliation_required=budgets["curator"]["reconciliation_required"],
        extractor_reconciliation_required=budgets["extractor"]["reconciliation_required"],
    )
    validate_state(result)
    return result


def _bounded_text(value, code, maximum=600):
    _require(isinstance(value, str) and value == value.strip()
             and 0 < len(value) <= maximum, code)
    _require(not any(ord(char) < 32 for char in value), code)


def _positive_int(value, code):
    _require(type(value) is int and value > 0, code)


def _validate_pointer(value):
    _require(isinstance(value, dict)
             and set(value) == {"issue_number", "comment_id", "receipt_sha256"},
             "receipt_pointer_shape")
    _positive_int(value["issue_number"], "receipt_pointer_issue")
    _positive_int(value["comment_id"], "receipt_pointer_comment")
    _sha256(value["receipt_sha256"], "receipt_pointer_digest")
    return value


def _validate_common_receipt(receipt, authority):
    _validate_authority(authority)
    _require(type(receipt["schema_version"]) is int and receipt["schema_version"] == 1,
             "receipt_schema")
    _require(isinstance(receipt["repository"], str)
             and REPOSITORY_RE.fullmatch(receipt["repository"]) is not None
             and receipt["repository"] == authority["repository"], "receipt_repository")
    _sha256(receipt["candidate_id"], "receipt_candidate")
    for field in ("revision_digest", "evidence_digest", "context_digest", "policy_identity"):
        _sha256(receipt[field], "receipt_" + field)
    _git_sha(receipt["master_sha"], "receipt_master")
    _require(receipt["master_sha"] == authority["master_sha"], "receipt_master_binding")
    _require(receipt["workflow_path"] == authority["workflow_path"], "receipt_workflow_path")
    _git_sha(receipt["workflow_blob_sha"], "receipt_workflow_blob")
    _require(receipt["workflow_blob_sha"] == authority["workflow_blob_sha"],
             "receipt_workflow_blob_binding")
    _positive_int(receipt["run_id"], "receipt_run_id")
    _positive_int(receipt["run_attempt"], "receipt_run_attempt")
    _positive_int(receipt["job_id"], "receipt_job_id")
    _require(type(receipt["control_epoch"]) is int and receipt["control_epoch"] > 0
             and receipt["control_epoch"] == authority["control_epoch"],
             "receipt_control_epoch")


def _validate_authority(authority):
    required = {
        "repository", "issue_number", "workflow_id", "workflow_path",
        "workflow_blob_sha", "job_name", "owner_login", "bot_login", "bot_id",
        "github_app_id", "github_app_slug", "control_epoch", "master_sha",
    }
    _require(isinstance(authority, dict)
             and required - {"job_name"} <= set(authority), "receipt_authority")
    _require(isinstance(authority["repository"], str)
             and REPOSITORY_RE.fullmatch(authority["repository"]) is not None,
             "receipt_authority_repository")
    _positive_int(authority["issue_number"], "receipt_authority_issue")
    _positive_int(authority["workflow_id"], "receipt_authority_workflow_id")
    _git_sha(authority["master_sha"], "receipt_authority_master")
    _git_sha(authority["workflow_blob_sha"], "receipt_authority_workflow_blob")
    path = authority["workflow_path"]
    _require(isinstance(path, str) and path.startswith(".github/workflows/")
             and path.endswith((".yml", ".yaml"))
             and all(part not in {"", ".", ".."} for part in path.split("/")),
             "receipt_authority_workflow_path")
    _positive_int(authority["control_epoch"], "receipt_authority_epoch")
    for field in ("owner_login", "bot_login", "github_app_slug"):
        _require(isinstance(authority[field], str) and 0 < len(authority[field]) <= 100
                 and not any(ord(char) < 32 for char in authority[field]),
                 "receipt_authority_identity")
    for field in ("bot_id", "github_app_id"):
        _positive_int(authority[field], "receipt_authority_identity_id")
    if "job_name" in authority:
        _require(isinstance(authority["job_name"], str) and 0 < len(authority["job_name"]) <= 100,
                 "receipt_authority_job")


def validate_receipt_authority(authority: dict) -> dict:
    """Validate and copy the trusted receipt authority configuration."""
    _validate_authority(authority)
    return deepcopy(authority)


def _validate_decision_receipt(receipt, authority):
    _require(set(receipt) == DECISION_FIELDS, "decision_receipt_fields")
    _require(isinstance(receipt["kind"], str) and receipt["kind"] == "CURATOR",
             "decision_receipt_kind")
    _validate_common_receipt(receipt, authority)
    _require(isinstance(receipt["verdict"], str)
             and receipt["verdict"] in {"ADOPT", "REJECT", "OWNER_REQUIRED", "REVISE",
                                        "NEED_EVIDENCE"}, "decision_receipt_verdict")
    _require(isinstance(receipt["semantic_risk"], str)
             and receipt["semantic_risk"] in SemanticRisk._value2member_map_,
             "decision_receipt_risk")
    _bounded_text(receipt["risk_reason"], "decision_receipt_risk_reason")
    _bounded_text(receipt["reason"], "decision_receipt_reason")
    requests = receipt["evidence_requests"]
    _require(isinstance(requests, list) and len(requests) <= 4
             and all(isinstance(item, str) for item in requests)
             and len(requests) == len(set(requests)), "decision_receipt_requests")
    for item in requests:
        _bounded_text(item, "decision_receipt_request", 400)
    revision = receipt["revision_or_null"]
    if receipt["verdict"] in {"ADOPT", "REJECT", "OWNER_REQUIRED"}:
        _require(revision is None and not requests, "decision_receipt_terminal_payload")
    elif receipt["verdict"] == "REVISE":
        _require(not requests, "decision_receipt_revision_requests")
        revised = validate_candidate(revision)
        _require(revised["candidate_id"] == receipt["candidate_id"],
                 "decision_receipt_revision_candidate")
    else:
        _require(revision is None and bool(requests), "decision_receipt_evidence_payload")
    provider, model = receipt["provider"], receipt["model"]
    _require(isinstance(provider, str) and isinstance(model, str)
             and advisory.valid_model(provider, model), "decision_receipt_route")
    _sha256(receipt["reservation_id"], "decision_receipt_reservation")
    return receipt


def _validate_maintenance_receipt(receipt, authority):
    _require(set(receipt) == MAINTENANCE_FIELDS, "maintenance_receipt_fields")
    _require(isinstance(receipt["kind"], str) and receipt["kind"] == "MAINTENANCE",
             "maintenance_receipt_kind")
    _validate_common_receipt(receipt, authority)
    _require(isinstance(receipt["operation_kind"], str)
             and receipt["operation_kind"] in MAINTENANCE_KINDS,
             "maintenance_receipt_operation")
    _sha256(receipt["observation_id"], "maintenance_receipt_observation")
    _require(isinstance(receipt["fetch_status"], str)
             and receipt["fetch_status"] in MAINTENANCE_FETCH_STATUSES,
             "maintenance_receipt_fetch_status")
    prior = receipt["prior_decision_pointer"]
    if prior is not None:
        _validate_pointer(prior)
        _require(prior["issue_number"] == authority["issue_number"],
                 "maintenance_receipt_prior_issue")
    source_hash = receipt["source_sha256"]
    locator_digest = receipt["locator_digest"]
    _require(source_hash is None or isinstance(source_hash, str)
             and SHA256_RE.fullmatch(source_hash) is not None,
             "maintenance_receipt_source_hash")
    _require(locator_digest is None or isinstance(locator_digest, str)
             and SHA256_RE.fullmatch(locator_digest) is not None,
             "maintenance_receipt_locator_digest")
    if source_hash is None:
        _require(receipt["operation_kind"] == "SUPPRESS"
                 and prior is None and locator_digest is None,
                 "maintenance_receipt_unverified_suppression")
    else:
        _sha256(source_hash, "maintenance_receipt_source_hash")
        _sha256(locator_digest, "maintenance_receipt_locator_digest")
        if receipt["operation_kind"] != "SUPPRESS":
            _require(prior is not None, "maintenance_receipt_prior_required")
    _bounded_text(receipt["reason"], "maintenance_receipt_reason")
    return receipt


def _validate_receipt(receipt, authority):
    _require(isinstance(receipt, dict), "receipt_object")
    _require(isinstance(receipt.get("kind"), str)
             and receipt["kind"] in {"CURATOR", "MAINTENANCE"}, "receipt_kind")
    _validate_authority(authority)
    if receipt["kind"] == "CURATOR":
        _validate_decision_receipt(receipt, authority)
    else:
        _validate_maintenance_receipt(receipt, authority)
    _require(len(_canonical_bytes(receipt)) <= MAX_RECEIPT_BYTES, "receipt_size")
    return receipt


def _authority_issue_url(authority, issue_number):
    return f"https://api.github.com/repos/{authority['repository']}/issues/{issue_number}"


def _comment_matches_authority(comment, issue_number, authority):
    _require(isinstance(comment, dict), "receipt_comment")
    _require(comment.get("issue_url") == _authority_issue_url(authority, issue_number),
             "receipt_comment_issue")
    user = comment.get("user")
    app = comment.get("performed_via_github_app")
    _require(isinstance(user, dict)
             and type(user.get("id")) is int and user["id"] == authority["bot_id"]
             and user.get("login") == authority["bot_login"]
             and user.get("type") == "Bot", "receipt_comment_author")
    _require(isinstance(app, dict) and type(app.get("id")) is int
             and app["id"] == authority["github_app_id"]
             and app.get("slug") == authority["github_app_slug"], "receipt_comment_app")
    created, updated = comment.get("created_at"), comment.get("updated_at")
    _require(isinstance(created, str) and created and updated == created,
             "receipt_comment_edited")


def _parse_comment_body(body):
    _require(isinstance(body, str), "receipt_comment_size")
    try:
        body_size = len(body.encode("utf-8"))
    except UnicodeError:
        raise ValueError("receipt_comment_size") from None
    _require(body_size <= MAX_RECEIPT_BYTES, "receipt_comment_size")
    _require(body.count(RECEIPT_MARKER) == 1 and body.startswith(RECEIPT_MARKER)
             and body.endswith("\n-->"), "receipt_comment_marker")
    payload = body[len(RECEIPT_MARKER):-4]
    try:
        receipt = json.loads(payload, object_pairs_hook=_strict_object)
    except (json.JSONDecodeError, TypeError, ValueError):
        raise ValueError("receipt_comment_json") from None
    _require(isinstance(receipt, dict), "receipt_comment_object")
    _require(_canonical_bytes(receipt).decode("utf-8") == payload, "receipt_comment_noncanonical")
    return receipt


def _comment_body(receipt):
    body = RECEIPT_MARKER + _canonical_bytes(receipt).decode("utf-8") + "\n-->"
    _require(len(body.encode("utf-8")) <= MAX_RECEIPT_BYTES, "receipt_comment_size")
    return body


def publish_receipt(receipt: dict, endpoint: object, authority: dict) -> ReceiptPointer:
    """Post a bounded canonical receipt, then verify the exact API readback."""
    _validate_receipt(receipt, authority)
    issue_number = authority["issue_number"]
    body = _comment_body(receipt)
    try:
        created = endpoint.create_comment(issue_number, body)
        comment_id = created.get("id") if isinstance(created, dict) else None
        _positive_int(comment_id, "receipt_comment_id")
        readback = endpoint.get_comment(issue_number, comment_id)
        issue = endpoint.get_issue(issue_number)
    except Exception:
        raise ValueError("receipt_publish_unavailable") from None
    _comment_matches_authority(readback, issue_number, authority)
    _require(readback.get("id") == comment_id and readback.get("body") == body,
             "receipt_publish_readback")
    _require(isinstance(issue, dict) and issue.get("number") == issue_number
             and issue.get("repository") == authority["repository"]
             and issue.get("url") == _authority_issue_url(authority, issue_number),
             "receipt_publish_issue")
    parsed = _parse_comment_body(readback["body"])
    _require(parsed == receipt, "receipt_publish_receipt")
    pointer = {
        "issue_number": issue_number,
        "comment_id": comment_id,
        "receipt_sha256": hashlib.sha256(_canonical_bytes(receipt)).hexdigest(),
    }
    _validate_pointer(pointer)
    attest = getattr(endpoint, "attest_receipt", None)
    if callable(attest):
        attest(deepcopy(receipt), deepcopy(pointer))
    return pointer


def _evidence_digest(candidate):
    return hashlib.sha256(_canonical_bytes(candidate["evidence"])).hexdigest()


def _validate_bindings(receipt, candidate, context, authority):
    value = validate_candidate(candidate)
    _require(receipt["candidate_id"] == value["candidate_id"], "receipt_candidate_binding")
    _require(receipt["revision_digest"] == revision_digest(value), "receipt_revision_binding")
    verified_evidence = context.get("verified_evidence", value["evidence"])
    _require(isinstance(verified_evidence, list), "receipt_verified_evidence")
    evidence_digest = hashlib.sha256(_canonical_bytes(verified_evidence)).hexdigest()
    _require(context.get("evidence_digest") == evidence_digest
             and receipt["evidence_digest"] == evidence_digest, "receipt_evidence_binding")
    for key in ("context_digest", "policy_identity"):
        _sha256(context.get(key), "receipt_context_" + key)
        _require(receipt[key] == context[key], "receipt_" + key + "_binding")
    _require(receipt["master_sha"] == context.get("master_sha") == authority["master_sha"],
             "receipt_master_context")
    _require(receipt["workflow_blob_sha"] == context.get("workflow_blob_sha")
             == authority["workflow_blob_sha"], "receipt_workflow_context")
    _require(receipt["control_epoch"] == context.get("control_epoch")
             == authority["control_epoch"], "receipt_epoch_context")
    if receipt["kind"] == "CURATOR":
        _sha256(context.get("reservation_id"), "receipt_context_reservation")
        _require(receipt["reservation_id"] == context["reservation_id"],
                 "receipt_reservation_binding")
        if receipt["verdict"] == "REVISE":
            revised = validate_candidate(receipt["revision_or_null"])
            _require(revised["candidate_id"] == value["candidate_id"]
                     and revised["revision"] == value["revision"] + 1
                     and revised["type"] == value["type"]
                     and revised["operation_kind"] == value["operation_kind"]
                     and revised["target"] == value["target"]
                     and revised["source_id"] == value["source_id"]
                     and revised["source_sha256"] == value["source_sha256"]
                     and revised["provenance"]["parent_revision_digest"] == revision_digest(value),
                     "receipt_revision_content_binding")
    else:
        _sha256(context.get("observation_id"), "receipt_context_observation")
        _require(receipt["observation_id"] == context["observation_id"],
                 "receipt_observation_binding")
        _require(receipt["operation_kind"] == context.get("operation_kind"),
                 "receipt_operation_binding")
        _require(receipt["source_sha256"] == context.get("source_sha256"),
                 "receipt_source_binding")
        _require(receipt["source_sha256"] is None
                 or receipt["source_sha256"] == value["source_sha256"],
                 "receipt_candidate_source_binding")
        _require(receipt["locator_digest"] == context.get("locator_digest"),
                 "receipt_locator_binding")


def _expected_attestation(receipt, comment_id):
    digest = hashlib.sha256(_canonical_bytes(receipt)).hexdigest()
    if receipt["kind"] == "CURATOR":
        return (
            "KNOWLEDGE_DECISION_ATTESTED "
            f"{receipt['candidate_id']} {receipt['revision_digest']} "
            f"{receipt['reservation_id']} {comment_id} {digest} "
            f"{receipt['run_id']} {receipt['run_attempt']} {receipt['job_id']}"
        )
    return (
        "KNOWLEDGE_MAINTENANCE_ATTESTED "
        f"{receipt['candidate_id']} {receipt['revision_digest']} "
        f"{receipt['observation_id']} {comment_id} {digest} "
        f"{receipt['run_id']} {receipt['run_attempt']} {receipt['job_id']}"
    )


def _authenticated_scheduler_run_title(run):
    title = run.get("display_title")
    created_at = run.get("created_at")
    match = re.fullmatch(
        r"Knowledge pipeline \[circleci-([0-9]{8})-1847z\]",
        title if isinstance(title, str) else "",
    )
    if match is None or not isinstance(created_at, str):
        return False
    try:
        day = datetime.strptime(match.group(1), "%Y%m%d").date()
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if created.tzinfo is None:
        return False
    start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc).replace(
        hour=18, minute=47,
    )
    return start <= created.astimezone(timezone.utc) < start + timedelta(minutes=30)


def _authenticate_run(receipt, comment_id, endpoint, authority):
    try:
        run = endpoint.get_run(receipt["run_id"])
    except Exception:
        raise ValueError("receipt_run_unavailable") from None
    _require(isinstance(run, dict), "receipt_run")
    _require(run.get("id") == receipt["run_id"]
             and isinstance(run.get("repository"), dict)
             and run["repository"].get("full_name") == authority["repository"]
             and isinstance(run.get("head_repository"), dict)
             and run["head_repository"].get("full_name") == authority["repository"],
             "receipt_run_repository")
    _require(run.get("head_branch") == "master"
             and run.get("head_sha") == receipt["master_sha"] == authority["master_sha"],
             "receipt_run_head")
    _require(run.get("path") == authority["workflow_path"]
             and run.get("workflow_id") == authority["workflow_id"], "receipt_run_workflow")
    _require(isinstance(run.get("event"), str)
             and run["event"] in {"schedule", "workflow_dispatch"}, "receipt_run_event")
    owner = authority["owner_login"]
    actor = run.get("actor")
    triggering_actor = run.get("triggering_actor")
    owner_run = (
        isinstance(actor, dict) and actor.get("login") == owner
        and isinstance(triggering_actor, dict)
        and triggering_actor.get("login") == owner
    )
    scheduler_run = (
        run.get("event") == "workflow_dispatch"
        and isinstance(actor, dict)
        and actor.get("login") == "agent-compass-scheduler[bot]"
        and isinstance(triggering_actor, dict)
        and triggering_actor.get("login") == "agent-compass-scheduler[bot]"
        and _authenticated_scheduler_run_title(run)
    )
    _require(owner_run or scheduler_run, "receipt_run_actor")
    _require(run.get("run_attempt") == receipt["run_attempt"]
              and type(run.get("run_attempt")) is int, "receipt_run_attempt")
    # A completed run attempt is immutable evidence. Re-read the run itself
    # above on every authentication, then let capable adapters reuse its exact
    # complete jobs/log evidence without sharing it across attempts.
    if receipt["kind"] == "MAINTENANCE" and run.get("status") == "in_progress":
        raise ValueError("receipt_run_pending")
    _require(run.get("status") == "completed", "receipt_run_attempt")
    try:
        read_jobs = getattr(endpoint, "get_receipt_attempt_jobs", None)
        if callable(read_jobs):
            jobs_page = read_jobs(receipt["run_id"], receipt["run_attempt"], run)
        else:
            jobs_page = endpoint.get_attempt_jobs(
                receipt["run_id"], receipt["run_attempt"],
            )
        jobs = jobs_page.get("jobs") if isinstance(jobs_page, dict) else None
    except Exception:
        raise ValueError("receipt_run_unavailable") from None
    _require(isinstance(jobs_page, dict) and isinstance(jobs, list)
             and type(jobs_page.get("total_count")) is int
             and jobs_page["total_count"] == len(jobs),
             "receipt_jobs_page")
    expected_job = authority.get("job_name", "curate")
    selected = [job for job in jobs if isinstance(job, dict) and job.get("name") == expected_job]
    _require(len(selected) == 1, "receipt_job_unique")
    job = selected[0]
    _require(job.get("id") == receipt["job_id"]
             and type(job.get("id")) is int, "receipt_job_id")
    expected_step = DECISION_STEP if receipt["kind"] == "CURATOR" else MAINTENANCE_STEP
    steps = job.get("steps")
    _require(isinstance(steps, list), "receipt_job_steps")
    matching_steps = [step for step in steps
                      if isinstance(step, dict) and step.get("name") == expected_step]
    _require(len(matching_steps) == 1, "receipt_step")
    if receipt["kind"] == "MAINTENANCE" and matching_steps[0].get("conclusion") in {
        "failure", "cancelled", "timed_out",
    }:
        # Negative execution evidence permits a fresh observation, never adoption.
        raise ValueError("receipt_step_failed")
    _require(matching_steps[0].get("conclusion") == "success", "receipt_step")
    try:
        # Reuse the exact jobs page fetched and validated above only within
        # this identity. Adapters without this method retain their log contract.
        cached_log = getattr(endpoint, "get_cached_receipt_step_log", None)
        log = (
            cached_log(
                receipt["run_id"], receipt["run_attempt"], receipt["job_id"],
                expected_step,
            )
            if callable(cached_log) else None
        )
        if log is None:
            scoped_log = getattr(endpoint, "get_receipt_step_log", None)
            if callable(scoped_log):
                log = scoped_log(
                    receipt["run_id"], receipt["run_attempt"], receipt["job_id"],
                    expected_step, jobs_page,
                )
            else:
                log = endpoint.get_step_log(
                    receipt["run_id"], receipt["run_attempt"], receipt["job_id"],
                    expected_step,
                )
    except Exception:
        raise ValueError("receipt_log_unavailable") from None
    _require(isinstance(log, str), "receipt_log")
    try:
        log_size = len(log.encode("utf-8"))
    except UnicodeError:
        raise ValueError("receipt_log") from None
    _require(log_size <= 1024 * 1024, "receipt_log")
    expected = _expected_attestation(receipt, comment_id)
    lines = log.splitlines()
    _require(sum(line == expected for line in lines) == 1, "receipt_attestation")
    cache_jobs = getattr(endpoint, "cache_authenticated_receipt_attempt_jobs", None)
    if callable(cache_jobs):
        cache_jobs(
            receipt["run_id"], receipt["run_attempt"], run, jobs_page,
        )
    cache_log = getattr(endpoint, "cache_authenticated_receipt_step_log", None)
    if callable(cache_log):
        cache_log(
            receipt["run_id"], receipt["run_attempt"], receipt["job_id"],
            expected_step, log, expected,
        )


def _read_bound_receipt(pointer, endpoint, authority):
    """Fresh comment and issue readback bound to the exact receipt digest."""
    _validate_authority(authority)
    _validate_pointer(pointer)
    issue_number = authority.get("issue_number") if isinstance(authority, dict) else None
    _require(pointer["issue_number"] == issue_number, "receipt_pointer_issue_binding")
    try:
        comment = endpoint.get_comment(pointer["issue_number"], pointer["comment_id"])
        issue = endpoint.get_issue(pointer["issue_number"])
    except Exception:
        raise ValueError("receipt_comment_unavailable") from None
    _comment_matches_authority(comment, pointer["issue_number"], authority)
    _require(isinstance(comment.get("id"), int)
             and comment["id"] == pointer["comment_id"], "receipt_pointer_comment_binding")
    _require(isinstance(issue, dict) and issue.get("number") == pointer["issue_number"]
             and issue.get("repository") == authority["repository"]
             and issue.get("url") == _authority_issue_url(authority, pointer["issue_number"]),
             "receipt_issue_binding")
    receipt = _parse_comment_body(comment.get("body"))
    digest = hashlib.sha256(_canonical_bytes(receipt)).hexdigest()
    _require(digest == pointer["receipt_sha256"], "receipt_pointer_digest_binding")
    return receipt


def _authenticate_readback(receipt, pointer, candidate, context, endpoint, authority):
    """Verify all authority and attestation bindings on the fresh readback."""
    _require(isinstance(context, dict), "receipt_context")
    _validate_receipt(receipt, authority)
    _validate_bindings(receipt, candidate, context, authority)
    _authenticate_run(receipt, pointer["comment_id"], endpoint, authority)
    return deepcopy(receipt)


def authenticate_receipt(
    pointer: ReceiptPointer,
    candidate: dict,
    context: dict,
    endpoint: object,
    authority: dict,
) -> DecisionReceipt | MaintenanceReceipt:
    """Return a receipt only after API identity, run, step, log, and bindings pass."""
    _require(isinstance(context, dict), "receipt_context")
    receipt = _read_bound_receipt(pointer, endpoint, authority)
    return _authenticate_readback(receipt, pointer, candidate, context, endpoint, authority)


def _receipt_from_comment(comment):
    if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
        return None
    try:
        return _parse_comment_body(comment["body"])
    except ValueError:
        return None


def _iter_receipt_comments(endpoint, issue_number):
    for page in range(1, MAX_RECEIPT_LOOKUP_PAGES + 1):
        try:
            comments = endpoint.find_comments(
                issue_number, RECEIPT_MARKER, MAX_RECEIPT_LOOKUP, page,
            )
        except Exception:
            raise ValueError("receipt_comments_unavailable") from None
        if not isinstance(comments, list) or len(comments) > MAX_RECEIPT_LOOKUP:
            raise ValueError("receipt_comments_unavailable")
        yield from comments
        if len(comments) < MAX_RECEIPT_LOOKUP:
            return
    raise ValueError("receipt_comments_incomplete")


def _historical_policy_binding(master_sha, endpoint):
    _git_sha(master_sha, "historical_receipt_master")
    try:
        binding = endpoint.committed_receipt_policy_binding(master_sha)
    except Exception:
        raise ValueError("historical_policy_unavailable") from None
    _require(isinstance(binding, dict) and set(binding) == {
        "workflow_blob_sha", "policy_identity",
    }, "historical_policy_unavailable")
    _git_sha(binding["workflow_blob_sha"], "historical_policy_unavailable")
    _sha256(binding["policy_identity"], "historical_policy_unavailable")
    return binding


def compatible_curator_receipt_context(master_sha, workflow_blob_sha, context, endpoint, authority):
    """Bind historical issuer identity only if the current semantic contract is unchanged.

    The current context, evidence and control epoch remain authoritative. This
    does not authenticate a receipt by itself; callers must still do so.
    """
    _require(context.get("master_sha") == authority["master_sha"]
             and context.get("workflow_blob_sha") == authority["workflow_blob_sha"]
             and context.get("control_epoch") == authority["control_epoch"],
             "receipt_current_authority")
    if master_sha != authority["master_sha"]:
        binding = _historical_policy_binding(master_sha, endpoint)
        _require(binding["policy_identity"] == context.get("policy_identity")
                 and binding["workflow_blob_sha"] == workflow_blob_sha
                 == authority["workflow_blob_sha"], "historical_policy_changed")
    else:
        _require(workflow_blob_sha == authority["workflow_blob_sha"], "receipt_workflow_context")
    old_context = {**context, "master_sha": master_sha,
                   "workflow_blob_sha": workflow_blob_sha}
    old_authority = {**authority, "master_sha": master_sha,
                     "workflow_blob_sha": workflow_blob_sha}
    return old_context, old_authority


def _authenticate_historical_curator(receipt, pointer, candidate, context, endpoint,
                                    authority, reservation):
    """Authenticate a completed historical effect; not necessarily an adoptable decision."""
    _require(receipt.get("kind") == "CURATOR" and isinstance(reservation, dict)
             and reservation.get("kind") == "curator"
             and reservation.get("status") in {"RESERVED", "CONSUMED"}
             and reservation.get("candidate_id") == candidate["candidate_id"]
             and reservation.get("reservation_id") == receipt.get("reservation_id")
             and reservation.get("provider") == receipt.get("provider")
             and reservation.get("model") == receipt.get("model"),
             "historical_reservation_binding")
    _require(context.get("master_sha") == authority["master_sha"]
             and context.get("workflow_blob_sha") == authority["workflow_blob_sha"]
             and context.get("control_epoch") == authority["control_epoch"],
             "receipt_current_authority")
    old_master = receipt.get("master_sha")
    _require(old_master != authority["master_sha"], "historical_receipt_master")
    _git_sha(old_master, "historical_receipt_master")
    _require(context.get("verified_evidence") == candidate["evidence"],
             "historical_evidence_binding")
    old_authority = _historical_maintenance_issuer(
        receipt, endpoint, authority,
    )
    # The old context digest is attested by the completed original run. It is
    # not treated as independently reconstructed current context. Exact
    # candidate revision, evidence, reservation, historical epoch and run proof
    # still have to pass the ordinary authenticator.
    old_context = {**context, "master_sha": old_master,
                   "workflow_blob_sha": old_authority["workflow_blob_sha"],
                   "control_epoch": old_authority["control_epoch"],
                   "policy_identity": old_authority["policy_identity"],
                   "context_digest": receipt.get("context_digest")}
    trusted = authenticate_receipt(pointer, candidate, old_context, endpoint, old_authority)
    compatible = (
        trusted["context_digest"] == context.get("context_digest")
        and trusted["policy_identity"] == context.get("policy_identity")
        and trusted["workflow_blob_sha"] == authority["workflow_blob_sha"]
        and trusted["control_epoch"] == authority["control_epoch"]
    )
    return trusted, "AUTHENTICATED" if compatible else "STALE_AUTHENTICATED"


def _recover_matching_receipt(candidate, query_id, context, endpoint, authority, *,
                              curator_only, reservation=None):
    try:
        _sha256(query_id, "receipt_recovery_id")
        issue_number = authority["issue_number"]
    except (ValueError, TypeError, KeyError):
        return {"status": "UNAVAILABLE"}

    saw_matching = False
    saw_other_revision = False
    saw_unusable = False
    authenticated = []
    try:
        comments = _iter_receipt_comments(endpoint, issue_number)
        for comment in comments:
            receipt = _receipt_from_comment(comment)
            if not isinstance(receipt, dict):
                continue
            if curator_only and receipt.get("kind") != "CURATOR":
                continue
            key = "reservation_id" if receipt.get("kind") == "CURATOR" else "observation_id"
            if receipt.get(key) != query_id:
                continue
            if curator_only and reservation is not None:
                # Untrusted receipt identity is a negative filter only. Never
                # fetch a historical tree for a different candidate/revision.
                if receipt.get("candidate_id") != candidate["candidate_id"]:
                    saw_matching = True
                    saw_unusable = True
                    continue
                receipt_revision = receipt.get("revision_digest")
                if receipt_revision != revision_digest(candidate):
                    if (reservation.get("status") == "CONSUMED"
                            and reservation.get("candidate_id") == candidate["candidate_id"]
                            and reservation.get("kind") == "curator"
                            and reservation.get("reservation_id") == query_id
                            and reservation.get("provider") == receipt.get("provider")
                            and reservation.get("model") == receipt.get("model")
                            and candidate["revision"] > 1
                            and (candidate["attempts"]["revision"] > 0
                                 or candidate["attempts"]["evidence"] > 0)
                            and isinstance(receipt_revision, str)
                            and SHA256_RE.fullmatch(receipt_revision)):
                        saw_other_revision = True
                    else:
                        saw_matching = True
                        saw_unusable = True
                    continue
            saw_matching = True
            comment_id = comment.get("id") if isinstance(comment, dict) else None
            if type(comment_id) is not int or comment_id <= 0:
                saw_unusable = True
                continue
            pointer = {
                "issue_number": issue_number,
                "comment_id": comment_id,
                "receipt_sha256": hashlib.sha256(_canonical_bytes(receipt)).hexdigest(),
            }
            try:
                if curator_only and reservation is not None \
                        and receipt.get("master_sha") != authority["master_sha"]:
                    trusted, status = _authenticate_historical_curator(
                        receipt, pointer, candidate, context, endpoint, authority, reservation,
                    )
                else:
                    trusted = authenticate_receipt(
                        pointer, candidate, context, endpoint, authority,
                    )
                    status = "AUTHENTICATED"
            except (ValueError, TypeError, KeyError) as exc:
                if str(exc).endswith("_unavailable"):
                    return {"status": "UNAVAILABLE"}
                saw_unusable = True
                continue
            authenticated.append((trusted, pointer, status))
            if len(authenticated) > 1:
                raise ValueError("duplicate_authenticated_receipts")
    except ValueError as exc:
        if str(exc) == "duplicate_authenticated_receipts":
            raise
        return {"status": "UNAVAILABLE"}
    if authenticated and (saw_unusable or saw_other_revision):
        return {"status": "CONFLICT"}
    if authenticated:
        receipt, pointer, status = authenticated[0]
        return {
            "status": status,
            "receipt": deepcopy(receipt),
            "pointer": pointer,
        }
    # OTHER_REVISION is not authenticated evidence. It can only exclude a
    # consumed non-current attempt from a current-revision pair count.
    # Any matching but unusable proof takes precedence over this filter.
    return {"status": "UNAUTHENTICATED" if saw_matching else
            "OTHER_REVISION" if saw_other_revision else "MISSING"}


def recover_receipt(
    candidate: dict,
    reservation_or_observation_id: str,
    context: dict,
    endpoint: object,
    authority: dict,
) -> DecisionReceipt | MaintenanceReceipt | None:
    """Find and authenticate a bounded, complete set of matching receipt pages."""
    result = _recover_matching_receipt(
        candidate, reservation_or_observation_id, context, endpoint, authority,
        curator_only=False,
    )
    if result["status"] != "AUTHENTICATED":
        return None
    return result["receipt"]


def recover_receipt_with_pointer(
    candidate: dict,
    reservation_id: str,
    context: dict,
    endpoint: object,
    authority: dict,
    *,
    reservation: dict | None = None,
) -> dict:
    """Recover current proof or, with a durable attempt, authenticate historical effects."""
    return _recover_matching_receipt(
        candidate, reservation_id, context, endpoint, authority, curator_only=True,
        reservation=reservation,
    )


def _historical_maintenance_issuer(receipt, endpoint, current_authority):
    """Rebuild an issuer-only authority from the receipt's committed history."""
    reader = getattr(endpoint, "committed_maintenance_issuer_binding", None)
    if not callable(reader):
        raise ValueError("historical_issuer_unavailable")
    try:
        binding = reader(receipt["master_sha"])
    except Exception:
        raise ValueError("historical_issuer_unavailable") from None
    required = {
        "control_epoch", "writer_authority", "pipeline_mode",
        "workflow_blob_sha", "policy_identity",
    }
    _require(isinstance(binding, dict) and set(binding) == required,
             "historical_issuer_unavailable")
    _positive_int(binding["control_epoch"], "historical_issuer_unavailable")
    _git_sha(binding["workflow_blob_sha"], "historical_issuer_unavailable")
    _sha256(binding["policy_identity"], "historical_issuer_unavailable")
    _require(binding["writer_authority"] == "pipeline"
             and binding["pipeline_mode"] in {"assisted", "autonomous"},
             "historical_issuer_unavailable")
    _require(receipt.get("control_epoch") == binding["control_epoch"]
             and receipt.get("workflow_blob_sha") == binding["workflow_blob_sha"]
             and receipt.get("policy_identity") == binding["policy_identity"],
             "historical_issuer_mismatch")
    return {
        **current_authority,
        "master_sha": receipt["master_sha"],
        "workflow_blob_sha": binding["workflow_blob_sha"],
        "control_epoch": binding["control_epoch"],
        "policy_identity": binding["policy_identity"],
    }


def recover_maintenance_receipt_for_candidate(
    candidate: dict,
    context: dict,
    endpoint: object,
    authority: dict,
) -> dict:
    """Find a durable Maintenance receipt for one candidate and re-authenticate it.

    Maintenance candidates do not have a reservation row, and their observation
    exists only in the attested receipt. Search is bounded by the same receipt
    pagination contract as semantic recovery. Current candidate, Evidence,
    Context, Policy and authority bindings are supplied by the caller; only
    observation fields absent from durable candidate state are reconstructed
    from the API-attested receipt itself.
    """
    try:
        value = validate_candidate(candidate)
        _validate_authority(authority)
        issue_number = authority["issue_number"]
        if not isinstance(context, dict):
            raise ValueError("receipt_context")
    except (ValueError, TypeError, KeyError):
        return {"status": "UNAVAILABLE"}

    authenticated = []
    stale_authenticated = []
    failed_steps = 0
    pending_matches = 0
    unresolved_matches = 0
    saw_matching = False
    try:
        comments = _iter_receipt_comments(endpoint, issue_number)
        for comment in comments:
            receipt = _receipt_from_comment(comment)
            if not isinstance(receipt, dict) \
                    or receipt.get("kind") != "MAINTENANCE" \
                    or receipt.get("candidate_id") != value["candidate_id"]:
                continue
            saw_matching = True
            comment_id = comment.get("id") if isinstance(comment, dict) else None
            if type(comment_id) is not int or comment_id <= 0:
                unresolved_matches += 1
                continue
            pointer = {
                "issue_number": issue_number,
                "comment_id": comment_id,
                "receipt_sha256": hashlib.sha256(
                    _canonical_bytes(receipt),
                ).hexdigest(),
            }
            evidence = context.get("verified_evidence", value["evidence"])
            if not isinstance(evidence, list):
                unresolved_matches += 1
                continue
            bound_context = deepcopy(context)
            bound_context.update({
                "verified_evidence": deepcopy(evidence),
                "evidence_digest": context.get(
                    "evidence_digest",
                    hashlib.sha256(_canonical_bytes(evidence)).hexdigest(),
                ),
                "verified_prior_decision_pointer": deepcopy(
                    receipt.get("prior_decision_pointer"),
                ),
                "observation_id": receipt.get("observation_id"),
                "operation_kind": receipt.get("operation_kind"),
                "source_sha256": receipt.get("source_sha256"),
                "locator_digest": receipt.get("locator_digest"),
            })
            try:
                fresh = _read_bound_receipt(pointer, endpoint, authority)
            except (ValueError, TypeError, KeyError) as exc:
                if str(exc).endswith("_unavailable"):
                    return {"status": "UNAVAILABLE"}
                unresolved_matches += 1
                continue
            # A different master cannot satisfy current authority. Choose
            # historical authority only from this fresh digest-bound readback.
            old_master = fresh.get("master_sha")
            historical = isinstance(old_master, str) and old_master != authority["master_sha"]
            selected_authority = authority
            selected_context = bound_context
            if historical:
                selected_authority = _historical_maintenance_issuer(
                    fresh, endpoint, authority,
                )
                selected_context = {
                    **bound_context, "master_sha": old_master,
                    "workflow_blob_sha": selected_authority["workflow_blob_sha"],
                    "control_epoch": selected_authority["control_epoch"],
                    "context_digest": fresh.get("context_digest"),
                    "policy_identity": selected_authority["policy_identity"],
                }
            try:
                trusted = _authenticate_readback(
                    fresh, pointer, value, selected_context, endpoint, selected_authority,
                )
            except (ValueError, TypeError, KeyError) as exc:
                if str(exc).endswith("_unavailable"):
                    return {"status": "UNAVAILABLE"}
                if str(exc) == "receipt_step_failed":
                    failed_steps += 1
                elif str(exc) == "receipt_run_pending":
                    pending_matches += 1
                else:
                    unresolved_matches += 1
                continue
            if historical:
                stale_authenticated.append(trusted)
                continue
            observation = {
                "observation_id": trusted["observation_id"],
                "source_id": value["source_id"],
                "operation_kind": trusted["operation_kind"],
                "fetch_status": trusted["fetch_status"],
                "source_sha256": trusted["source_sha256"],
                "locator_digest": trusted["locator_digest"],
                "prior_decision_pointer": deepcopy(
                    trusted["prior_decision_pointer"],
                ),
                "reason": trusted["reason"],
            }
            authenticated.append((trusted, pointer, observation))
            if len(authenticated) > 1:
                return {"status": "CONFLICT"}
    except (ValueError, TypeError, KeyError):
        return {"status": "UNAVAILABLE"}
    # Distinct historical masters can have completed re-observations.
    # They authorize no current adoption; same-master duplicates still conflict.
    stale_masters = [receipt["master_sha"] for receipt in stale_authenticated]
    if not authenticated and len(stale_masters) != len(set(stale_masters)):
        return {"status": "CONFLICT"}
    if authenticated:
        receipt, pointer, observation = authenticated[0]
        return {
            "status": "AUTHENTICATED",
            "receipt": deepcopy(receipt),
            "pointer": deepcopy(pointer),
            "observation": deepcopy(observation),
        }
    if pending_matches:
        # Pending execution is neither authenticated nor certified stale/failed.
        # Do not reobserve or reissue while the producing run is still active.
        return {"status": "PENDING_ATTESTATION"}
    if stale_authenticated and not unresolved_matches:
        return {"status": "STALE_MASTER"}
    if failed_steps and not unresolved_matches:
        return {"status": "FAILED_STEP"}
    return {"status": "UNAUTHENTICATED" if saw_matching else "MISSING"}
