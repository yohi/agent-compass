"""Pure typed domain planning and deterministic practice materialization."""
from __future__ import annotations

import copy
from datetime import date
import hashlib
import re

import adoption
import compass
import generator
import maintenance
from knowledge_policy import assess, placement_for_category
from knowledge_types import canonical, validate_candidate


_PRACTICE_ID = re.compile(r"BP-[0-9]+\Z")
_OUT_PATHS = {
    "registry/practices.json",
    "registry/generation.json",
    "registry/audit.json",
    "docs/BEST_PRACTICES.md",
}


def _record_key(candidate):
    if candidate["type"] in {"PRACTICE_UPDATE", "PRACTICE_RETIRE"}:
        return candidate["proposed"].get("practice_id")
    return None


def dependency_groups(candidates: list[dict], canonical: dict) -> list[list[dict]]:
    """Return stable undirected dependency/conflict components.

    Missing dependencies remain attached to their candidate and are rejected
    when the component is materialized; they do not contaminate other groups.
    """
    if not isinstance(candidates, list) or not isinstance(canonical, dict):
        raise ValueError("dependency_input")
    values = [validate_candidate(item) for item in candidates]
    ids = [item["candidate_id"] for item in values]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate_candidate_id")
    by_id = {item["candidate_id"]: item for item in values}
    parent = {candidate_id: candidate_id for candidate_id in ids}

    def find(item):
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left, right):
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[max(root_left, root_right)] = min(root_left, root_right)

    for item in values:
        for dependency in item["dependencies"]:
            if dependency in by_id:
                union(item["candidate_id"], dependency)

    records = {}
    for item in values:
        record_key = _record_key(item)
        if record_key is not None:
            records.setdefault(record_key, []).append(item["candidate_id"])
    for conflicts in records.values():
        for candidate_id in conflicts[1:]:
            union(conflicts[0], candidate_id)

    groups = {}
    for item in values:
        groups.setdefault(find(item["candidate_id"]), []).append(item)
    return [
        sorted(group, key=lambda item: item["candidate_id"])
        for _, group in sorted(groups.items())
    ]


def _ordered_group(group):
    if not isinstance(group, list) or not group:
        raise ValueError("empty_dependency_group")
    values = [validate_candidate(item) for item in group]
    by_id = {item["candidate_id"]: item for item in values}
    if len(by_id) != len(values):
        raise ValueError("duplicate_candidate_id")
    indegree = {candidate_id: 0 for candidate_id in by_id}
    outgoing = {candidate_id: [] for candidate_id in by_id}
    for item in values:
        for dependency in item["dependencies"]:
            if dependency not in by_id:
                raise ValueError("dependency_missing")
            outgoing[dependency].append(item["candidate_id"])
            indegree[item["candidate_id"]] += 1
    ready = sorted(candidate_id for candidate_id, degree in indegree.items() if degree == 0)
    ordered = []
    while ready:
        candidate_id = ready.pop(0)
        ordered.append(by_id[candidate_id])
        for child in sorted(outgoing[candidate_id]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
                ready.sort()
    if len(ordered) != len(values):
        raise ValueError("dependency_cycle")
    updated_records = [
        _record_key(item) for item in values if _record_key(item) is not None
    ]
    if len(updated_records) != len(set(updated_records)):
        raise ValueError("conflicting_practice_updates")
    return ordered


def _encode(value):
    return adoption.encode(value).encode("utf-8")


def _candidate_context(context, candidate_id):
    result = copy.deepcopy(context)
    bindings = context.get("candidate_contexts", {})
    if isinstance(bindings, dict) and isinstance(bindings.get(candidate_id), dict):
        binding = bindings[candidate_id]
        for field in (
            "verified_evidence", "evidence_digest", "context_digest",
            "policy_identity", "master_sha", "workflow_blob_sha",
            "control_epoch", "source_snapshots", "conflicts",
        ):
            if field in binding:
                result[field] = copy.deepcopy(binding[field])
    return result


def _evidence_excerpt(candidate, context):
    snapshots = context.get("source_snapshots")
    if not isinstance(snapshots, dict) or candidate["source_id"] not in snapshots:
        raise ValueError("evidence_snapshot_missing")
    snapshot = snapshots[candidate["source_id"]]
    source_evidence = next(
        (item for item in candidate["evidence"]
         if item["source_id"] == candidate["source_id"]),
        None,
    )
    if source_evidence is None:
        raise ValueError("primary_evidence_missing")
    content = snapshot["normalized_content"]
    locator = source_evidence["locator"]
    excerpt = content[locator["start"]:locator["end"]]
    excerpt = excerpt[:150]
    words = list(re.finditer(r"\S+", excerpt))
    if len(words) > 20:
        excerpt = excerpt[:words[19].end()]
    if len(excerpt) < 8:
        raise ValueError("evidence_quote_bound")
    return excerpt


def _validate_legacy_proposal(candidate, context, practices):
    source = context["sources"][candidate["source_id"]]
    excerpt = _evidence_excerpt(candidate, context)
    kind = candidate["type"]
    proposed = candidate["proposed"]
    if kind == "PRACTICE_ADD":
        action, practice_id = "add", ""
        status = "candidate"
        category = proposed["category"]
        en, ja, scope = proposed["en"], proposed["ja"], proposed["scope"]
    elif kind == "PRACTICE_UPDATE":
        action, practice_id = "amend", proposed["practice_id"]
        status = proposed["status"]
        category = proposed["category"]
        en, ja, scope = proposed["en"], proposed["ja"], proposed["scope"]
    else:
        practice_id = proposed["practice_id"]
        old = practices[practice_id]
        action = "deprecate" if proposed["status"] == "deprecated" else "supersede"
        status = proposed["status"]
        category = old["category"]
        en, ja, scope = old["en"], old["ja"], old["scope"]
    proposal = {
        "action": action,
        "practice_id": practice_id,
        "target": candidate["target"],
        "category": category,
        "status": status,
        "en": en,
        "ja": ja,
        "scope": scope,
        "reason": "Authenticated evidence-bound candidate passed deterministic policy.",
        "evidence_quote": excerpt,
    }
    row = {
        "identity": candidate["provenance"]["registry_sha256"],
        "fingerprint": candidate["source_sha256"],
        "cursor": 0,
        "origin": "initial",
    }
    try:
        maintenance.validate_proposals(
            {"proposals": [proposal]},
            source,
            row,
            practices,
            context["source_snapshots"][candidate["source_id"]]["normalized_content"],
            maintenance.config(),
            "gemini-3.8-flash",
            False,
        )
    except (ValueError, TypeError, KeyError):
        raise ValueError("existing_practice_validator_rejected") from None


def _next_practice_id(practices):
    numbers = [
        int(key[3:])
        for key in practices
        if isinstance(key, str) and _PRACTICE_ID.fullmatch(key)
    ]
    return f"BP-{max(numbers, default=0) + 1:03d}"


def _set_placement(generation, practice_id, category):
    placement = placement_for_category(category)
    if placement["placement"] == "instruction":
        raise ValueError("standing_instruction_unsupported")
    generation["placements"] = [
        row for row in generation["placements"] if row.get("id") != practice_id
    ]
    generation["placements"].append({"id": practice_id, **placement})


def _validate_generation(generation, targets, practices):
    if not isinstance(generation, dict) or set(generation) != {
        "schema_version", "harnesses", "frameworks", "placements",
    } or type(generation["schema_version"]) is not int or generation["schema_version"] != 1:
        raise ValueError("generation_shape")
    if not isinstance(generation["harnesses"], dict):
        raise ValueError("generation_harnesses")
    for target_id, row in generation["harnesses"].items():
        if target_id not in targets or targets[target_id]["kind"] != "harness" \
                or not isinstance(row, dict) \
                or not all(isinstance(row.get(field), str) and row[field].strip()
                           for field in ("native_file", "en", "ja")):
            raise ValueError("generation_harness")
    if not isinstance(generation["frameworks"], list) \
            or len(generation["frameworks"]) != len(set(generation["frameworks"])) \
            or any(item not in targets or targets[item]["kind"] != "common" or item == "common"
                   for item in generation["frameworks"]):
        raise ValueError("generation_frameworks")
    if not isinstance(generation["placements"], list):
        raise ValueError("generation_placements")
    seen = set()
    for row in generation["placements"]:
        if not isinstance(row, dict) or row.get("id") not in practices \
                or row["id"] in seen or row.get("placement") not in generator.PLACEMENTS:
            raise ValueError("generation_placement")
        seen.add(row["id"])
        if row["placement"] == "instruction":
            practice = practices[row["id"]]
            if practice["category"] in {"reasoning", "tools", "integration", "migration"} \
                    or not isinstance(row.get("instruction"), dict) \
                    or not all(isinstance(row["instruction"].get(lang), str)
                               and row["instruction"][lang].strip()
                               for lang in ("en", "ja")):
                raise ValueError("generation_instruction")
        if row["placement"] == "configuration" \
                and row.get("configuration_kind") not in {
                    "api-or-runtime", "permissions", "integration",
                }:
            raise ValueError("generation_configuration")


def _detach_audit_evidence(audit, practice_id):
    for rule in audit.get("rules", []):
        rule["evidence"] = [
            item for item in rule.get("evidence", []) if item != practice_id
        ]


def _apply_practice(candidate, context):
    sources = context["sources"]
    targets = context["targets"]
    practices = context["practices"]
    generation = context["generation"]
    audit = context["audit"]
    if candidate["target"] not in targets:
        raise ValueError("unknown_practice_target")
    if candidate["source_id"] not in sources:
        raise ValueError("unknown_practice_source")

    _validate_legacy_proposal(candidate, context, practices)
    kind = candidate["type"]
    proposed = candidate["proposed"]
    today = context.get("today_utc")
    try:
        parsed_date = date.fromisoformat(today) if isinstance(today, str) else None
    except ValueError:
        parsed_date = None
    if parsed_date is None or parsed_date.isoformat() != today:
        raise ValueError("review_date_invalid")

    if kind == "PRACTICE_ADD":
        practice_id = _next_practice_id(practices)
        record = {
            "id": practice_id,
            "target": candidate["target"],
            "category": proposed["category"],
            "status": proposed["status"],
            "en": proposed["en"],
            "ja": proposed["ja"],
            "evidence": list(dict.fromkeys(item["source_id"] for item in candidate["evidence"])),
            "scope": proposed["scope"],
            "local_eval": "not_verified",
            "reviewed": today,
        }
        practices[practice_id] = record
        _set_placement(generation, practice_id, proposed["category"])
        return

    practice_id = proposed["practice_id"]
    old = practices.get(practice_id)
    if not isinstance(old, dict) \
            or candidate["expected_record_digest"] != hashlib.sha256(canonical(old)).hexdigest():
        raise ValueError("prior_record_changed_during_materialization")
    if kind == "PRACTICE_RETIRE":
        updated = copy.deepcopy(old)
        updated["status"] = proposed["status"]
        updated["reviewed"] = today
        practices[practice_id] = updated
        generation["placements"] = [
            row for row in generation["placements"] if row.get("id") != practice_id
        ]
        return

    updated = copy.deepcopy(old)
    updated.update({
        "category": proposed["category"],
        "status": proposed["status"],
        "en": proposed["en"],
        "ja": proposed["ja"],
        "scope": proposed["scope"],
        "local_eval": "not_verified",
        "reviewed": today,
    })
    updated["evidence"] = list(dict.fromkeys(
        [*old["evidence"], *(item["source_id"] for item in candidate["evidence"])]
    ))
    practices[practice_id] = updated
    if any(old.get(field) != updated.get(field) for field in ("en", "ja", "scope", "category")):
        _detach_audit_evidence(audit, practice_id)
    _set_placement(generation, practice_id, proposed["category"])


def materialize_group(group: list[dict], context: dict) -> dict[str, bytes]:
    """Build an allowlisted file map or raise, leaving the entire component held."""
    ordered = _ordered_group(group)
    if not isinstance(context, dict):
        raise ValueError("materialization_context")
    receipts = context.get("receipts", {})
    if not isinstance(receipts, dict):
        raise ValueError("materialization_receipts")
    working = copy.deepcopy(context)
    for candidate in ordered:
        candidate_context = _candidate_context(working, candidate["candidate_id"])
        result = assess(
            candidate,
            receipts.get(candidate["candidate_id"]),
            candidate_context,
        )
        if result["disposition"] != "READY":
            raise ValueError("candidate_not_ready:" + result["reason"])
        _apply_practice(candidate, working)

    sources = compass.index(list(working["sources"].values()))
    targets = compass.index(list(working["targets"].values()))
    practices = compass.index(list(working["practices"].values()))
    generation = working["generation"]
    _validate_generation(generation, targets, practices)
    if set(working["audit"]) != {"schema_version", "advisory_line_count", "rules"}:
        raise ValueError("audit_shape")
    if type(working["audit"]["schema_version"]) is not int \
            or working["audit"]["schema_version"] != 1 \
            or type(working["audit"]["advisory_line_count"]) is not int \
            or working["audit"]["advisory_line_count"] <= 0 \
            or not isinstance(working["audit"]["rules"], list):
        raise ValueError("audit_shape")
    for rule in working["audit"]["rules"]:
        if not isinstance(rule, dict) or not isinstance(rule.get("evidence"), list) \
                or not set(rule["evidence"]) <= set(practices):
            raise ValueError("audit_evidence")

    files = {
        "registry/practices.json": _encode(list(practices.values())),
        "registry/generation.json": _encode(generation),
        "registry/audit.json": _encode(working["audit"]),
        "docs/BEST_PRACTICES.md": compass.render(sources, targets, practices).encode("utf-8"),
    }
    if set(files) != _OUT_PATHS or any(not isinstance(value, bytes) for value in files.values()):
        raise ValueError("materialization_write_scope")
    return files
