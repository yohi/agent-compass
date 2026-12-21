"""Deterministic, evidence-bound batch planning and ordinary merge validation."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import date

import auto_adoption
import knowledge_domains
from knowledge_state import (
    authenticate_receipt, compatible_curator_receipt_context, validate_receipt_authority,
    retirement_approval_text, semantic_recovery_approval_text,
)
from knowledge_types import canonical, revision_digest, validate_candidate


MAX_BATCH_CANDIDATES = 25
_DATA_PATHS = {
    "registry/sources.json",
    "registry/targets.json",
    "registry/practices.json",
    "registry/generation.json",
    "registry/audit.json",
    "registry/model-selection.json",
    "docs/BEST_PRACTICES.md",
}
_RECEIPT_PATH = re.compile(r"adoptions/[0-9a-f]{64}\.json\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
_BATCH_STATE_ITEM_FIELDS = frozenset({
    "candidate_id", "receipt_pointer", "receipt_sha256", "revision_digest",
    "evidence_digest", "context_digest", "policy_identity", "decision_kind",
    "receipt_master_sha", "receipt_workflow_blob_sha",
})
_REPLAN_ITEM_FIELDS = frozenset({
    "revision_digest", "receipt_sha256", "evidence_digest", "context_digest",
    "policy_identity", "receipt_master_sha", "receipt_workflow_blob_sha",
})
_SHARED_CONTEXT_FIELDS = (
    "registry_sha256", "sources", "targets", "practices", "generation",
    "audit", "selection_registry", "source_snapshots", "conflicts",
    "today_utc", "context_digest", "policy_identity", "master_sha",
    "workflow_blob_sha", "control_epoch",
)


def shared_context_complete(context: dict) -> bool:
    """Check the required canonical registry and evidence snapshot envelope."""
    if not isinstance(context, dict) or not set(_SHARED_CONTEXT_FIELDS) <= set(context):
        return False
    for field in (
        "registry_sha256", "context_digest", "policy_identity",
    ):
        if not isinstance(context.get(field), str) \
                or not _SHA256.fullmatch(context[field]):
            return False
    for field in ("master_sha", "workflow_blob_sha"):
        if not isinstance(context.get(field), str) \
                or not _GIT_SHA.fullmatch(context[field]):
            return False
    if type(context.get("control_epoch")) is not int \
            or context["control_epoch"] < 1:
        return False
    if any(not isinstance(context.get(field), dict) for field in (
        "sources", "targets", "practices", "generation", "audit",
        "selection_registry", "source_snapshots",
    )) or not isinstance(context.get("conflicts"), list):
        return False
    today = context.get("today_utc")
    if not isinstance(today, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", today):
        return False
    try:
        date.fromisoformat(today)
    except ValueError:
        return False
    for source_id, snapshot in context["source_snapshots"].items():
        if not isinstance(source_id, str) or not source_id \
                or not isinstance(snapshot, dict) \
                or set(snapshot) != {
                    "sha256", "normalized_content", "complete", "final_url",
                } \
                or not isinstance(snapshot.get("normalized_content"), str) \
                or type(snapshot.get("complete")) is not bool \
                or not isinstance(snapshot.get("final_url"), str) \
                or not snapshot["final_url"] \
                or not isinstance(snapshot.get("sha256"), str) \
                or not _SHA256.fullmatch(snapshot["sha256"]) \
                or _sha256(snapshot["normalized_content"].encode("utf-8")) \
                != snapshot["sha256"]:
            return False
    return True


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _candidate_context(context: dict, candidate_id: str) -> dict:
    result = copy.deepcopy(context)
    bindings = context.get("candidate_contexts", {})
    binding = bindings.get(candidate_id) if isinstance(bindings, dict) else None
    if isinstance(binding, dict):
        for field in (
            "verified_evidence", "evidence_digest", "context_digest",
            "policy_identity", "master_sha", "workflow_blob_sha",
            "control_epoch", "source_snapshots", "conflicts",
        ):
            if field in binding:
                result[field] = copy.deepcopy(binding[field])
    return result


def _group_priority(group: list[dict]) -> tuple[int, str]:
    protective = any(
        item["type"] in {"SELECTION_EVIDENCE_UPDATE", "SOURCE_UPDATE"}
        and item["operation_kind"] == "SUPPRESS"
        for item in group
    )
    return (0 if protective else 1, min(item["candidate_id"] for item in group))


def _record_digests(before: dict, after: dict) -> dict:
    result = {}
    for practice_id in sorted(set(before) | set(after)):
        old, new = before.get(practice_id), after.get(practice_id)
        if old == new:
            continue
        result[practice_id] = {
            "before": None if old is None else _sha256(canonical(old)),
            "after": None if new is None else _sha256(canonical(new)),
        }
    return result


def _all_record_digests(before: dict, after: dict) -> dict:
    """Digest changed records across every registry materialized by a batch."""
    result = _record_digests(
        before.get("practices")
        if isinstance(before.get("practices"), dict) else {},
        after.get("practices")
        if isinstance(after.get("practices"), dict) else {},
    )
    tables = (
        ("sources", "registry/sources.json"),
        ("targets", "registry/targets.json"),
    )
    for field, namespace in tables:
        old, new = before.get(field, {}), after.get(field, {})
        if not isinstance(old, dict) or not isinstance(new, dict):
            continue
        for ident in sorted(set(old) | set(new)):
            if old.get(ident) == new.get(ident):
                continue
            result[f"{namespace}#{ident}"] = {
                "before": None if ident not in old else _sha256(canonical(old[ident])),
                "after": None if ident not in new else _sha256(canonical(new[ident])),
            }

    for field in ("sources", "models", "tasks", "benchmarks", "evidence", "evaluations"):
        old_registry = before.get("selection_registry")
        new_registry = after.get("selection_registry")
        old_rows = old_registry.get(field, []) if isinstance(old_registry, dict) else []
        new_rows = new_registry.get(field, []) if isinstance(new_registry, dict) else []
        if not isinstance(old_rows, list) or not isinstance(new_rows, list):
            continue
        old = {row["id"]: row for row in old_rows if isinstance(row, dict)
               and isinstance(row.get("id"), str)}
        new = {row["id"]: row for row in new_rows if isinstance(row, dict)
               and isinstance(row.get("id"), str)}
        for ident in sorted(set(old) | set(new)):
            if old.get(ident) == new.get(ident):
                continue
            result[f"registry/model-selection.json#{field}/{ident}"] = {
                "before": None if ident not in old else _sha256(canonical(old[ident])),
                "after": None if ident not in new else _sha256(canonical(new[ident])),
            }
    return dict(sorted(result.items()))


def _updated_context(context: dict, files: dict[str, bytes]) -> dict:
    working = copy.deepcopy(context)
    for path, field in (
        ("registry/sources.json", "sources"),
        ("registry/targets.json", "targets"),
        ("registry/practices.json", "practices"),
        ("registry/generation.json", "generation"),
        ("registry/audit.json", "audit"),
    ):
        if path in files:
            parsed = json.loads(files[path].decode("utf-8"))
            if field == "practices":
                working[field] = {row["id"]: row for row in parsed}
            elif field in {"sources", "targets"}:
                working[field] = {row["id"]: row for row in parsed}
            else:
                working[field] = parsed
    if "registry/model-selection.json" in files:
        working["selection_registry"] = json.loads(
            files["registry/model-selection.json"].decode("utf-8"),
        )
    return working


_PRACTICE_TYPES = {
    "PRACTICE_ADD", "PRACTICE_UPDATE", "PRACTICE_RETIRE",
}
_REGISTRATION_TYPES = {
    "SOURCE_REGISTER", "MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE",
}
_SELECTION_TYPES = {
    "SOURCE_UPDATE", "SELECTION_EVIDENCE_ADD", "SELECTION_EVIDENCE_UPDATE",
    "SELECTION_EVIDENCE_WITHDRAW",
}


def _materialize_component(group: list[dict], context: dict) -> dict[str, bytes]:
    """Materialize one typed domain component from authenticated receipts."""
    types = {item["type"] for item in group}
    if types <= _PRACTICE_TYPES:
        return knowledge_domains.materialize_group(group, context)
    if types <= _REGISTRATION_TYPES:
        registration_context = copy.deepcopy(context)
        registration_context["registration_group"] = copy.deepcopy(group)
        return knowledge_domains.plan_registration(group[0], registration_context)
    if not types <= _SELECTION_TYPES:
        raise ValueError("batch_domain_component_mixed")

    # SOURCE_UPDATE is shared by ordinary source monitoring and selection
    # cohorts. Route from the trusted root registries, not a candidate claim
    # or its scoped evidence map. Ambiguous IDs require owner disposition.
    source_updates = [item for item in group if item["type"] == "SOURCE_UPDATE"]
    if source_updates:
        sources = context.get("sources")
        selection = context.get("selection_registry")
        if not isinstance(sources, dict) or not isinstance(selection, dict) \
                or not isinstance(selection.get("sources"), list):
            raise ValueError("source_update_context")
        selection_rows = selection["sources"]
        if any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
               for row in selection_rows):
            raise ValueError("source_update_context")
        selection_ids = {row["id"] for row in selection_rows}
        if len(selection_ids) != len(selection_rows):
            raise ValueError("source_update_context")
        ordinary = []
        for item in source_updates:
            ident = item["source_id"]
            if ident in sources and ident in selection_ids:
                raise ValueError("source_update_domain_conflict")
            if ident in sources:
                ordinary.append(item)
            elif ident not in selection_ids:
                raise ValueError("source_update_record_changed")
        if ordinary:
            if len(ordinary) != len(group):
                raise ValueError("source_update_domain_conflict")
            return knowledge_domains.materialize_source_updates(group, context)

    working = copy.deepcopy(context)
    ordered = knowledge_domains._ordered_group(group)
    maintenance = [
        item for item in ordered
        if item["operation_kind"] in {"SUPPRESS", "REFRESH", "RESTORE"}
    ]
    if maintenance:
        if len(maintenance) != len(ordered):
            raise ValueError("batch_selection_component_mixed")
        source_ids = {item["source_id"] for item in maintenance}
        if len(source_ids) != 1:
            raise ValueError("batch_selection_cohort_mixed")
        source_id = next(iter(source_ids))
        registry = working.get("selection_registry")
        if not isinstance(registry, dict):
            raise ValueError("selection_registry_missing")
        sources = [
            row for row in registry.get("sources", [])
            if isinstance(row, dict) and row.get("id") == source_id
        ]
        if len(sources) != 1:
            raise ValueError("selection_source_missing")
        evidence = [
            copy.deepcopy(row) for row in registry.get("evidence", [])
            if isinstance(row, dict) and row.get("source") == source_id
        ]
        observations = working.get("maintenance_observations", {})
        entries = []
        for candidate in ordered:
            observation = (
                observations.get(candidate["candidate_id"])
                if isinstance(observations, dict) else None
            )
            if not isinstance(observation, dict):
                wrapper = working.get("receipts", {}).get(candidate["candidate_id"], {})
                receipt = wrapper.get("decision") if isinstance(wrapper, dict) else None
                if not isinstance(receipt, dict):
                    raise ValueError("maintenance_observation_missing")
                observation = {
                    "operation_kind": receipt.get("operation_kind"),
                    "observation_id": receipt.get("observation_id"),
                    "fetch_status": receipt.get("fetch_status"),
                    "reason": receipt.get("reason"),
                    "prior_decision_pointer": copy.deepcopy(
                        receipt.get("prior_decision_pointer"),
                    ),
                }
            entries.append({
                "candidate": candidate,
                "observation": observation,
            })
        return knowledge_domains.refresh_cohort(
            sources[0], evidence, {"entries": entries}, working,
        )

    files = {}
    for candidate in ordered:
        candidate_files = knowledge_domains.plan_selection(candidate, working)
        files.update(candidate_files)
        working = _updated_context(working, candidate_files)
    return files


def _checked_files(files: dict[str, bytes]) -> dict[str, str]:
    if not isinstance(files, dict) or not files:
        raise ValueError("batch_files")
    result = {}
    for path, content in files.items():
        if not isinstance(path, str) or (
            path not in _DATA_PATHS and not _RECEIPT_PATH.fullmatch(path)
        ):
            raise ValueError("batch_write_scope")
        if isinstance(content, str):
            result[path] = content
            continue
        if not isinstance(content, bytes):
            raise ValueError("batch_file_content")
        try:
            result[path] = content.decode("utf-8")
        except UnicodeError:
            raise ValueError("batch_file_encoding") from None
    return dict(sorted(result.items()))


def _validate_plan(plan: dict) -> dict:
    if not isinstance(plan, dict) or plan.get("schema_version") != 1 \
            or type(plan.get("schema_version")) is not int:
        raise ValueError("batch_plan_shape")
    if plan.get("status") == "NO_ELIGIBLE_COMPONENTS" or not plan.get("items"):
        raise ValueError("batch_empty")
    batch_id = plan.get("batch_id")
    base = plan.get("base")
    policy_identity = plan.get("policy_identity")
    control_epoch = plan.get("control_epoch")
    if not isinstance(batch_id, str) or not _SHA256.fullmatch(batch_id) \
            or not isinstance(base, str) or not _GIT_SHA.fullmatch(base) \
            or not isinstance(policy_identity, str) or not _SHA256.fullmatch(policy_identity) \
            or type(control_epoch) is not int or control_epoch < 1:
        raise ValueError("batch_plan_identity")
    files = plan.get("files")
    normalized_files = _checked_files(files)
    if set(normalized_files) != set(files):
        raise ValueError("batch_file_identity")
    file_digests = {
        path: _sha256(content.encode("utf-8"))
        for path, content in normalized_files.items()
    }
    if plan.get("file_digests") != file_digests:
        raise ValueError("batch_file_digest")
    receipt_path = f"adoptions/{batch_id}.json"
    if receipt_path not in normalized_files:
        raise ValueError("batch_receipt_missing")
    identity_file_digests = {
        path: digest for path, digest in file_digests.items() if path != receipt_path
    }
    items = plan.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH_CANDIDATES:
        raise ValueError("batch_item_count")
    seen = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {
            "candidate_id", "candidate", "receipt_pointer", "receipt_sha256",
            "revision_digest", "evidence_digest", "context_digest",
            "policy_identity", "decision_kind", "receipt_master_sha",
            "receipt_workflow_blob_sha",
        }:
            raise ValueError("batch_item_shape")
        candidate = validate_candidate(item["candidate"])
        candidate_id = item["candidate_id"]
        if candidate_id != candidate["candidate_id"] or candidate_id in seen:
            raise ValueError("batch_item_identity")
        seen.add(candidate_id)
        if item["revision_digest"] != revision_digest(candidate):
            raise ValueError("batch_item_revision")
        pointer = item["receipt_pointer"]
        if not isinstance(pointer, dict) or set(pointer) != {
            "issue_number", "comment_id", "receipt_sha256",
        } or type(pointer["issue_number"]) is not int or pointer["issue_number"] <= 0 \
                or type(pointer["comment_id"]) is not int or pointer["comment_id"] <= 0 \
                or not isinstance(pointer["receipt_sha256"], str) \
                or not _SHA256.fullmatch(pointer["receipt_sha256"]) \
                or item["receipt_sha256"] != pointer["receipt_sha256"]:
            raise ValueError("batch_item_receipt")
        for field in ("evidence_digest", "context_digest", "policy_identity"):
            if not isinstance(item[field], str) or not _SHA256.fullmatch(item[field]):
                raise ValueError("batch_item_binding")
        for field in ("receipt_master_sha", "receipt_workflow_blob_sha"):
            if not isinstance(item[field], str) or not _GIT_SHA.fullmatch(item[field]):
                raise ValueError("batch_item_authority")
        if item["policy_identity"] != policy_identity \
                or not isinstance(item["decision_kind"], str) \
                or item["decision_kind"] not in {"CURATOR", "MAINTENANCE"}:
            raise ValueError("batch_item_policy")

    identity = {
        "base": base,
        "policy_identity": policy_identity,
        "control_epoch": control_epoch,
        "items": items,
        "file_digests": identity_file_digests,
        "record_digests": plan.get("record_digests"),
    }
    if _sha256(canonical(identity)) != batch_id:
        raise ValueError("batch_identity_mismatch")
    expected_tree = _sha256(canonical({"base": base, "files": file_digests}))
    if plan.get("expected_tree") != expected_tree:
        raise ValueError("batch_tree_digest")
    try:
        receipt = json.loads(normalized_files[receipt_path])
    except (TypeError, ValueError):
        raise ValueError("batch_receipt_json") from None
    if receipt != {
        "schema_version": 1,
        "kind": "KNOWLEDGE_BATCH",
        "batch_id": batch_id,
        **identity,
    }:
        raise ValueError("batch_receipt_mismatch")
    if normalized_files[receipt_path] != canonical(receipt).decode("utf-8") + "\n":
        raise ValueError("batch_receipt_canonical")
    return {
        **copy.deepcopy(plan),
        "files": normalized_files,
        "file_digests": file_digests,
        "receipt_path": receipt_path,
    }


def _stored_batch(plan: dict, status: str, **fields) -> dict:
    return {
        "schema_version": 1,
        "batch_id": plan["batch_id"],
        "status": status,
        "base": plan["base"],
        "items": [
            {
                key: copy.deepcopy(item[key])
                for key in _BATCH_STATE_ITEM_FIELDS
            }
            for item in plan["items"]
        ],
        "record_digests": copy.deepcopy(plan["record_digests"]),
        "file_digests": copy.deepcopy(plan["file_digests"]),
        "expected_tree": plan["expected_tree"],
        "policy_identity": plan["policy_identity"],
        "control_epoch": plan.get("control_epoch"),
        "receipt_path": plan["receipt_path"],
        **copy.deepcopy(fields),
    }


def _same_batch_identity(stored: dict, plan: dict) -> bool:
    expected = _stored_batch(plan, stored.get("status", "BATCHED"))
    return all(stored.get(key) == expected.get(key) for key in expected)


def _replan_after_base_change(batch: dict, endpoint: object, current_base: str) -> dict:
    try:
        snapshot = endpoint.replan_snapshot(batch["batch_id"], current_base)
    except Exception:
        raise ValueError("batch_replan_context_unavailable") from None
    if not isinstance(snapshot, dict) or set(snapshot) != {
        "base", "control_epoch", "policy_identity", "items",
    } or snapshot.get("base") != current_base \
            or type(snapshot.get("control_epoch")) is not int \
            or snapshot["control_epoch"] < 1 \
            or not isinstance(snapshot.get("policy_identity"), str) \
            or not _SHA256.fullmatch(snapshot["policy_identity"]):
        raise ValueError("batch_replan_context_invalid")

    prior_items = batch.get("items")
    current_items = snapshot.get("items")
    if not isinstance(prior_items, list) or not 1 <= len(prior_items) <= MAX_BATCH_CANDIDATES:
        raise ValueError("batch_replan_context_invalid")
    prior_by_id = {}
    for item in prior_items:
        if not isinstance(item, dict) or set(item) != _BATCH_STATE_ITEM_FIELDS \
                or not isinstance(item.get("candidate_id"), str) \
                or not _SHA256.fullmatch(item["candidate_id"]) \
                or item["candidate_id"] in prior_by_id:
            raise ValueError("batch_replan_context_invalid")
        pointer = item.get("receipt_pointer")
        if not isinstance(pointer, dict) or set(pointer) != {
            "issue_number", "comment_id", "receipt_sha256",
        } or type(pointer["issue_number"]) is not int or pointer["issue_number"] <= 0 \
                or type(pointer["comment_id"]) is not int or pointer["comment_id"] <= 0 \
                or pointer["receipt_sha256"] != item.get("receipt_sha256"):
            raise ValueError("batch_replan_context_invalid")
        for field in _REPLAN_ITEM_FIELDS - {
            "receipt_master_sha", "receipt_workflow_blob_sha",
        }:
            if not isinstance(item.get(field), str) or not _SHA256.fullmatch(item[field]):
                raise ValueError("batch_replan_context_invalid")
        for field in ("receipt_master_sha", "receipt_workflow_blob_sha"):
            if not isinstance(item.get(field), str) or not _GIT_SHA.fullmatch(item[field]):
                raise ValueError("batch_replan_context_invalid")
        if not isinstance(item.get("decision_kind"), str) \
                or item["decision_kind"] not in {"CURATOR", "MAINTENANCE"}:
            raise ValueError("batch_replan_context_invalid")
        prior_by_id[item["candidate_id"]] = item
    unchanged = isinstance(current_items, dict) and set(current_items) == set(prior_by_id)
    unchanged = unchanged and (
        snapshot.get("control_epoch") == batch.get("control_epoch")
        and type(snapshot.get("control_epoch")) is int
        and snapshot.get("policy_identity") == batch.get("policy_identity")
    )
    if unchanged:
        for candidate_id, prior in prior_by_id.items():
            current = current_items.get(candidate_id)
            if not isinstance(current, dict) or set(current) != _REPLAN_ITEM_FIELDS:
                raise ValueError("batch_replan_context_invalid")
            if any(current.get(field) != prior.get(field)
                   for field in _REPLAN_ITEM_FIELDS):
                unchanged = False
                break
            for field in _REPLAN_ITEM_FIELDS:
                pattern = _GIT_SHA if field in {
                    "receipt_master_sha", "receipt_workflow_blob_sha",
                } else _SHA256
                if not isinstance(current[field], str) or not pattern.fullmatch(current[field]):
                    unchanged = False
                    break
            if not unchanged:
                break
    if unchanged:
        return {
            "status": "REPLAN",
            "inference": "NOT_REQUIRED",
            "fresh_validation_required": True,
            "batch_id": batch["batch_id"],
            "base": current_base,
        }
    return {
        "status": "REASSESS_REQUIRED",
        "inference": "REASSESS_REQUIRED",
        "fresh_validation_required": False,
        "batch_id": batch["batch_id"],
        "base": current_base,
    }


def _mark_candidates_batched(
    state: dict,
    plan: dict,
    *,
    allow_already_batched: bool,
) -> bool:
    changed = False
    for item in plan["items"]:
        candidate = state["candidates"].get(item["candidate_id"])
        if not isinstance(candidate, dict) \
                or revision_digest(candidate) != item["revision_digest"] \
                or candidate.get("state") not in (
                    {"CURATED", "READY", "BATCHED"}
                    if allow_already_batched
                    else {"CURATED", "READY"}
                ):
            raise ValueError("batch_candidate_state_conflict")
        if candidate.get("state") != "BATCHED":
            candidate["state"] = "BATCHED"
            changed = True
    return changed


def _live_prepared_readback(
    endpoint: object,
    batch_id: str,
    checked: dict,
    branch: str,
    existing: object,
) -> object:
    """Re-read a batch/PR already recorded by a trusted PREPARED row.

    Returns the endpoint's prepared snapshot when it still matches the stored
    plan identity and the live branch head, or None so the caller falls back
    to the normal create path; never invents a PR number.
    """
    if not isinstance(existing, dict) or existing.get("status") != "PREPARED":
        return None
    recorded_head = existing.get("head")
    recorded_pr = existing.get("pr_number")
    if not isinstance(recorded_head, str) or not _GIT_SHA.fullmatch(recorded_head) \
            or type(recorded_pr) is not int or recorded_pr <= 0:
        return None
    try:
        prepared = endpoint.read_batch(batch_id)
    except Exception:
        return None
    if not isinstance(prepared, dict) or set(prepared) != {
        "batch_id", "base", "branch", "head", "pr_number",
        "expected_tree", "files",
    }:
        return None
    if prepared.get("batch_id") != batch_id \
            or prepared.get("base") != checked["base"] \
            or prepared.get("branch") != branch \
            or prepared.get("expected_tree") != checked["expected_tree"] \
            or prepared.get("files") != checked["files"] \
            or not isinstance(prepared.get("head"), str) \
            or not _GIT_SHA.fullmatch(prepared["head"]) \
            or type(prepared.get("pr_number")) is not int \
            or prepared["pr_number"] <= 0:
        return None
    try:
        if endpoint.current_ref(branch) != prepared["head"]:
            return None
    except Exception:
        return None
    return prepared


def prepare_batch(plan: dict, endpoint: object, store: object) -> dict:
    """Persist BATCHED before the first branch/PR write and recover by batch ID."""
    checked = _validate_plan(plan)
    batch_id = checked["batch_id"]
    branch = f"knowledge-batches/{batch_id}"
    try:
        head, state = store.load()
    except Exception:
        raise ValueError("batch_store_unavailable") from None
    existing = state["batches"].get(batch_id)
    if existing is None:
        _mark_candidates_batched(state, checked, allow_already_batched=False)
        state["batches"][batch_id] = _stored_batch(checked, "BATCHED")
        try:
            head = store.commit(head, state)
        except Exception:
            raise ValueError("batch_store_unavailable") from None
    elif not _same_batch_identity(existing, checked):
        raise ValueError("batch_state_conflict")
    elif existing.get("status") not in {"BATCHED", "PREPARED", "MERGED", "PUBLISHED"}:
        raise ValueError("batch_state_conflict")
    elif existing.get("status") in {"MERGED", "PUBLISHED"}:
        raise ValueError("batch_terminal")
    else:
        if _mark_candidates_batched(state, checked, allow_already_batched=True):
            try:
                head = store.commit(head, state)
            except Exception:
                raise ValueError("batch_store_unavailable") from None

    try:
        if endpoint.current_ref("master") != checked["base"]:
            raise ValueError("batch_base_changed")
        prepared = endpoint.find_batch(batch_id)
        if prepared is None:
            # A PREPARED row already recorded a live branch/PR: re-read the
            # batch from the endpoint instead of creating a duplicate PR.
            prepared = _live_prepared_readback(
                endpoint, batch_id, checked, branch, existing,
            )
        if prepared is None:
            current_head, updated = store.load()
            row = updated["batches"].get(batch_id)
            if not isinstance(row, dict) or not _same_batch_identity(row, checked):
                raise ValueError("batch_state_conflict")
            if row.get("status") != "BATCHED":
                row.update({"status": "BATCHED"})
                for field in ("branch", "head", "pr_number"):
                    row.pop(field, None)
                head = store.commit(current_head, updated)
            prepared = endpoint.create_batch(
                batch_id,
                checked["base"],
                branch,
                checked["files"],
                checked["expected_tree"],
            )
        readback = endpoint.read_batch(batch_id)
    except ValueError:
        raise
    except Exception:
        raise ValueError("batch_prepare_unavailable") from None

    if not isinstance(prepared, dict) or prepared != readback \
            or set(prepared) != {
                "batch_id", "base", "branch", "head", "pr_number",
                "expected_tree", "files",
            } or prepared.get("batch_id") != batch_id \
            or prepared.get("base") != checked["base"] \
            or prepared.get("branch") != branch \
            or not isinstance(prepared.get("head"), str) \
            or not _GIT_SHA.fullmatch(prepared["head"]) \
            or type(prepared.get("pr_number")) is not int \
            or prepared["pr_number"] <= 0 \
            or prepared.get("expected_tree") != checked["expected_tree"] \
            or prepared.get("files") != checked["files"]:
        raise ValueError("batch_prepare_readback")

    try:
        if endpoint.current_ref("master") != checked["base"]:
            raise ValueError("batch_base_changed")
        if endpoint.current_ref(branch) != prepared["head"]:
            raise ValueError("batch_head_changed")
    except ValueError:
        raise
    except Exception:
        raise ValueError("batch_prepare_unavailable") from None

    try:
        current_head, updated = store.load()
        row = updated["batches"].get(batch_id)
        if row is None or not _same_batch_identity(row, checked):
            raise ValueError("batch_state_conflict")
        if row.get("status") == "PREPARED" \
                and row.get("branch") == branch \
                and row.get("head") == prepared["head"] \
                and row.get("pr_number") == prepared["pr_number"]:
            return {"status": "PREPARED", **copy.deepcopy(prepared)}
        row.update({
            "status": "PREPARED",
            "branch": branch,
            "head": prepared["head"],
            "pr_number": prepared["pr_number"],
        })
        store.commit(current_head, updated)
    except ValueError:
        raise
    except Exception:
        raise ValueError("batch_store_unavailable") from None
    return {"status": "PREPARED", **copy.deepcopy(prepared)}


def _validation_authority(plan: dict, base: str, authority: dict) -> tuple[dict, dict]:
    if not isinstance(authority, dict) or set(authority) != {"receipt", "validation"}:
        raise ValueError("batch_authority_shape")
    receipt = authority["receipt"]
    validation = authority["validation"]
    try:
        validate_receipt_authority(receipt)
    except (ValueError, TypeError, KeyError):
        raise ValueError("batch_receipt_authority") from None
    validation_fields = {
        "repository", "workflow_path", "workflow_blob_sha", "run_id",
        "run_attempt", "job_id", "control_epoch", "master_sha",
    }
    if not isinstance(validation, dict) or set(validation) != validation_fields:
        raise ValueError("batch_validation_authority_shape")
    if validation["master_sha"] != base or plan["base"] != base:
        raise ValueError("batch_base_changed")
    if type(validation["control_epoch"]) is not int \
            or validation["control_epoch"] != plan.get("control_epoch") \
            or receipt["control_epoch"] != plan.get("control_epoch"):
        raise ValueError("batch_epoch_changed")
    if validation["repository"] != receipt["repository"] \
            or validation["workflow_path"] != ".github/workflows/validate.yml" \
            or not isinstance(validation["workflow_blob_sha"], str) \
            or not _GIT_SHA.fullmatch(validation["workflow_blob_sha"]):
        raise ValueError("batch_workflow_authority")
    for field in ("run_id", "run_attempt", "job_id"):
        if type(validation[field]) is not int or validation[field] <= 0:
            raise ValueError("batch_run_authority")
    return receipt, validation


def _tree_entries(value, code):
    if not isinstance(value, dict):
        raise ValueError(code)
    result = {}
    for path, entry in value.items():
        if not isinstance(path, str) or not path or path.startswith("/") \
                or "\\" in path or "\x00" in path \
                or any(part in {"", ".", ".."} for part in path.split("/")):
            raise ValueError(code)
        if not isinstance(entry, (tuple, list)) or len(entry) != 3:
            raise ValueError(code)
        mode, kind, sha = entry
        if mode not in {"100644", "100755", "120000", "160000"} \
                or kind not in {"blob", "commit"} \
                or (mode == "160000") != (kind == "commit") \
                or not isinstance(sha, str) or not _GIT_SHA.fullmatch(sha):
            raise ValueError(code)
        result[path] = (mode, kind, sha)
    return result


def _reconstruct_tree(plan, base_tree, head_tree):
    expected = _tree_entries(base_tree, "batch_base_tree_invalid")
    observed = _tree_entries(head_tree, "batch_head_tree_invalid")
    receipt_path = f"adoptions/{plan['batch_id']}.json"
    if receipt_path in expected:
        raise ValueError("batch_receipt_already_in_base")
    for path, content in plan["files"].items():
        current = expected.get(path)
        if current is not None and current[:2] != ("100644", "blob"):
            raise ValueError("batch_base_file_type")
        expected[path] = ("100644", "blob", auto_adoption.blob_id(content))
    if expected != observed:
        raise ValueError("batch_prepared_tree_mismatch")


def _check_live_validation_fence(plan, base, head, endpoint):
    epoch = endpoint.current_control_epoch()
    if type(epoch) is not int or epoch != plan.get("control_epoch"):
        raise ValueError("batch_epoch_changed")
    if endpoint.current_ref("master") != base:
        raise ValueError("batch_master_changed")
    if endpoint.current_ref(f"knowledge-batches/{plan['batch_id']}") != head:
        raise ValueError("batch_head_changed")


def _validate_validation_snapshot(plan, base, head, endpoint, authority):
    receipt_authority, validation = authority
    branch = f"knowledge-batches/{plan['batch_id']}"
    _check_live_validation_fence(plan, base, head, endpoint)
    snapshot = endpoint.validation_snapshot(
        plan["batch_id"], base, head, authority,
    )
    if not isinstance(snapshot, dict):
        raise ValueError("batch_validation_snapshot")
    for field, expected in (
        ("master_sha", base),
        ("base", base),
        ("head", head),
        ("branch", branch),
    ):
        if snapshot.get(field) != expected:
            raise ValueError("batch_" + field + "_changed")
    if snapshot.get("protected") is not True:
        raise ValueError("batch_branch_protection_denied")

    checks = snapshot.get("checks")
    if not isinstance(checks, dict) \
            or set(checks) != {"head_sha", "required", "runs"} \
            or not isinstance(checks["required"], list) or not checks["required"] \
            or not isinstance(checks["runs"], dict) \
            or any(not isinstance(name, str) or not name for name in checks["required"]):
        raise ValueError("batch_required_checks")
    if checks["head_sha"] != head:
        raise ValueError("batch_required_checks_head")
    if len(checks["required"]) != len(set(checks["required"])):
        raise ValueError("batch_required_checks")
    for name in checks["required"]:
        check = checks["runs"].get(name)
        if not isinstance(check, dict) or set(check) != {"head_sha", "conclusion"}:
            raise ValueError("batch_required_checks")
        if check["head_sha"] != head:
            raise ValueError("batch_required_check_head")
        if check["conclusion"] != "success":
            raise ValueError("batch_required_checks_pending")

    run = snapshot.get("run")
    run_fields = {
        "repository": validation["repository"],
        "workflow_path": validation["workflow_path"],
        "workflow_blob_sha": validation["workflow_blob_sha"],
        "run_id": validation["run_id"],
        "run_attempt": validation["run_attempt"],
        "job_id": validation["job_id"],
        "control_epoch": validation["control_epoch"],
        "master_sha": base,
        "event": "pull_request",
        "branch": branch,
    }
    if not isinstance(run, dict) or any(run.get(key) != value
                                       for key, value in run_fields.items()):
        raise ValueError("batch_validation_run_identity")
    if any(type(run.get(field)) is not int for field in (
        "run_id", "run_attempt", "job_id", "control_epoch",
    )):
        raise ValueError("batch_validation_run_identity")
    if run.get("status") != "completed" \
            or run.get("conclusion") != "success":
        raise ValueError("batch_validation_run_status")

    tree = snapshot.get("tree")
    if not isinstance(tree, dict) or tree != plan["files"]:
        raise ValueError("batch_prepared_tree_mismatch")
    _reconstruct_tree(plan, snapshot.get("base_tree"), snapshot.get("head_tree"))
    contexts = snapshot.get("contexts")
    if not isinstance(contexts, dict):
        raise ValueError("batch_validation_contexts")
    shared_context = snapshot.get("shared_context")
    if not shared_context_complete(shared_context):
        raise ValueError("batch_validation_shared_context")
    if shared_context.get("master_sha") != base \
            or shared_context.get("policy_identity") != plan.get("policy_identity") \
            or shared_context.get("control_epoch") != plan.get("control_epoch"):
        raise ValueError("batch_validation_shared_context_identity")
    return snapshot, contexts, shared_context


def validate_batch(
    plan: dict,
    base: str,
    head: str,
    endpoint: object,
    authority: dict,
) -> dict:
    """Read-only trusted validation; authenticate every item and reconstruct its delta."""
    checked = _validate_plan(plan)
    if not isinstance(head, str) or not _GIT_SHA.fullmatch(head):
        raise ValueError("batch_head")
    authority_pair = _validation_authority(checked, base, authority)
    receipt_authority, _ = authority_pair
    try:
        snapshot, contexts, shared_context = _validate_validation_snapshot(
            checked, base, head, endpoint, authority_pair,
        )
    except ValueError:
        raise
    except Exception:
        raise ValueError("batch_validation_unavailable") from None

    wrappers = {}
    candidate_contexts = {}
    candidates = []
    for item in checked["items"]:
        candidate = item["candidate"]
        candidate_id = item["candidate_id"]
        candidate_context = contexts.get(candidate_id)
        if not isinstance(candidate_context, dict):
            raise ValueError("batch_validation_context_missing")
        if candidate_context.get("candidate_state") != "BATCHED":
            raise ValueError("batch_candidate_state_conflict")
        for field in ("evidence_digest", "context_digest", "policy_identity"):
            if candidate_context.get(field) != item[field]:
                raise ValueError("batch_validation_binding_mismatch")
        if (
            candidate_context.get("master_sha") != item["receipt_master_sha"]
            or candidate_context.get("workflow_blob_sha")
            != item["receipt_workflow_blob_sha"]
            or candidate_context.get("control_epoch")
            != receipt_authority["control_epoch"]
        ):
            raise ValueError("batch_validation_authority_mismatch")
        item_receipt_authority = copy.deepcopy(receipt_authority)
        item_receipt_authority["master_sha"] = item["receipt_master_sha"]
        item_receipt_authority["workflow_blob_sha"] = item[
            "receipt_workflow_blob_sha"
        ]
        try:
            validate_receipt_authority(item_receipt_authority)
            if item["receipt_master_sha"] != base:
                if item["decision_kind"] != "CURATOR" \
                        or item["context_digest"] != shared_context["context_digest"]:
                    raise ValueError("batch_historical_context")
                current_context = {**candidate_context, "master_sha": base,
                                   "workflow_blob_sha": shared_context["workflow_blob_sha"]}
                compatible_curator_receipt_context(
                    item["receipt_master_sha"], item["receipt_workflow_blob_sha"],
                    current_context, endpoint,
                    {**receipt_authority, "master_sha": base,
                     "workflow_blob_sha": shared_context["workflow_blob_sha"]},
                )
        except (ValueError, TypeError, KeyError):
            raise ValueError("batch_receipt_authority") from None
        try:
            receipt = authenticate_receipt(
                item["receipt_pointer"],
                candidate,
                candidate_context,
                endpoint,
                item_receipt_authority,
            )
        except Exception:
            raise ValueError("batch_receipt_authentication_failed") from None
        if not isinstance(receipt, dict) \
                or receipt.get("kind") != item["decision_kind"] \
                or receipt.get("candidate_id") != candidate_id \
                or receipt.get("revision_digest") != item["revision_digest"] \
                or receipt.get("evidence_digest") != item["evidence_digest"] \
                or receipt.get("context_digest") != item["context_digest"] \
                or receipt.get("policy_identity") != item["policy_identity"] \
                or _sha256(canonical(receipt)) != item["receipt_sha256"]:
            raise ValueError("batch_receipt_binding_mismatch")
        wrappers[candidate_id] = {
            "authenticated": True,
            "decision": receipt,
            "pointer": copy.deepcopy(item["receipt_pointer"]),
        }
        candidate_contexts[candidate_id] = copy.deepcopy(candidate_context)
        candidates.append(candidate)

    root_context = copy.deepcopy(shared_context)
    root_context["receipts"] = wrappers
    root_context["candidate_contexts"] = candidate_contexts
    try:
        # Planning materializes complete dependency components in a canonical
        # order and chains the working context; validation must reconstruct
        # exactly that loop, one typed component at a time.
        groups = sorted(
            knowledge_domains.dependency_groups(
                candidates, root_context.get("practices"),
            ),
            key=_group_priority,
        )
        working = copy.deepcopy(root_context)
        component_files = {}
        component_ids = []
        for group in groups:
            group_files = _materialize_component(group, working)
            _checked_files(group_files)
            component_ids.extend(item["candidate_id"] for item in group)
            component_files.update(group_files)
            working = _updated_context(working, group_files)
    except (ValueError, TypeError, KeyError):
        raise ValueError("batch_materialization_rejected") from None
    if sorted(component_ids) != sorted(
        item["candidate_id"] for item in checked["items"]
    ):
        raise ValueError("batch_component_reconstruction_mismatch")
    try:
        updated_context = _updated_context(root_context, component_files)
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise ValueError("batch_materialized_records_invalid") from None
    if _all_record_digests(root_context, updated_context) \
            != checked["record_digests"]:
        raise ValueError("batch_record_digest_mismatch")
    expected_data = {
        path: value for path, value in checked["files"].items()
        if path in _DATA_PATHS
    }
    actual_data = _checked_files(component_files)
    if actual_data != expected_data:
        raise ValueError("batch_materialized_files_mismatch")
    if snapshot["tree"] != checked["files"]:
        raise ValueError("batch_prepared_tree_mismatch")
    try:
        final_snapshot, final_contexts, _final_shared_context = _validate_validation_snapshot(
            checked, base, head, endpoint, authority_pair,
        )
    except ValueError:
        raise
    except Exception:
        raise ValueError("batch_validation_unavailable") from None
    if final_snapshot != snapshot or final_contexts != contexts:
        raise ValueError("batch_validation_snapshot_changed")
    return {
        "valid": True,
        "status": "VALIDATED",
        "batch_id": checked["batch_id"],
        "base": base,
        "head": head,
        "branch": snapshot["branch"],
        "expected_tree": checked["expected_tree"],
        "record_digests": copy.deepcopy(checked["record_digests"]),
    }


def retire_stale_maintenance_batch(batch_id: str, current_base: str, epoch: int,
                                   endpoint: object, store: object, *,
                                   require_approval: bool = False) -> dict:
    """Retire only an exactly identified, provably unmerged abandoned batch.

    Assisted retains explicit Owner dispatch. Separately enabled autonomous
    scheduled maintenance requires an independently authenticated exact Owner
    comment in addition to all the existing closure/deletion and CAS proofs.
    Never close PRs, delete refs, or reinterpret old receipts.
    """
    held = {"status": "HOLD", "batch_id": batch_id}
    if (not isinstance(batch_id, str) or not _SHA256.fullmatch(batch_id)
            or not isinstance(current_base, str) or not _GIT_SHA.fullmatch(current_base)):
        return held
    try:
        state_head, state = store.load()
        row = state["batches"].get(batch_id)
        if (not isinstance(row, dict) or row.get("status") != "PREPARED"
                or row.get("batch_id") != batch_id or row.get("base") == current_base
                or not isinstance(row.get("base"), str) or not _GIT_SHA.fullmatch(row["base"])
                or row.get("control_epoch") != epoch
                or row.get("branch") != f"knowledge-batches/{batch_id}"
                or not isinstance(row.get("head"), str) or not _GIT_SHA.fullmatch(row["head"])
                or type(row.get("pr_number")) is not int or row["pr_number"] <= 0
                or not isinstance(row.get("items"), list) or not row["items"]):
            return held
        ids = set()
        for item in row["items"]:
            ident = item["candidate_id"]
            candidate = validate_candidate(state["candidates"][ident])
            if (ident in ids or item.get("decision_kind") != "MAINTENANCE"
                    or item.get("receipt_master_sha") != row["base"]
                    or candidate["state"] != "BATCHED"
                    or candidate["operation_kind"] not in {"SUPPRESS", "REFRESH", "RESTORE"}
                    or revision_digest(candidate) != item.get("revision_digest")):
                return held
            ids.add(ident)
        for other_id, other in state["batches"].items():
            if (other_id != batch_id and other.get("status") in {"BATCHED", "PREPARED"}
                    and any(item["candidate_id"] in ids for item in other["items"])):
                return held
        proof = endpoint.closed_unmerged_batch(copy.deepcopy(row), current_base)
        expected = {
            "master_sha": current_base, "pr_number": row["pr_number"],
            "head": row["head"], "reason": "owner_closed_unmerged_branch_deleted",
        }
        if proof != expected:
            return held
        if require_approval:
            approval = endpoint.owner_retirement_approval(copy.deepcopy(row), current_base)
            digest = _sha256(retirement_approval_text(row, current_base).encode("utf-8"))
            if not isinstance(approval, dict) or set(approval) != {
                "comment_id", "sha256",
            } or type(approval.get("comment_id")) is not int or approval["comment_id"] <= 0 \
                    or approval.get("sha256") != digest:
                return held
            expected.update({
                "reason": "owner_comment_closed_unmerged_branch_deleted",
                "approval_comment_id": approval["comment_id"],
                "approval_sha256": digest,
            })
        if endpoint.current_ref("master") != current_base:
            return held
    except Exception:
        return held
    # Single CAS under the existing control fence. New observations and newly
    # authenticated receipts are required; never restore READY here.
    row["status"] = "RETIRED"
    row["retirement"] = expected
    for ident in ids:
        state["candidates"][ident]["state"] = "RECOVERABLE"
    store.commit(state_head, state)
    return {"status": "RETIRED", "batch_id": batch_id}


def retire_stale_semantic_batch(identity: dict, endpoint: object, store: object) -> dict:
    """Retire one exact stale semantic batch after independent Owner approval."""
    held = {
        "status": "HOLD",
        "batch_id": identity.get("batch_id") if isinstance(identity, dict) else None,
    }
    fields = {
        "batch_id", "base", "head", "pr_number", "control_epoch", "master_sha",
    }
    if not isinstance(identity, dict) or set(identity) != fields \
            or not isinstance(identity["batch_id"], str) \
            or not _SHA256.fullmatch(identity["batch_id"]) \
            or any(not isinstance(identity[key], str) or not _GIT_SHA.fullmatch(identity[key])
                   for key in ("base", "head", "master_sha")) \
            or type(identity["pr_number"]) is not int or identity["pr_number"] <= 0 \
            or type(identity["control_epoch"]) is not int or identity["control_epoch"] < 1 \
            or identity["base"] == identity["master_sha"]:
        return held
    batch_id = identity["batch_id"]
    try:
        state_head, state = store.load()
        row = state["batches"].get(batch_id)
        if not isinstance(row, dict) or row.get("batch_id") != batch_id:
            return held
        if row.get("status") == "RETIRED":
            marker = row.get("retirement")
            approval_text = semantic_recovery_approval_text(row, identity["master_sha"])
            approval_digest = _sha256(approval_text.encode("utf-8"))
            if (row.get("base") == identity["base"]
                    and row.get("head") == identity["head"]
                    and row.get("pr_number") == identity["pr_number"]
                    and row.get("control_epoch") == identity["control_epoch"]
                    and isinstance(marker, dict)
                    and marker.get("reason")
                    == "owner_comment_closed_unmerged_semantic_branch_deleted"
                    and marker.get("master_sha") == identity["master_sha"]
                    and marker.get("approval_sha256") == approval_digest):
                return {"status": "ALREADY_RETIRED", "batch_id": batch_id}
            return held
        if (row.get("status") != "PREPARED"
                or row.get("base") != identity["base"]
                or row.get("head") != identity["head"]
                or row.get("pr_number") != identity["pr_number"]
                or row.get("control_epoch") != identity["control_epoch"]
                or row.get("base") == identity["master_sha"]
                or row.get("branch") != f"knowledge-batches/{batch_id}"
                or not isinstance(row.get("items"), list) or not row["items"]):
            return held
        candidate_ids = set()
        for item in row["items"]:
            if (not isinstance(item, dict) or item.get("decision_kind") != "CURATOR"
                    or not isinstance(item.get("candidate_id"), str)
                    or item["candidate_id"] in candidate_ids):
                return held
            candidate_id = item["candidate_id"]
            candidate = validate_candidate(state["candidates"][candidate_id])
            if (candidate["state"] != "BATCHED"
                    or candidate["operation_kind"] != "SEMANTIC"
                    or item.get("receipt_master_sha") != row["base"]
                    or revision_digest(candidate) != item.get("revision_digest")):
                return held
            candidate_ids.add(candidate_id)
        for other_id, other in state["batches"].items():
            if (other_id != batch_id and other.get("status") in {"BATCHED", "PREPARED"}
                    and any(item.get("candidate_id") in candidate_ids
                            for item in other.get("items", []) if isinstance(item, dict))):
                return held
        try:
            reservation_reader = getattr(
                endpoint, "semantic_recovery_reservations", None,
            )
            retired_reservations = reservation_reader(
                copy.deepcopy(row), copy.deepcopy(state), identity["master_sha"],
                identity["control_epoch"],
            ) if callable(reservation_reader) else None
        except Exception:
            return held
        if not isinstance(retired_reservations, dict) \
                or set(retired_reservations) != candidate_ids:
            return held
        seen_reservations = set()
        for candidate_id, reservation_ids in retired_reservations.items():
            if not isinstance(reservation_ids, list) or not reservation_ids \
                    or len(reservation_ids) != len(set(reservation_ids)):
                return held
            for reservation_id in reservation_ids:
                attempt = state["attempts"].get(reservation_id)
                if (not isinstance(reservation_id, str)
                        or not _SHA256.fullmatch(reservation_id)
                        or reservation_id in seen_reservations
                        or not isinstance(attempt, dict)
                        or attempt.get("reservation_id") != reservation_id
                        or attempt.get("candidate_id") != candidate_id
                        or attempt.get("kind") != "curator"
                        or attempt.get("status") != "CONSUMED"):
                    return held
                seen_reservations.add(reservation_id)
        proof = endpoint.closed_unmerged_batch(copy.deepcopy(row), identity["master_sha"])
        if proof != {
            "master_sha": identity["master_sha"],
            "pr_number": identity["pr_number"],
            "head": identity["head"],
            "reason": "owner_closed_unmerged_branch_deleted",
        }:
            return held
        approval = endpoint.owner_semantic_recovery_approval(
            copy.deepcopy(row), identity["master_sha"],
        )
        approval_text = semantic_recovery_approval_text(row, identity["master_sha"])
        approval_digest = _sha256(approval_text.encode("utf-8"))
        if (not isinstance(approval, dict) or set(approval) != {"comment_id", "sha256"}
                or type(approval.get("comment_id")) is not int
                or approval["comment_id"] <= 0
                or approval.get("sha256") != approval_digest):
            return held
        if endpoint.current_ref("master") != identity["master_sha"]:
            return held
    except Exception:
        return held
    row["status"] = "RETIRED"
    row["retirement"] = {
        **proof,
        "reason": "owner_comment_closed_unmerged_semantic_branch_deleted",
        "approval_comment_id": approval["comment_id"],
        "approval_sha256": approval_digest,
        "retired_reservations": retired_reservations,
    }
    for candidate_id in candidate_ids:
        state["candidates"][candidate_id]["state"] = "RECOVERABLE"
    try:
        store.commit(state_head, state)
    except Exception as exc:
        if str(exc) in {"state_head_changed", "state_ref_update_rejected"}:
            return held
        try:
            _read_head, readback = store.load()
        except Exception:
            return {"status": "STATE_WRITE_UNCERTAIN", "batch_id": batch_id}
        if readback == state:
            return {"status": "STATE_REFLECTED", "batch_id": batch_id}
        return {"status": "STATE_WRITE_UNCERTAIN", "batch_id": batch_id}
    return {"status": "RETIRED", "batch_id": batch_id}


def reconcile_merge(batch: dict, endpoint: object, store: object) -> dict:
    """Record only a merge proven in the canonical ancestry and exact merge tree."""
    if not isinstance(batch, dict):
        raise ValueError("batch_reconcile_input")
    batch_id = batch.get("batch_id")
    base = batch.get("base")
    expected_tree = batch.get("expected_tree")
    if not isinstance(batch_id, str) or not _SHA256.fullmatch(batch_id) \
            or not isinstance(base, str) or not _GIT_SHA.fullmatch(base) \
            or not isinstance(expected_tree, str) or not _SHA256.fullmatch(expected_tree):
        raise ValueError("batch_reconcile_identity")
    try:
        snapshot = endpoint.canonical_merge(batch_id)
    except Exception:
        raise ValueError("batch_canonical_read_unavailable") from None
    if not isinstance(snapshot, dict):
        raise ValueError("batch_canonical_read_invalid")
    if snapshot.get("status") == "RACE":
        return {"status": "ALERT", "reason": "master_advanced_race", "batch_id": batch_id}
    if snapshot.get("status") in {"NOT_MERGED", "PENDING"}:
        try:
            current = endpoint.current_ref("master")
        except Exception:
            raise ValueError("batch_master_read_unavailable") from None
        if current != base:
            return _replan_after_base_change(batch, endpoint, current)
        return {
            "status": "PENDING",
            "inference": "NOT_REQUIRED",
            "batch_id": batch_id,
        }
    required_fields = {
        "status", "ancestor", "base", "batch_id", "tree_digest",
        "receipt_digest", "record_digests", "merge_sha",
    }
    if set(snapshot) != required_fields or snapshot.get("status") != "MERGED" \
            or snapshot.get("ancestor") is not True \
            or snapshot.get("base") != base \
            or snapshot.get("batch_id") != batch_id \
            or snapshot.get("tree_digest") != expected_tree \
            or not isinstance(snapshot.get("merge_sha"), str) \
            or not _GIT_SHA.fullmatch(snapshot["merge_sha"]):
        raise ValueError("batch_canonical_chain_mismatch")
    receipt_path = f"adoptions/{batch_id}.json"
    file_digests = batch.get("file_digests")
    record_digests = batch.get("record_digests")
    if not isinstance(file_digests, dict) or not isinstance(record_digests, dict) \
            or snapshot.get("receipt_digest") != file_digests.get(receipt_path) \
            or snapshot.get("record_digests") != record_digests:
        raise ValueError("batch_canonical_record_mismatch")

    try:
        head, state = store.load()
    except Exception:
        raise ValueError("batch_store_unavailable") from None
    row = state["batches"].get(batch_id)
    if not isinstance(row, dict):
        raise ValueError("batch_state_missing")
    if row.get("status") not in {"BATCHED", "PREPARED", "MERGED", "PUBLISHED"}:
        raise ValueError("batch_state_conflict")
    for field in (
        "base", "items", "record_digests", "file_digests", "expected_tree",
        "policy_identity", "control_epoch",
    ):
        if row.get(field) != batch.get(field):
            raise ValueError("batch_state_conflict")
    if row.get("status") == "MERGED":
        if row.get("merge_sha") != snapshot["merge_sha"]:
            raise ValueError("batch_merge_conflict")
    published = row.get("status") == "PUBLISHED"
    changed = row.get("status") not in {"MERGED", "PUBLISHED"}
    for item in row.get("items", []):
        candidate = state["candidates"].get(item["candidate_id"])
        if not isinstance(candidate, dict) \
                or revision_digest(candidate) != item["revision_digest"] \
                or candidate.get("state") not in {"BATCHED", "MERGED"}:
            raise ValueError("batch_candidate_state_conflict")
        if candidate.get("state") != "MERGED":
            candidate["state"] = "MERGED"
            changed = True
    row.update({
        "status": "PUBLISHED" if published else "MERGED",
        "merge_sha": snapshot["merge_sha"],
        "merge_tree_digest": snapshot["tree_digest"],
    })
    if changed:
        try:
            store.commit(head, state)
        except Exception:
            raise ValueError("batch_store_unavailable") from None
    return copy.deepcopy(row)


def plan_batch(ready: list[dict], context: dict, limit: int = MAX_BATCH_CANDIDATES) -> dict:
    """Plan complete dependency components without mutating the trusted context."""
    if not isinstance(ready, list) or not isinstance(context, dict):
        raise ValueError("batch_input")
    if not shared_context_complete(context):
        raise ValueError("batch_context")
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH_CANDIDATES:
        raise ValueError("batch_limit")
    base = context.get("master_sha")
    policy_identity = context.get("policy_identity")
    control_epoch = context.get("control_epoch")
    if not isinstance(base, str) or not _GIT_SHA.fullmatch(base):
        raise ValueError("batch_base")
    if not isinstance(policy_identity, str) or not _SHA256.fullmatch(policy_identity):
        raise ValueError("batch_policy_identity")
    if type(control_epoch) is not int or control_epoch < 1:
        raise ValueError("batch_control_epoch")
    canonical_records = context.get("practices", {})
    receipts = context.get("receipts")
    if not isinstance(canonical_records, dict) or not isinstance(receipts, dict):
        raise ValueError("batch_context")

    groups = knowledge_domains.dependency_groups(ready, canonical_records)
    groups = sorted(groups, key=_group_priority)
    working = copy.deepcopy(context)
    selected = []
    omitted = []
    omission_reasons = []
    materialized = {}
    for group in groups:
        group_ids = [item["candidate_id"] for item in group]
        if len(selected) + len(group) > limit:
            omitted.append(group_ids)
            omission_reasons.append({"candidate_ids": group_ids, "reason": "batch_limit"})
            continue
        try:
            candidate_files = _materialize_component(group, working)
            _checked_files(candidate_files)
        except (ValueError, TypeError, KeyError) as exc:
            omitted.append(group_ids)
            # Never export raw exception text (it may contain untrusted content).
            code = str(exc) if isinstance(exc, ValueError) else ""
            if code not in {
                "source_update_context", "source_update_domain_conflict",
                "source_update_record_changed", "source_update_not_ready",
                "source_update_maintenance_fields", "source_update_operation",
                "selection_source_missing", "selection_cohort_evidence_incomplete",
                "batch_domain_component_mixed", "dependency_missing",
                "registration_target_evidence_missing",
                "registration_target_evidence_mismatch",
            }:
                code = "component_materialization_rejected"
            omission_reasons.append({"candidate_ids": group_ids, "reason": code})
            continue
        selected.extend(group)
        materialized.update(candidate_files)
        working = _updated_context(working, candidate_files)

    selected.sort(key=lambda item: item["candidate_id"])
    changed_records = _all_record_digests(context, working)
    if not selected:
        return {
            "schema_version": 1,
            "status": "NO_ELIGIBLE_COMPONENTS",
            "base": base,
            "items": [],
            "omitted_components": sorted(omitted),
            "omission_reasons": omission_reasons,
            "files": {},
            "file_digests": {},
            "record_digests": {},
            "expected_tree": None,
            "policy_identity": policy_identity,
            "control_epoch": context.get("control_epoch"),
        }
    items = []
    for candidate in selected:
        result = receipts[candidate["candidate_id"]]
        pointer = result.get("pointer") if isinstance(result, dict) else None
        decision = result.get("decision") if isinstance(result, dict) else None
        if not isinstance(pointer, dict) or set(pointer) != {
            "issue_number", "comment_id", "receipt_sha256",
        } or not isinstance(decision, dict):
            raise ValueError("batch_receipt")
        item_context = _candidate_context(context, candidate["candidate_id"])
        items.append({
            "candidate_id": candidate["candidate_id"],
            "candidate": copy.deepcopy(candidate),
            "receipt_pointer": copy.deepcopy(pointer),
            "receipt_sha256": pointer["receipt_sha256"],
            "revision_digest": revision_digest(candidate),
            "evidence_digest": item_context.get("evidence_digest"),
            "context_digest": item_context.get("context_digest"),
            "policy_identity": item_context.get("policy_identity"),
            "decision_kind": decision.get("kind"),
            "receipt_master_sha": decision.get("master_sha"),
            "receipt_workflow_blob_sha": decision.get("workflow_blob_sha"),
        })

    proposed_files = _checked_files(materialized)
    file_digests = {path: _sha256(text.encode("utf-8"))
                    for path, text in proposed_files.items()}
    identity = {
        "base": base,
        "policy_identity": policy_identity,
        "control_epoch": control_epoch,
        "items": items,
        "file_digests": file_digests,
        "record_digests": changed_records,
    }
    batch_id = _sha256(canonical(identity))
    receipt_path = f"adoptions/{batch_id}.json"
    receipt = {
        "schema_version": 1,
        "kind": "KNOWLEDGE_BATCH",
        "batch_id": batch_id,
        **identity,
    }
    proposed_files[receipt_path] = (
        json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    )
    file_digests[receipt_path] = _sha256(proposed_files[receipt_path].encode("utf-8"))
    tree_digest = _sha256(canonical({
        "base": base,
        "files": file_digests,
    }))
    return {
        "schema_version": 1,
        "batch_id": batch_id,
        "base": base,
        "items": items,
        "omitted_components": sorted(omitted),
        "omission_reasons": omission_reasons,
        "files": dict(sorted(proposed_files.items())),
        "file_digests": dict(sorted(file_digests.items())),
        "record_digests": changed_records,
        "expected_tree": tree_digest,
        "policy_identity": policy_identity,
        "control_epoch": context.get("control_epoch"),
    }
