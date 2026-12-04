"""Evidence-bound, fail-closed policy for authenticated knowledge decisions."""
from __future__ import annotations

import copy
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import compass
from knowledge_types import (
    CandidateType,
    DecisionReceipt,
    Disposition,
    MaintenanceReceipt,
    OperationKind,
    SemanticRisk,
    canonical,
    revision_digest,
    validate_candidate,
)


ROOT = Path(__file__).resolve().parent
POLICY_PATH = ROOT / "registry" / "knowledge-policy.json"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
_CURATOR_FIELDS = frozenset(DecisionReceipt.__annotations__)
_MAINTENANCE_FIELDS = frozenset(MaintenanceReceipt.__annotations__)
_POLICY_KEYS = frozenset({
    "schema_version", "risk_order", "categories", "category_placements",
    "minimum_risk_by_category", "high_risk_configuration_kinds",
    "high_risk_terms_en", "high_risk_terms_ja", "maintenance_fields",
    "forbidden_candidate_placements",
})


def _load_policy() -> dict:
    try:
        value = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise ValueError("policy_unavailable") from None
    if not isinstance(value, dict) or set(value) != _POLICY_KEYS \
            or type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("policy_shape")
    if value["risk_order"] != ["LOW", "MODERATE", "HIGH", "INVALID"]:
        raise ValueError("policy_risk_order")
    if not isinstance(value["categories"], list) \
            or len(value["categories"]) != len(set(value["categories"])):
        raise ValueError("policy_categories")
    categories = set(value["categories"])
    placements = value["category_placements"]
    if not isinstance(placements, dict) or set(placements) != categories:
        raise ValueError("policy_placements")
    for row in placements.values():
        if not isinstance(row, dict) or set(row) not in (
            {"placement"}, {"placement", "configuration_kind"},
        ):
            raise ValueError("policy_placement")
        if row["placement"] not in {"author-guidance", "configuration"}:
            raise ValueError("policy_placement")
        if row["placement"] == "configuration" and row.get("configuration_kind") not in {
            "api-or-runtime", "integration",
        }:
            raise ValueError("policy_configuration_kind")
    if not isinstance(value["minimum_risk_by_category"], dict) \
            or not set(value["minimum_risk_by_category"]) <= categories \
            or any(risk not in SemanticRisk._value2member_map_
                   for risk in value["minimum_risk_by_category"].values()):
        raise ValueError("policy_minimum_risk")
    for field in (
        "high_risk_configuration_kinds", "high_risk_terms_en",
        "high_risk_terms_ja", "maintenance_fields",
        "forbidden_candidate_placements",
    ):
        if not isinstance(value[field], list) \
                or not all(isinstance(item, str) and item for item in value[field]):
            raise ValueError("policy_list")
    return value


def placement_for_category(category: str) -> dict:
    policy = _load_policy()
    if category not in policy["category_placements"]:
        raise ValueError("unknown_practice_category")
    return copy.deepcopy(policy["category_placements"][category])


def _result(risk: str, disposition: str, reason: str) -> dict:
    return {"risk": risk, "disposition": disposition, "reason": reason}


def _hash(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _valid_pointer(pointer, decision) -> bool:
    try:
        receipt_hash = _hash(decision)
    except (TypeError, ValueError):
        return False
    return (
        isinstance(pointer, dict)
        and set(pointer) == {"issue_number", "comment_id", "receipt_sha256"}
        and type(pointer["issue_number"]) is int and pointer["issue_number"] > 0
        and type(pointer["comment_id"]) is int and pointer["comment_id"] > 0
        and isinstance(pointer["receipt_sha256"], str)
        and _SHA256.fullmatch(pointer["receipt_sha256"]) is not None
        and pointer["receipt_sha256"] == receipt_hash
    )


def _authenticated_receipt(candidate, result, context):
    if not isinstance(result, dict) or result.get("authenticated") is not True:
        return None, "receipt_missing"
    decision = result.get("decision")
    pointer = result.get("pointer")
    if not isinstance(decision, dict):
        return None, "receipt_invalid"
    kind = decision.get("kind")
    expected = _CURATOR_FIELDS if kind == "CURATOR" else (
        _MAINTENANCE_FIELDS if kind == "MAINTENANCE" else None
    )
    if expected is None or set(decision) != expected or not _valid_pointer(pointer, decision):
        return None, "receipt_invalid"

    bindings = {
        "candidate_id": candidate["candidate_id"],
        "revision_digest": revision_digest(candidate),
        "evidence_digest": context.get("evidence_digest"),
        "context_digest": context.get("context_digest"),
        "policy_identity": context.get("policy_identity"),
    }
    for field, expected_value in bindings.items():
        if decision.get(field) != expected_value:
            return None, "receipt_binding_mismatch"
    evidence = context.get("verified_evidence")
    if not isinstance(evidence, list) or evidence != candidate["evidence"] \
            or context.get("evidence_digest") != _hash(evidence):
        return None, "verified_evidence_mismatch"
    for field in ("evidence_digest", "context_digest", "policy_identity"):
        if not isinstance(context.get(field), str) \
                or _SHA256.fullmatch(context[field]) is None:
            return None, "receipt_binding_mismatch"
    for field in ("master_sha", "workflow_blob_sha"):
        if not isinstance(context.get(field), str) \
                or _GIT_SHA.fullmatch(context[field]) is None \
                or decision.get(field) != context[field]:
            return None, "receipt_authority_mismatch"
    if type(context.get("control_epoch")) is not int \
            or context["control_epoch"] <= 0 \
            or decision.get("control_epoch") != context["control_epoch"]:
        return None, "receipt_authority_mismatch"

    if kind == "CURATOR":
        if type(decision.get("schema_version")) is not int \
                or decision["schema_version"] != 1 \
                or not isinstance(decision.get("verdict"), str) \
                or decision["verdict"] not in {
                    "ADOPT", "REJECT", "OWNER_REQUIRED", "REVISE", "NEED_EVIDENCE",
                } \
                or not isinstance(decision.get("semantic_risk"), str) \
                or decision["semantic_risk"] not in SemanticRisk._value2member_map_:
            return None, "receipt_invalid"
    else:
        if type(decision.get("schema_version")) is not int \
                or decision["schema_version"] != 1 \
                or not isinstance(decision.get("operation_kind"), str) \
                or decision["operation_kind"] not in {
                    "SUPPRESS", "REFRESH", "RESTORE",
                }:
            return None, "receipt_invalid"
        prior = decision.get("prior_decision_pointer")
        if prior is not None and (
            not isinstance(prior, dict)
            or prior.get("issue_number") != pointer["issue_number"]
        ):
            return None, "receipt_invalid"
    return decision, None


def _safe_registered_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname \
                or parsed.username is not None or parsed.password is not None \
                or parsed.port not in (None, 443):
            return False
        compass.safe_url(url, {parsed.hostname})
        return True
    except (ValueError, TypeError):
        return False


def _verify_evidence(candidate, context):
    evidence = candidate["evidence"]
    if not evidence:
        return "evidence_missing"
    sources = context.get("sources")
    snapshots = context.get("source_snapshots")
    if not isinstance(sources, dict) or not isinstance(snapshots, dict):
        return "evidence_context_missing"
    for item in evidence:
        source_id = item["source_id"]
        source = sources.get(source_id)
        snapshot = snapshots.get(source_id)
        if not isinstance(source, dict) or source.get("id") != source_id \
                or not _safe_registered_url(source.get("url")):
            return "untrusted_endpoint"
        source_target = source.get("target")
        if not isinstance(source_target, str) \
                or source_target not in {"common", candidate["target"]}:
            return "source_target_mismatch"
        if not isinstance(snapshot, dict):
            return "evidence_snapshot_missing"
        final_url = snapshot.get("final_url")
        if not _safe_registered_url(final_url) or final_url != source["url"]:
            return "untrusted_endpoint"
        content = snapshot.get("normalized_content")
        if not isinstance(content, str) or type(snapshot.get("complete")) is not bool:
            return "evidence_snapshot_invalid"
        try:
            current_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        except UnicodeError:
            return "evidence_snapshot_invalid"
        if snapshot.get("sha256") != current_hash:
            return "evidence_snapshot_changed"
        if snapshot["complete"] is not True:
            return "evidence_incomplete"
        if item["source_sha256"] != current_hash:
            return "evidence_snapshot_changed"
        locator = item["locator"]
        if locator["unit"] != "unicode-codepoint":
            return "evidence_locator_unsupported"
        start, end = locator["start"], locator["end"]
        if end > len(content):
            return "evidence_locator_invalid"
        excerpt = content[start:end]
        if hashlib.sha256(excerpt.encode("utf-8")).hexdigest() != locator["excerpt_sha256"]:
            return "evidence_locator_invalid"
    if candidate["source_id"] not in {item["source_id"] for item in evidence}:
        return "primary_evidence_missing"
    primary = snapshots.get(candidate["source_id"])
    if candidate["source_sha256"] != primary.get("sha256"):
        return "evidence_snapshot_changed"
    return None


def _practice_record(candidate, context):
    kind = candidate["type"]
    proposed = candidate["proposed"]
    practices = context.get("practices")
    if not isinstance(practices, dict):
        return None, "practice_context_missing"
    if kind == "PRACTICE_ADD":
        if candidate["expected_record_digest"] is not None \
                or "practice_id" in proposed:
            return None, "unexpected_prior_record"
        return None, None
    if kind not in {"PRACTICE_UPDATE", "PRACTICE_RETIRE"}:
        return None, "unsupported_candidate_type"
    practice_id = proposed.get("practice_id")
    if not isinstance(practice_id, str) or practice_id not in practices:
        return None, "prior_record_missing"
    record = practices[practice_id]
    if not isinstance(record, dict) or record.get("id") != practice_id \
            or record.get("target") != candidate["target"]:
        return None, "prior_record_identity_mismatch"
    try:
        record_digest = _hash(record)
    except (TypeError, ValueError):
        return None, "prior_record_invalid"
    if candidate["expected_record_digest"] is None \
            or candidate["expected_record_digest"] != record_digest:
        return None, "prior_record_changed"
    return record, None


def _duplicate(candidate, context, current):
    if candidate["type"] == "PRACTICE_ADD":
        excluding = set()
    else:
        excluding = {candidate["proposed"].get("practice_id")}
    for key, row in context.get("practices", {}).items():
        if key in excluding or row.get("target") != candidate["target"]:
            continue
        if row.get("en") == candidate["proposed"].get("en") \
                or row.get("ja") == candidate["proposed"].get("ja"):
            return True
    return False


def _deterministic_risk(candidate, record, context, policy):
    risk = candidate["risk"]
    category = candidate["proposed"].get(
        "category", record.get("category") if record is not None else None,
    )
    if category not in policy["categories"]:
        return "INVALID"
    minimum = policy["minimum_risk_by_category"].get(category, "LOW")
    if policy["risk_order"].index(minimum) > policy["risk_order"].index(risk):
        risk = minimum
    proposed = candidate["proposed"]
    if proposed.get("configuration_kind") in policy["high_risk_configuration_kinds"]:
        risk = "HIGH"
    text = " ".join(
        str(proposed.get(field, ""))
        for field in ("en", "ja", "scope")
    )
    lowered = text.casefold()
    if any(marker.casefold() in lowered for marker in policy["high_risk_terms_en"]) \
            or any(marker in text for marker in policy["high_risk_terms_ja"]):
        risk = "HIGH"
    conflicts = context.get("conflicts", [])
    if conflicts:
        if not isinstance(conflicts, list):
            return "INVALID"
        risk = "HIGH"
    if record is not None and proposed.get("scope") != record.get("scope"):
        old_scope = str(record.get("scope", "")).casefold()
        new_scope = str(proposed.get("scope", "")).casefold()
        broadening = ("all", "every", "any", "unrestricted", "全て", "すべて", "無制限")
        if any(marker in new_scope and marker not in old_scope for marker in broadening):
            risk = "HIGH"
    return risk


def _practice_shape(candidate, policy):
    proposed = candidate["proposed"]
    kind = candidate["type"]
    if kind == "PRACTICE_RETIRE":
        if set(proposed) != {"practice_id", "status"} \
                or proposed.get("status") not in {"deprecated", "superseded"}:
            return "retirement_shape"
        return None
    allowed = {"category", "status", "en", "ja", "scope", "practice_id",
               "placement", "configuration_kind"}
    required = {"category", "status", "en", "ja", "scope"}
    if not required <= set(proposed) or not set(proposed) <= allowed:
        return "practice_shape"
    if kind == "PRACTICE_ADD" and "practice_id" in proposed \
            or kind == "PRACTICE_UPDATE" and "practice_id" not in proposed:
        return "practice_identity_shape"
    if proposed["status"] not in {"recommended", "conditional", "discouraged"}:
        return "practice_status"
    category = proposed["category"]
    placement = policy["category_placements"].get(category)
    if placement is None:
        return "practice_category"
    if proposed.get("placement") in policy["forbidden_candidate_placements"]:
        return "standing_instruction_unsupported"
    if "placement" in proposed and proposed["placement"] != placement["placement"]:
        return "placement_not_policy_selected"
    if "configuration_kind" in proposed \
            and proposed["configuration_kind"] != placement.get("configuration_kind"):
        return "configuration_kind_not_policy_selected"
    return None


def _maintenance_assessment(candidate, receipt, context, policy):
    operation = candidate["operation_kind"]
    if candidate["type"] != "SELECTION_EVIDENCE_UPDATE" \
            or operation not in {"SUPPRESS", "REFRESH", "RESTORE"} \
            or receipt.get("operation_kind") != operation:
        return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_scope_unsupported")
    proposed = candidate["proposed"]
    if not isinstance(proposed, dict) or not set(proposed) \
            or not set(proposed) <= set(policy["maintenance_fields"]):
        return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_semantic_change")
    source_hash = candidate["source_sha256"]
    locator_digest = _hash(candidate["evidence"]) if source_hash is not None else None
    if receipt.get("locator_digest") != locator_digest \
            or receipt.get("source_sha256") != source_hash:
        return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_binding_mismatch")
    pointer = receipt.get("prior_decision_pointer")
    if source_hash is None:
        if operation != "SUPPRESS" or pointer is not None or candidate["evidence"]:
            return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_prior_proof_missing")
    elif pointer is None or pointer != context.get("verified_prior_decision_pointer"):
        return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_prior_proof_missing")

    for field in ("checked", "expires", "inspected", "reviewed"):
        if field in proposed:
            value = proposed[field]
            try:
                parsed = date.fromisoformat(value) if isinstance(value, str) else None
            except ValueError:
                parsed = None
            if parsed is None or parsed.isoformat() != value:
                return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_date_invalid")
    if "last_attempt_at" in proposed:
        value = proposed["last_attempt_at"]
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) \
                if isinstance(value, str) else None
        except ValueError:
            parsed = None
        if parsed is None or parsed.tzinfo is None or not value.endswith("Z"):
            return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_date_invalid")

    fetch_status = receipt.get("fetch_status")
    if operation == "SUPPRESS":
        state = proposed.get("state")
        allowed_states = {
            "UNAVAILABLE": {"UNAVAILABLE", "STALE", "SUPPRESSED"},
            "INCOMPLETE": {"UNAVAILABLE", "STALE", "SUPPRESSED"},
            "STALE": {"STALE", "SUPPRESSED"},
            "VERIFIED_CHANGED": {"STALE", "SUPPRESSED"},
            "VERIFIED_WITHDRAWN": {"WITHDRAWN", "SUPPRESSED"},
            "WITHDRAWN": {"WITHDRAWN", "SUPPRESSED"},
            "SUPPRESSED": {"SUPPRESSED"},
        }
        if state not in allowed_states.get(fetch_status, set()):
            return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_suppression_unverified")
        return _result(candidate["risk"], "READY", "verified_suppression")

    if fetch_status != "VERIFIED_UNCHANGED":
        return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_refresh_unverified")
    if operation == "RESTORE" and proposed.get("state") != "ACTIVE":
        return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_restore_state")
    if operation == "REFRESH" and "state" in proposed:
        return _result(candidate["risk"], "OWNER_REQUIRED", "maintenance_refresh_state")
    evidence_error = _verify_evidence(candidate, context)
    if evidence_error is not None:
        disposition = "RECOVERABLE" if evidence_error.startswith("evidence_") else "OWNER_REQUIRED"
        return _result(candidate["risk"], disposition, evidence_error)
    return _result(candidate["risk"], "READY", "verified_unchanged_refresh")


def assess(candidate: dict, receipt: dict, context: dict) -> dict:
    """Assess one candidate using the authenticated T3 result and trusted snapshots.

    ``receipt`` is the T3 result wrapper, not a raw self-asserted receipt:
    it must contain ``authenticated=True``, the exact Decision/Maintenance
    receipt in ``decision``, and the API pointer in ``pointer``.
    """
    try:
        value = validate_candidate(candidate)
    except (ValueError, TypeError, KeyError):
        return _result("INVALID", "REJECTED", "candidate_invalid")
    if not isinstance(context, dict):
        return _result(value["risk"], "OWNER_REQUIRED", "context_invalid")
    decision, proof_error = _authenticated_receipt(value, receipt, context)
    if decision is None:
        disposition = "RECOVERABLE" if proof_error == "receipt_missing" else "OWNER_REQUIRED"
        return _result(value["risk"], disposition, proof_error or "receipt_invalid")
    try:
        policy = _load_policy()
    except ValueError:
        return _result("INVALID", "OWNER_REQUIRED", "policy_invalid")
    if decision["kind"] == "MAINTENANCE":
        return _maintenance_assessment(value, decision, context, policy)

    risk = decision["semantic_risk"]
    if policy["risk_order"].index(value["risk"]) > policy["risk_order"].index(risk):
        risk = value["risk"]
    if decision["semantic_risk"] == "INVALID":
        return _result("INVALID", "REJECTED", "semantic_invalid")
    targets = context.get("targets")
    target = targets.get(value["target"]) if isinstance(targets, dict) else None
    if not isinstance(target, dict) or target.get("kind") not in {
        "common", "harness", "family", "model",
    } or not isinstance(target.get("name"), str) or not target["name"].strip():
        return _result("INVALID", "REJECTED", "untrusted_target")
    evidence_error = _verify_evidence(value, context)
    if evidence_error == "untrusted_endpoint" or evidence_error in {
        "source_target_mismatch", "evidence_snapshot_invalid",
    }:
        return _result("INVALID", "REJECTED", evidence_error)
    if evidence_error is not None:
        disposition = "RECOVERABLE" if evidence_error.startswith("evidence_") \
            or evidence_error in {"primary_evidence_missing"} else "OWNER_REQUIRED"
        return _result(risk, disposition, evidence_error)

    if value["type"] not in {
        CandidateType.PRACTICE_ADD, CandidateType.PRACTICE_UPDATE,
        CandidateType.PRACTICE_RETIRE,
    }:
        return _result(risk, "OWNER_REQUIRED", "domain_not_implemented")
    record, record_error = _practice_record(value, context)
    if record_error is not None:
        return _result(risk, "OWNER_REQUIRED", record_error)
    deterministic = _deterministic_risk(value, record, context, policy)
    if policy["risk_order"].index(deterministic) > policy["risk_order"].index(risk):
        risk = deterministic
    if risk == "INVALID":
        return _result(risk, "REJECTED", "deterministic_invalid")
    shape_error = _practice_shape(value, policy)
    if shape_error is not None:
        return _result(risk, "OWNER_REQUIRED", shape_error)
    if value["type"] != "PRACTICE_RETIRE" and _duplicate(value, context, record):
        return _result(risk, "DUPLICATE", "duplicate_practice")

    verdict = decision["verdict"]
    if verdict == "REJECT":
        return _result(risk, "REJECTED", "curator_rejected")
    if verdict == "OWNER_REQUIRED":
        return _result(risk, "OWNER_REQUIRED", "curator_owner_required")
    if risk == "HIGH":
        return _result(risk, "OWNER_REQUIRED", "high_risk")
    if verdict in {"REVISE", "NEED_EVIDENCE"}:
        return _result(risk, "RECOVERABLE", "exact_recuration_required")
    if verdict != "ADOPT":
        return _result(risk, "OWNER_REQUIRED", "verdict_unusable")
    if value["state"] != "CURATED":
        return _result(risk, "OWNER_REQUIRED", "candidate_not_curated")
    return _result(risk, "READY", "authenticated_adopt")
