"""Pure typed domain planning and deterministic practice materialization."""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re

import adoption
import compass
import discovery
import generator
import maintenance
import registration
from knowledge_policy import assess, placement_for_category
from knowledge_state import _validate_receipt
from knowledge_types import canonical, revision_digest, validate_candidate


_PRACTICE_ID = re.compile(r"BP-[0-9]+\Z")
_OUT_PATHS = {
    "registry/practices.json",
    "registry/generation.json",
    "registry/audit.json",
    "docs/BEST_PRACTICES.md",
}
_MAINTENANCE_STATUS = {
    "VERIFIED_UNCHANGED", "VERIFIED_CHANGED", "VERIFIED_WITHDRAWN",
    "UNAVAILABLE", "INCOMPLETE", "SUPPRESSED", "STALE", "WITHDRAWN",
}
_ERROR_CODES = {
    "timeout", "network_or_io_error", "decode_error", "endpoint_not_allowed",
    "unsupported_content_type", "size_limit", "empty_or_short_content",
    "invalid_response", "incomplete_document",
}
_REVALIDATION_WINDOW_DAYS = 7
_REVALIDATION_SLOTS = 10
_REVALIDATION_RESERVED_NONURGENT = 2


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
            "control_epoch", "source_snapshots", "registration_snapshots",
            "discovery_indexes", "observed_candidates", "sources", "targets",
            "practices", "conflicts", "verified_prior_decision_pointer",
            "today_utc",
        ):
            if field in binding:
                result[field] = copy.deepcopy(binding[field])
    return result


def _registration_candidate(
    *,
    index,
    observation,
    text,
    kind,
    value,
    target_id,
    target_name,
    source_id,
    source_url,
    source_candidate_id=None,
    registry_digest,
    assessment_target=None,
    expected_record_digest=None,
    lifecycle="unknown",
    evidence_quote=None,
):
    quote = evidence_quote or value
    if kind == "SOURCE_REGISTER" and value not in text:
        quote = text[:150]
        words = list(re.finditer(r"\S+", quote))
        if len(words) > 20:
            quote = quote[:words[19].end()]
    start = text.find(quote)
    if start < 0:
        return None
    end = start + len(quote)
    if kind != "SOURCE_REGISTER" \
            and not registration.literal_model(quote, value):
        return None
    source_hash = observation["sha256"]
    locator = {
        "unit": "unicode-codepoint",
        "start": start,
        "end": end,
        "excerpt_sha256": hashlib.sha256(text[start:end].encode("utf-8")).hexdigest(),
    }
    candidate_kind = "link" if kind == "SOURCE_REGISTER" else "model-mention"
    proposed = {
        "index": index["id"],
        "candidate_kind": candidate_kind,
        "candidate_value": value,
        "target_id": target_id,
        "target_name": target_name,
        "source_id": source_id,
        "source_url": source_url,
        "source_kind": "official-docs",
        "source_format": index["format"],
        "lifecycle": lifecycle,
    }
    candidate_identity = _new_candidate_id([
        "official-index-registration-v1",
        kind,
        index["id"],
        value,
        source_hash,
    ])
    candidate = {
        "schema_version": 1,
        "candidate_id": candidate_identity,
        "revision": 1,
        "type": kind,
        "operation_kind": "SEMANTIC",
        "target": assessment_target or index["target"],
        "source_id": index["id"],
        "source_sha256": source_hash,
        "evidence": [{
            "source_id": index["id"],
            "source_sha256": source_hash,
            "locator": locator,
        }],
        "proposed": proposed,
        "expected_record_digest": expected_record_digest,
        "dependencies": [source_candidate_id] if source_candidate_id else [],
        "risk": "LOW",
        "state": "DISCOVERED",
        "attempts": {
            "extraction": 0, "curation": 0, "recovery": 0,
            "revision": 0, "evidence": 0,
        },
        "provenance": {
            "origin": "official-index-discovery",
            "source_snapshot": {
                "sha256": source_hash,
                "chunk": {"start": start, "end": end},
            },
            "registry_sha256": registry_digest,
            "checked_at": observation["checked_at"],
            "model_route": {
                "provider": "discovery",
                "model": "official-index-observation",
            },
            "parent_revision_digest": None,
        },
    }
    return validate_candidate(candidate)


def _explicit_lifecycle(text, model):
    markers = (
        (
            "generally-available",
            re.compile(
                r"\b(?:is|are)\s+(?:now\s+)?generally available\b"
                r"|\b(?:is|are)\s+(?:now\s+)?GA\b",
                re.IGNORECASE,
            ),
        ),
        (
            "deprecated",
            re.compile(
                r"\b(?:is|are|has been)\s+deprecated\b",
                re.IGNORECASE,
            ),
        ),
        (
            "retired",
            re.compile(r"\b(?:is|are|has been)\s+retired\b", re.IGNORECASE),
        ),
        (
            "preview",
            re.compile(
                r"\b(?:is|are)\s+(?:currently\s+)?(?:in\s+)?preview\b",
                re.IGNORECASE,
            ),
        ),
    )
    negation = re.compile(
        r"\b(?:not|never|no longer|isn't|is not|wasn't|was not|no)\b"
        r".{0,48}\b(?:generally available|GA|deprecated|retired|preview)\b"
        r"|\b(?:generally available|GA|deprecated|retired|preview)\b"
        r".{0,48}\b(?:not|never|no longer|isn't|is not|wasn't|was not)\b",
        re.IGNORECASE,
    )
    uncertainty = re.compile(
        r"\b(?:may|might|could|possibly|uncertain|unclear|unknown|whether)\b",
        re.IGNORECASE,
    )
    matches = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        sentence = sentence.strip()
        if not registration.literal_model(sentence, model):
            continue
        states = [state for state, marker in markers if marker.search(sentence)]
        if not states:
            continue
        if len(states) != 1 or negation.search(sentence) or uncertainty.search(sentence):
            return None, None
        matches.append((states[0], sentence))
    if not matches or len({state for state, _ in matches}) != 1:
        return None, None
    return matches[0]


def discover_candidates(indexes: dict, observations: list[dict], canonical: dict) -> list[dict]:
    """Build stable, untrusted candidates only from current observations of trusted indexes."""
    if not isinstance(indexes, dict) or not isinstance(observations, list) \
            or not isinstance(canonical, dict):
        raise ValueError("registration_discovery_input")
    targets = canonical.get("targets")
    sources = canonical.get("sources")
    if not isinstance(targets, dict) or not isinstance(sources, dict):
        raise ValueError("registration_canonical_registry")
    trusted_indexes = discovery.load_indexes(targets)
    for index_id, index in indexes.items():
        if not isinstance(index_id, str) or index_id not in trusted_indexes \
                or index != trusted_indexes[index_id]:
            raise ValueError("registration_untrusted_index")
    registry_digest = hashlib.sha256(canonical_bytes({
        "sources": sources,
        "targets": targets,
        "practices": canonical.get("practices", {}),
    })).hexdigest()
    by_observation = {}
    for observation in observations:
        if not isinstance(observation, dict):
            raise ValueError("registration_observation")
        index_id = observation.get("id")
        if not isinstance(index_id, str):
            raise ValueError("registration_observation_index")
        index = indexes.get(index_id)
        if index is None:
            raise ValueError("registration_observation_index")
        text = observation.get("normalized_content")
        if not isinstance(text, str) or observation.get("complete") is not True \
                or observation.get("final_url") != index["url"] \
                or hashlib.sha256(text.encode("utf-8")).hexdigest() != observation.get("sha256"):
            raise ValueError("registration_observation_stale")
        checked_at = observation.get("checked_at")
        if not isinstance(checked_at, str) \
                or re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", checked_at) is None:
            raise ValueError("registration_observation_time")
        pairs = observation.get("candidates")
        if not isinstance(pairs, list):
            raise ValueError("registration_observation_candidates")
        normalized_pairs = []
        for item in pairs:
            if not isinstance(item, (tuple, list)) or len(item) != 2 \
                    or item[0] not in {"link", "model-mention"} \
                    or not isinstance(item[1], str):
                raise ValueError("registration_observation_candidate")
            normalized_pairs.append((item[0], item[1]))
        normalized_pairs = sorted(
            set(normalized_pairs), key=lambda pair: (pair[0], pair[1]),
        )
        normalized_observation = copy.deepcopy(observation)
        normalized_observation["candidates"] = normalized_pairs
        key = (index_id, observation["sha256"])
        if key in by_observation and by_observation[key] != normalized_observation:
            raise ValueError("registration_observation_conflict")
        by_observation[key] = normalized_observation

    result = []
    for (index_id, _), observation in sorted(by_observation.items()):
        index = indexes[index_id]
        text = observation["normalized_content"]
        pairs = observation["candidates"]
        observed_links = {
            value for kind, value in pairs
            if kind == "link"
            and discovery.candidate_url(value, index["url"], index) == value
        }
        source_candidates = {}
        target = targets.get(index["target"])
        if not isinstance(target, dict) or target.get("id") != index["target"]:
            raise ValueError("registration_index_target")
        for value in sorted(observed_links):
            if any(
                row.get("url", "").rstrip("/") == value.rstrip("/")
                and row.get("target") == index["target"]
                for row in sources.values()
                if isinstance(row, dict)
            ):
                continue
            source_id = "discovered-" + _new_candidate_id(
                [index_id, value, observation["sha256"]],
            )[:24]
            candidate = _registration_candidate(
                index=index,
                observation=observation,
                text=text,
                kind="SOURCE_REGISTER",
                value=value,
                target_id=index["target"],
                target_name=target["name"],
                source_id=source_id,
                source_url=value,
                registry_digest=registry_digest,
            )
            if candidate is not None:
                source_candidates[value] = candidate
                result.append(candidate)

        for kind, value in pairs:
            if kind != "model-mention" \
                    or not any(value.startswith(prefix) for prefix in index["model_prefixes"]) \
                    or not re.search(r"\d", value) \
                    or not registration.literal_model(text, value):
                continue
            lifecycle, lifecycle_quote = _explicit_lifecycle(text, value)
            existing_model = targets.get(value)
            if existing_model is not None:
                if not isinstance(existing_model, dict):
                    continue
                existing_lifecycle = existing_model.get("lifecycle")
                existing_lifecycle = existing_lifecycle.get("status") \
                    if isinstance(existing_lifecycle, dict) else None
                if existing_model.get("kind") != "model" \
                        or existing_model.get("id") != value \
                        or lifecycle is None \
                        or lifecycle == existing_lifecycle:
                    continue
                lifecycle_kind = "MODEL_LIFECYCLE_UPDATE"
            else:
                lifecycle_kind = "MODEL_REGISTER"
                lifecycle = lifecycle or "unknown"
                lifecycle_quote = lifecycle_quote or value
            related_link = next(
                (link for link in sorted(observed_links)
                 if value.casefold() in link.casefold()),
                None,
            )
            source_candidate = source_candidates.get(related_link)
            registration_target = value if existing_model is not None else index["target"]
            existing_source = next(
                (row for row in sources.values()
                 if isinstance(row, dict)
                 and row.get("url", "").rstrip("/") == (related_link or index["url"]).rstrip("/")
                 and row.get("target") == registration_target),
                None,
            )
            if existing_source is not None:
                proposed_source_id = existing_source["id"]
            else:
                proposed_source_id = "discovered-" + _new_candidate_id(
                    [index_id, related_link or value, value, observation["sha256"]],
                )[:24]
            candidate = _registration_candidate(
                index=index,
                observation=observation,
                text=text,
                kind=lifecycle_kind,
                value=value,
                target_id=value,
                target_name=(
                    existing_model["name"] if existing_model is not None else value
                ),
                source_id=proposed_source_id,
                source_url=related_link or index["url"],
                source_candidate_id=(
                    source_candidate["candidate_id"] if source_candidate else None
                ),
                registry_digest=registry_digest,
                assessment_target=(
                    value if existing_model is not None else index["target"]
                ),
                expected_record_digest=(
                    hashlib.sha256(canonical_bytes(existing_model)).hexdigest()
                    if existing_model is not None else None
                ),
                lifecycle=lifecycle,
                evidence_quote=lifecycle_quote,
            )
            if candidate is not None:
                result.append(candidate)
    return sorted(result, key=lambda item: item["candidate_id"])


def canonical_bytes(value):
    return canonical(value)


def _utc_day(value):
    try:
        parsed = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != value:
        raise ValueError("maintenance_date_invalid")
    return parsed


def _utc_stamp(day):
    return day.isoformat() + "T00:00:00Z"


def _valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _valid_git_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _valid_pointer(value):
    return isinstance(value, dict) and set(value) == {
        "issue_number", "comment_id", "receipt_sha256",
    } and type(value["issue_number"]) is int and value["issue_number"] > 0 \
        and type(value["comment_id"]) is int and value["comment_id"] > 0 \
        and _valid_digest(value["receipt_sha256"])


def _canonical_admission_pointer(evidence, context, source_hash):
    admissions = context.get("canonical_admissions")
    proof = admissions.get(evidence["id"]) if isinstance(admissions, dict) else None
    if not isinstance(proof, dict) or set(proof) != {
        "status", "ancestor", "merge_sha", "source_sha256",
        "record_sha256", "policy_identity", "prior_decision_pointer",
    }:
        return None
    pointer = proof["prior_decision_pointer"]
    if proof["status"] != "MERGED" or proof["ancestor"] is not True \
            or not _valid_git_sha(proof["merge_sha"]) \
            or proof["source_sha256"] != source_hash \
            or proof["record_sha256"] != hashlib.sha256(canonical(evidence)).hexdigest() \
            or proof["policy_identity"] != context.get("policy_identity") \
            or not _valid_pointer(pointer):
        return None
    return copy.deepcopy(pointer)


def _prior_pointer(evidence, context, source_hash):
    if context.get("receipt_log_status") == "EXPIRED":
        return _canonical_admission_pointer(evidence, context, source_hash)
    admissions = context.get("canonical_admissions")
    proof = admissions.get(evidence["id"]) if isinstance(admissions, dict) else None
    if isinstance(proof, dict):
        pointer = _canonical_admission_pointer(evidence, context, source_hash)
        if pointer is not None:
            return pointer
    pointers = context.get("prior_decision_pointers")
    pointer = pointers.get(evidence["id"]) if isinstance(pointers, dict) else None
    return copy.deepcopy(pointer) if _valid_pointer(pointer) else None


def _evidence_binding(row, source, *, source_hash=None):
    source_hash = source_hash or row.get("source_sha256") or source.get("content_sha256")
    locator = row.get("evidence_locator")
    if not _valid_digest(source_hash) or not isinstance(locator, dict) \
            or set(locator) != {"unit", "start", "end", "excerpt_sha256"} \
            or locator.get("unit") != "unicode-codepoint" \
            or type(locator.get("start")) is not int or locator["start"] < 0 \
            or type(locator.get("end")) is not int or locator["end"] <= locator["start"] \
            or not _valid_digest(locator.get("excerpt_sha256")):
        return None
    return {
        "source_id": source["id"],
        "source_sha256": source_hash,
        "locator": copy.deepcopy(locator),
    }


def _new_candidate_id(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _make_domain_candidate(
    source,
    context,
    today,
    *,
    candidate_type,
    operation_kind,
    proposed,
    evidence,
    identity_parts,
    expected_record_digest=None,
    source_hash=None,
    state="VALIDATED",
):
    if source_hash is None and operation_kind != "SUPPRESS":
        raise ValueError("maintenance_source_hash")
    if source_hash is not None and not _valid_digest(source_hash):
        raise ValueError("maintenance_source_hash")
    bindings = copy.deepcopy(evidence)
    if source_hash is None:
        bindings = []
        snapshot = {"sha256": None, "chunk": None}
    else:
        if not bindings:
            raise ValueError("maintenance_evidence_locator_missing")
        locator = bindings[0]["locator"]
        snapshot = {
            "sha256": source_hash,
            "chunk": {"start": locator["start"], "end": locator["end"]},
        }
    candidate_id = _new_candidate_id(identity_parts)
    candidate = {
        "schema_version": 1,
        "candidate_id": candidate_id,
        "revision": 1,
        "type": candidate_type,
        "operation_kind": operation_kind,
        "target": source["target"],
        "source_id": source["id"],
        "source_sha256": source_hash,
        "evidence": bindings,
        "proposed": copy.deepcopy(proposed),
        "expected_record_digest": expected_record_digest,
        "dependencies": [],
        "risk": "LOW",
        "state": state,
        "attempts": {
            "extraction": 0, "curation": 0, "recovery": 0,
            "revision": 0, "evidence": 0,
        },
        "provenance": {
            "origin": "source-maintenance",
            "source_snapshot": snapshot,
            "registry_sha256": context["registry_sha256"],
            "checked_at": _utc_stamp(today),
            "model_route": {"provider": "maintenance", "model": "offline-no-inference"},
            "parent_revision_digest": None,
        },
    }
    return validate_candidate(candidate)


def _observation_id(source, today, source_hash, evidence_rows, operation_kind, status, error):
    prior_digest = hashlib.sha256(canonical(evidence_rows)).hexdigest()
    observed_hash = source_hash if source_hash is not None else error or status
    return _new_candidate_id([
        source["id"],
        today.isoformat(),
        observed_hash,
        sorted(row["id"] for row in evidence_rows),
        prior_digest,
        operation_kind,
    ])


def _maintenance_entry(candidate, *, observation_id, status, pointer, reason):
    return {
        "candidate": candidate,
        "observation": {
            "observation_id": observation_id,
            "source_id": candidate["source_id"],
            "operation_kind": candidate["operation_kind"],
            "fetch_status": status,
            "source_sha256": candidate["source_sha256"],
            "locator_digest": hashlib.sha256(canonical(candidate["evidence"])).hexdigest()
            if candidate["source_sha256"] is not None else None,
            "prior_decision_pointer": copy.deepcopy(pointer),
            "reason": reason,
        },
    }


def _source_pointer(source, context, fallback=None):
    if context.get("receipt_log_status") == "EXPIRED":
        return _canonical_admission_pointer(
            source, context, source.get("content_sha256"),
        )
    pointers = context.get("source_decision_pointers")
    pointer = pointers.get(source["id"]) if isinstance(pointers, dict) else None
    if _valid_pointer(pointer):
        return copy.deepcopy(pointer)
    return copy.deepcopy(fallback) if _valid_pointer(fallback) else None


def _source_evidence(source, evidence_rows, context, content=None, source_hash=None):
    if evidence_rows:
        result = _evidence_binding(evidence_rows[0], source, source_hash=source_hash)
        if result is not None:
            return [result]
    locators = context.get("source_locators")
    locator = locators.get(source["id"]) if isinstance(locators, dict) else None
    if content is not None and source_hash is not None and len(content) > 0:
        locator = {
            "unit": "unicode-codepoint",
            "start": 0,
            "end": len(content),
            "excerpt_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        }
    if not isinstance(locator, dict) or set(locator) != {
        "unit", "start", "end", "excerpt_sha256",
    }:
        return []
    if source_hash is None or not _valid_digest(source_hash) \
            or locator.get("unit") != "unicode-codepoint" \
            or type(locator.get("start")) is not int or type(locator.get("end")) is not int \
            or locator["start"] < 0 or locator["end"] <= locator["start"] \
            or not _valid_digest(locator.get("excerpt_sha256")):
        return []
    return [{
        "source_id": source["id"],
        "source_sha256": source_hash,
        "locator": copy.deepcopy(locator),
    }]


def _semantic_source_candidate(source, context, today, content, source_hash, observation_id):
    if not content or not source_hash:
        return None
    evidence = _source_evidence(source, [], context, content, source_hash)
    if not evidence:
        return None
    return _make_domain_candidate(
        source,
        context,
        today,
        candidate_type="SOURCE_UPDATE",
        operation_kind="SEMANTIC",
        proposed={
            "verification_state": "STALE",
            "content_sha256": source_hash,
            "reassessment_required": True,
        },
        evidence=evidence,
        identity_parts=["source-semantic-review", source["id"], observation_id],
        expected_record_digest=hashlib.sha256(canonical(source)).hexdigest(),
        source_hash=source_hash,
        state="DISCOVERED",
    )


def select_revalidation(
    sources: list[dict],
    evidence: list[dict],
    observations: list[dict],
    today_utc: str,
    limit: int = _REVALIDATION_SLOTS,
) -> list[dict]:
    """Select due sources deterministically, even when discovery is empty."""
    today = _utc_day(today_utc)
    if type(limit) is not int or not 1 <= limit <= _REVALIDATION_SLOTS:
        raise ValueError("revalidation_limit")
    if not isinstance(sources, list) or not isinstance(evidence, list) \
            or not isinstance(observations, list):
        raise ValueError("revalidation_input")
    by_id = {}
    for source in sources:
        if not isinstance(source, dict) or not isinstance(source.get("id"), str) \
                or not source["id"]:
            raise ValueError("revalidation_source")
        by_id.setdefault(source["id"], copy.deepcopy(source))
    observation_kinds = {}
    for item in observations:
        if not isinstance(item, dict) or not isinstance(item.get("source_id"), str):
            raise ValueError("revalidation_observation")
        kind = item.get("kind")
        if kind in {"conflict", "withdrawal", "unavailable", "changed"}:
            observation_kinds.setdefault(item["source_id"], set()).add(kind)
    evidence_by_source = {}
    for row in evidence:
        if isinstance(row, dict) and isinstance(row.get("source"), str):
            evidence_by_source.setdefault(row["source"], []).append(row)

    urgent, routine, changed_only = [], [], []
    due_limit = today + timedelta(days=_REVALIDATION_WINDOW_DAYS)
    for source_id, source in by_id.items():
        last_attempt = source.get("last_attempt_at")
        if isinstance(last_attempt, str) and last_attempt[:10] == today.isoformat():
            continue
        state = source.get("verification_state", "UNVERIFIED")
        signals = observation_kinds.get(source_id, set())
        if signals - {"changed"} or state in {"UNAVAILABLE", "WITHDRAWN"}:
            reason = sorted(signals)[0] if signals else state.lower()
            attempt_order = last_attempt if isinstance(last_attempt, str) else ""
            urgent.append((1, attempt_order, source_id, reason))
            continue
        if state == "STALE":
            expiry = source.get("expires")
            if expiry is None:
                inspected = source.get("inspected")
                if isinstance(inspected, str):
                    expiry = (_utc_day(inspected) + timedelta(days=90)).isoformat()
            if expiry is not None:
                expires = _utc_day(expiry)
                if expires <= today:
                    urgent.append((0, expires.isoformat(), source_id, "expired"))
                    continue
            routine.append((
                1, today.isoformat(), source_id,
                "changed" if signals else "stale",
            ))
            continue
        if state not in {"ACTIVE", "UNVERIFIED"}:
            continue
        expiry = source.get("expires")
        if expiry is None:
            inspected = source.get("inspected")
            if isinstance(inspected, str):
                expiry = (_utc_day(inspected) + timedelta(days=90)).isoformat()
        if expiry is not None:
            expires = _utc_day(expiry)
            if expires <= today:
                urgent.append((0, expires.isoformat(), source_id, "expired"))
            elif expires <= due_limit:
                routine.append((
                    0, expires.isoformat(), source_id,
                    "expires_within_seven_days",
                ))
            if expires <= today or expires <= due_limit:
                continue
        if state == "UNVERIFIED" or source.get("content_sha256") is None:
            routine.append((1, today.isoformat(), source_id, "unverified_source"))
        elif evidence_by_source.get(source_id) and not all(
            row.get("state") == "ACTIVE" for row in evidence_by_source[source_id]
        ):
            routine.append((1, today.isoformat(), source_id, "evidence_not_active"))
        elif signals:
            changed_only.append((source_id, "changed"))

    urgent.sort()
    # UTC-day rotation ages flexible pools without durable state. Full STALE
    # pools rotate too, because a later context fit can evict most selections.
    # Sorting identities before rotation keeps the result reproducible for the
    # same input and date.
    priority_groups = {}
    for item in routine:
        priority_groups.setdefault(item[0], []).append(item)

    def rotated_subset(items, slots, *, rotate_full_pool=False):
        if not items or slots <= 0:
            return []
        offset = today.toordinal() % len(items)
        rotated = items[offset:] + items[:offset]
        if slots >= len(items):
            if rotate_full_pool:
                return rotated
            stale_indexes = [
                index for index, item in enumerate(items)
                if len(item) > 3 and item[3] == "stale"
            ]
            if not stale_indexes:
                return items
            stale_items = [items[index] for index in stale_indexes]
            stale_offset = today.toordinal() % len(stale_items)
            rotated_stale = stale_items[stale_offset:] + stale_items[:stale_offset]
            result = list(items)
            for index, item in zip(stale_indexes, rotated_stale):
                result[index] = item
            return result
        return [
            rotated[(index * len(rotated)) // slots]
            for index in range(slots)
        ]

    routine = []
    flexible_slots = max(0, limit - min(len(urgent), limit))
    for priority in sorted(priority_groups):
        group = sorted(priority_groups[priority], key=lambda item: (item[1], item[2]))
        chosen = rotated_subset(
            group, flexible_slots,
            rotate_full_pool=all(item[3] == "stale" for item in group),
        )
        routine.extend(chosen)
        flexible_slots -= len(chosen)
    changed_only.sort()
    chosen_urgent = urgent[:limit]
    chosen_routine = routine
    remaining = max(0, limit - len(chosen_urgent) - len(chosen_routine))
    chosen_changed = rotated_subset(changed_only, remaining)
    selected = [
        {"source_id": source_id, "priority": "PROTECTIVE", "reason": reason}
        for _, _, source_id, reason in chosen_urgent
    ]
    selected.extend(
        {"source_id": source_id, "priority": "DUE", "reason": reason}
        for _, _, source_id, reason in chosen_routine
    )
    selected.extend(
        {"source_id": source_id, "priority": "DUE", "reason": reason}
        for source_id, reason in chosen_changed
    )
    return selected


def observe_source(
    source: dict,
    fetch_result: dict,
    context: dict,
    today_utc: str,
) -> list[dict]:
    """Turn one bounded source observation into typed semantic or maintenance work."""
    today = _utc_day(today_utc)
    if not isinstance(source, dict) or not isinstance(context, dict) \
            or not isinstance(fetch_result, dict):
        raise ValueError("source_observation_input")
    source_id = source.get("id")
    target = source.get("target")
    if not isinstance(source_id, str) or not isinstance(target, str):
        raise ValueError("source_observation_identity")
    registry_sha = context.get("registry_sha256")
    if not _valid_digest(registry_sha):
        raise ValueError("source_observation_registry")
    evidence_rows = context.get("evidence", [])
    if not isinstance(evidence_rows, list):
        raise ValueError("source_observation_evidence")
    evidence_rows = [
        copy.deepcopy(row) for row in evidence_rows
        if isinstance(row, dict) and row.get("source") == source_id
    ]
    evidence_rows.sort(key=lambda row: row.get("id", ""))
    status = fetch_result.get("status")
    if not isinstance(status, str) or status not in _MAINTENANCE_STATUS:
        raise ValueError("source_observation_status")
    old_hash = source.get("content_sha256")
    if old_hash is not None and not _valid_digest(old_hash):
        raise ValueError("source_observation_hash")
    content = fetch_result.get("normalized_content")
    final_url = fetch_result.get("final_url")
    observed_hash = fetch_result.get("sha256")
    verified_status = status in {
        "VERIFIED_UNCHANGED", "VERIFIED_CHANGED", "VERIFIED_WITHDRAWN",
    }
    if verified_status:
        if not isinstance(content, str) or fetch_result.get("complete") is not True \
                or final_url != source.get("url"):
            status = "INCOMPLETE"
            content = None
            observed_hash = None
        else:
            actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if observed_hash != actual_hash:
                status = "INCOMPLETE"
                content = None
                observed_hash = None
            else:
                observed_hash = actual_hash
                if status != "VERIFIED_WITHDRAWN":
                    status = "VERIFIED_UNCHANGED" if actual_hash == old_hash \
                        else "VERIFIED_CHANGED"
    error = fetch_result.get("error")
    if not isinstance(error, str) or error not in _ERROR_CODES:
        error = "unavailable" if status == "UNAVAILABLE" else (
            "incomplete_document" if status == "INCOMPLETE" else None
        )
    conflicts = context.get("conflicts", [])
    conflict = isinstance(conflicts, list) and any(
        isinstance(item, dict) and item.get("source_id") == source_id
        for item in conflicts
    )
    if conflict and status == "VERIFIED_UNCHANGED":
        status = "STALE"
        error = "conflict"

    active_evidence = [
        row for row in evidence_rows
        if row.get("state") not in {"WITHDRAWN", "UNVERIFIED"}
    ]
    affected_ids = [row.get("id") for row in active_evidence if isinstance(row.get("id"), str)]
    prior_digest = hashlib.sha256(canonical(evidence_rows)).hexdigest()
    reason = error or {
        "VERIFIED_UNCHANGED": "verified_unchanged",
        "VERIFIED_CHANGED": "verified_changed",
        "VERIFIED_WITHDRAWN": "verified_withdrawal",
        "UNAVAILABLE": "fetch_unavailable",
        "INCOMPLETE": "fetch_incomplete",
        "STALE": "source_conflict",
        "WITHDRAWN": "verified_withdrawal",
    }[status]
    maintenance_operation = None
    maintenance_state = None
    if status in {"UNAVAILABLE", "INCOMPLETE"}:
        maintenance_operation, maintenance_state = "SUPPRESS", "UNAVAILABLE"
    elif status in {"STALE", "VERIFIED_CHANGED"}:
        maintenance_operation, maintenance_state = "SUPPRESS", "STALE"
    elif status in {"VERIFIED_WITHDRAWN", "WITHDRAWN"}:
        maintenance_operation, maintenance_state = "SUPPRESS", "WITHDRAWN"
    elif status == "VERIFIED_UNCHANGED":
        if old_hash is None or source.get("verification_state") == "UNVERIFIED":
            maintenance_operation = None
        elif source.get("verification_state") in {"UNAVAILABLE", "STALE"}:
            maintenance_operation = "RESTORE"
        elif source.get("verification_state") == "ACTIVE":
            maintenance_operation = "REFRESH"
        else:
            maintenance_operation = None

    observation_id = _observation_id(
        source,
        today,
        observed_hash,
        evidence_rows,
        maintenance_operation or "SEMANTIC",
        status,
        error,
    )
    entries = []

    def append_maintenance(
        candidate_type, proposed, source_hash, evidence_binding, pointer, identity,
        expected_record, *, operation_override=None, status_override=None,
        observation_id_override=None, reason_override=None,
    ):
        op = operation_override or maintenance_operation
        if op is None:
            return False
        if source_hash is None and op != "SUPPRESS":
            return False
        entry_observation_id = observation_id_override or observation_id
        candidate = _make_domain_candidate(
            source,
            context,
            today,
            candidate_type=candidate_type,
            operation_kind=op,
            proposed=proposed,
            evidence=evidence_binding,
            identity_parts=[identity, source_id, entry_observation_id],
            expected_record_digest=expected_record,
            source_hash=source_hash,
        )
        entry = _maintenance_entry(
            candidate,
            observation_id=entry_observation_id,
            status=status_override or status,
            pointer=pointer,
            reason=reason_override or reason,
        )
        entries.append(entry)
        return True

    fallback_evidence = next(
        (
            row for row in active_evidence
            if _prior_pointer(row, context, old_hash) is not None
        ),
        active_evidence[0] if active_evidence else None,
    )
    source_pointer = _source_pointer(
        source,
        context,
        _prior_pointer(fallback_evidence, context, old_hash)
        if fallback_evidence is not None else None,
    )
    evidence_to_update = active_evidence
    if maintenance_operation == "SUPPRESS":
        evidence_to_update = [
            row for row in active_evidence if row.get("state") == "ACTIVE"
        ]
    source_evidence = _source_evidence(
        source,
        [fallback_evidence] if fallback_evidence is not None else [],
        context,
        content if status == "VERIFIED_UNCHANGED" else None,
        old_hash if status != "VERIFIED_UNCHANGED" else observed_hash,
    )
    source_hash_for_maintenance = old_hash
    if maintenance_operation in {"REFRESH", "RESTORE"}:
        source_hash_for_maintenance = observed_hash

    unhandled_refresh = False
    if maintenance_operation in {"REFRESH", "RESTORE"}:
        for row in active_evidence:
            row_hash = row.get("source_sha256") or old_hash
            if row_hash is None or _evidence_binding(
                row, source, source_hash=row_hash,
            ) is None:
                unhandled_refresh = True

    source_candidate_hash = source_hash_for_maintenance
    source_candidate_evidence = (
        source_evidence if source_candidate_hash is not None else []
    )
    source_candidate_pointer = source_pointer
    if maintenance_operation == "SUPPRESS" and not source_candidate_evidence:
        source_candidate_hash = None
        source_candidate_pointer = None

    if (
        source_pointer is not None
        or source_hash_for_maintenance is None
        or maintenance_operation == "SUPPRESS"
    ) \
            and not unhandled_refresh:
        source_proposed = {
            "verification_state": (
                "ACTIVE" if maintenance_operation in {"REFRESH", "RESTORE"}
                else maintenance_state
            ),
            "last_attempt_at": _utc_stamp(today),
        }
        if maintenance_operation in {"REFRESH", "RESTORE"}:
            source_proposed.update({
                "checked": today.isoformat(),
                "inspected": today.isoformat(),
                "expires": (today + timedelta(days=90)).isoformat(),
                "content_sha256": observed_hash,
                "last_error": None,
            })
        elif status in {"VERIFIED_CHANGED", "VERIFIED_WITHDRAWN"}:
            source_proposed["last_error"] = reason
        else:
            source_proposed["last_error"] = error
        append_maintenance(
            "SOURCE_UPDATE",
            source_proposed,
            source_candidate_hash,
            source_candidate_evidence,
            source_candidate_pointer,
            "source-maintenance",
            hashlib.sha256(canonical(source)).hexdigest(),
        )

    if maintenance_operation is not None:
        for row in evidence_to_update:
            pointer = _prior_pointer(row, context, old_hash)
            row_hash = row.get("source_sha256") or old_hash
            binding = _evidence_binding(row, source, source_hash=row_hash)
            if maintenance_operation in {"REFRESH", "RESTORE"}:
                if unhandled_refresh:
                    continue
                content = fetch_result.get("normalized_content")
                locator = binding["locator"] if binding is not None else None
                excerpt_matches = False
                if binding is not None and observed_hash == row_hash:
                    excerpt = content[locator["start"]:locator["end"]]
                    excerpt_matches = (
                        hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
                        == locator["excerpt_sha256"]
                    )
                if pointer is None or not excerpt_matches:
                    if row_hash is None or binding is None:
                        continue
                    suppress_reason = "prior_decision_missing" if pointer is None \
                        else "evidence_revalidation_failed"
                    suppress_observation_id = _observation_id(
                        source,
                        today,
                        observed_hash,
                        [row],
                        "SUPPRESS",
                        "SUPPRESSED",
                        suppress_reason,
                    )
                    proposed = {
                        "state": "SUPPRESSED",
                        "state_reason": suppress_reason,
                        "last_attempt_at": _utc_stamp(today),
                        "last_error": suppress_reason,
                    }
                    append_maintenance(
                        "SELECTION_EVIDENCE_UPDATE",
                        proposed,
                        row_hash,
                        [binding],
                        pointer,
                        "selection-evidence-maintenance:" + row["id"],
                        hashlib.sha256(canonical(row)).hexdigest(),
                        operation_override="SUPPRESS",
                        status_override="SUPPRESSED",
                        observation_id_override=suppress_observation_id,
                        reason_override=suppress_reason,
                    )
                    continue
                if source_pointer is None:
                    continue
                proposed = {
                    "reviewed": today.isoformat(),
                    "last_attempt_at": _utc_stamp(today),
                    "last_error": None,
                }
                if maintenance_operation == "RESTORE":
                    proposed.update({"state": "ACTIVE", "state_reason": None})
            else:
                proposed = {
                    "state": maintenance_state,
                    "state_reason": reason,
                    "last_attempt_at": _utc_stamp(today),
                    "last_error": error or reason,
                }
                if row_hash is None or binding is None:
                    row_hash, binding, pointer = None, [], None
            append_maintenance(
                "SELECTION_EVIDENCE_UPDATE",
                proposed,
                row_hash,
                [binding] if binding else [],
                pointer,
                "selection-evidence-maintenance:" + row["id"],
                hashlib.sha256(canonical(row)).hexdigest(),
            )

    source_maintenance = next(
        (
            item["candidate"] for item in entries
            if item["candidate"]["type"] == "SOURCE_UPDATE"
            and item["candidate"]["operation_kind"] in {
                "SUPPRESS", "REFRESH", "RESTORE",
            }
        ),
        None,
    )
    if source_maintenance is not None:
        for item in entries:
            candidate = item["candidate"]
            if candidate["type"] == "SELECTION_EVIDENCE_UPDATE" \
                    and candidate["operation_kind"] in {
                        "SUPPRESS", "REFRESH", "RESTORE",
                    }:
                candidate["dependencies"] = [source_maintenance["candidate_id"]]
                item["candidate"] = validate_candidate(candidate)

    semantic_needed = status == "VERIFIED_CHANGED" or (
        status == "VERIFIED_UNCHANGED"
        and (
            old_hash is None
            or source.get("verification_state") == "UNVERIFIED"
            or source_pointer is None
            or unhandled_refresh
        )
    )
    if semantic_needed:
        semantic_id = _observation_id(
            source, today, observed_hash, evidence_rows, "SEMANTIC", status, error,
        )
        semantic = _semantic_source_candidate(
            source, context, today, content, observed_hash, semantic_id,
        )
        if semantic is not None:
            entries.append({
                "candidate": semantic,
                "observation": {
                    "observation_id": semantic_id,
                    "source_id": source_id,
                    "operation_kind": "SEMANTIC",
                    "fetch_status": status,
                    "source_sha256": observed_hash,
                    "locator_digest": hashlib.sha256(canonical(semantic["evidence"])).hexdigest(),
                    "prior_decision_pointer": None,
                    "reason": "semantic_reassessment_required",
                },
            })
    return entries


def maintenance_receipt(
    candidate: dict,
    observation: dict,
    context: dict,
    authority: dict,
) -> dict:
    """Create a canonical MAINTENANCE receipt; never calls a provider or endpoint."""
    value = validate_candidate(candidate)
    if not isinstance(observation, dict) or not isinstance(context, dict) \
            or not isinstance(authority, dict):
        raise ValueError("maintenance_receipt_input")
    operation = value["operation_kind"]
    if operation not in {"SUPPRESS", "REFRESH", "RESTORE"} \
            or observation.get("operation_kind") != operation:
        raise ValueError("maintenance_receipt_operation")
    observation_id = observation.get("observation_id")
    status = observation.get("fetch_status")
    if not _valid_digest(observation_id) or status not in _MAINTENANCE_STATUS:
        raise ValueError("maintenance_receipt_observation")
    if observation.get("source_sha256") != value["source_sha256"]:
        raise ValueError("maintenance_receipt_source_binding")
    evidence_digest = hashlib.sha256(canonical(value["evidence"])).hexdigest()
    locator_digest = evidence_digest if value["source_sha256"] is not None else None
    if observation.get("locator_digest") != locator_digest:
        raise ValueError("maintenance_receipt_locator_binding")
    pointer = observation.get("prior_decision_pointer")
    if pointer is not None and not _valid_pointer(pointer):
        raise ValueError("maintenance_receipt_pointer")
    if value["source_sha256"] is None \
            and (operation != "SUPPRESS" or pointer is not None or value["evidence"]):
        raise ValueError("maintenance_receipt_unverified_suppression")
    for field in ("context_digest", "policy_identity"):
        if not _valid_digest(context.get(field)):
            raise ValueError("maintenance_receipt_context")
    if not _valid_git_sha(context.get("master_sha")) \
            or not _valid_git_sha(context.get("workflow_blob_sha")) \
            or type(context.get("control_epoch")) is not int \
            or context["control_epoch"] <= 0:
        raise ValueError("maintenance_receipt_authority")
    if context["master_sha"] != authority.get("master_sha") \
            or context["workflow_blob_sha"] != authority.get("workflow_blob_sha") \
            or context["control_epoch"] != authority.get("control_epoch"):
        raise ValueError("maintenance_receipt_authority")
    for field in ("run_id", "run_attempt", "job_id"):
        if type(authority.get(field)) is not int or authority[field] <= 0:
            raise ValueError("maintenance_receipt_run_identity")
    reason = observation.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 600 \
            or any(ord(char) < 32 for char in reason):
        raise ValueError("maintenance_receipt_reason")
    receipt = {
        "schema_version": 1,
        "kind": "MAINTENANCE",
        "repository": authority["repository"],
        "candidate_id": value["candidate_id"],
        "revision_digest": revision_digest(value),
        "evidence_digest": evidence_digest,
        "context_digest": context["context_digest"],
        "policy_identity": context["policy_identity"],
        "master_sha": context["master_sha"],
        "workflow_path": authority["workflow_path"],
        "workflow_blob_sha": context["workflow_blob_sha"],
        "run_id": authority["run_id"],
        "run_attempt": authority["run_attempt"],
        "job_id": authority["job_id"],
        "control_epoch": context["control_epoch"],
        "operation_kind": operation,
        "observation_id": observation_id,
        "fetch_status": status,
        "prior_decision_pointer": copy.deepcopy(pointer),
        "source_sha256": value["source_sha256"],
        "locator_digest": locator_digest,
        "reason": reason,
    }
    _validate_receipt(receipt, authority)
    return receipt


def _selection_context_value(context, candidate, field):
    values = context.get(field)
    if not isinstance(values, dict) or candidate["candidate_id"] not in values:
        raise ValueError("selection_" + field + "_missing")
    return values[candidate["candidate_id"]]


def _selection_assess(candidate, context):
    from model_selection import validate

    registry = context.get("selection_registry")
    if not isinstance(registry, dict) or registry.get("schema_version") != 2:
        raise ValueError("selection_registry_missing")
    validate(registry)
    receipt = _selection_context_value(context, candidate, "receipts")
    candidate_context = _candidate_context(
        context, candidate["candidate_id"],
    )
    result = assess(candidate, receipt, candidate_context)
    if result["disposition"] != "READY":
        raise ValueError("selection_candidate_not_ready:" + result["reason"])
    return registry, candidate_context


def _selection_record_index(rows, candidate, *, source_field):
    expected = candidate.get("expected_record_digest")
    if not isinstance(expected, str):
        raise ValueError("selection_record_digest_missing")
    matches = [
        index for index, row in enumerate(rows)
        if row.get(source_field) == candidate["source_id"]
        and hashlib.sha256(canonical(row)).hexdigest() == expected
    ]
    if len(matches) != 1:
        raise ValueError("selection_record_changed")
    return matches[0]


def _apply_selection_maintenance(registry, candidate, candidate_context):
    proposed = candidate["proposed"]
    if candidate["type"] == "SOURCE_UPDATE":
        rows = registry["sources"]
        matches = [
            index for index, row in enumerate(rows)
            if row["id"] == candidate["source_id"]
        ]
        if len(matches) != 1:
            raise ValueError("selection_source_missing")
        row = rows[matches[0]]
        if candidate["operation_kind"] == "SEMANTIC":
            if set(proposed) != {
                "verification_state", "content_sha256", "reassessment_required",
            } or proposed.get("verification_state") != "STALE" \
                    or proposed.get("content_sha256") != candidate["source_sha256"] \
                    or proposed.get("reassessment_required") is not True:
                raise ValueError("selection_source_update_shape")
            sources = candidate_context.get("sources")
            source_record = sources.get(candidate["source_id"]) \
                if isinstance(sources, dict) else None
            if not isinstance(source_record, dict) \
                    or source_record.get("id") != candidate["source_id"] \
                    or any(
                        row.get(field) != source_record.get(field)
                        for field in (
                            "id", "publisher", "url", "model_ids", "kind",
                            "trust_anchor_id", "observed_link", "content_sha256",
                        )
                    ):
                raise ValueError("selection_source_changed")
            row["verification_state"] = "STALE"
            row["content_sha256"] = proposed["content_sha256"]
            row["last_error"] = "verified_changed"
            for evidence in registry["evidence"]:
                if evidence["source"] == candidate["source_id"] \
                        and evidence["state"] == "ACTIVE":
                    evidence["state"] = "STALE"
                    evidence["state_reason"] = "verified_changed"
            return
        allowed = {
            "verification_state", "content_sha256", "inspected", "expires",
            "last_attempt_at", "last_error", "checked",
        }
        if not set(proposed) or not set(proposed) <= allowed:
            raise ValueError("selection_source_maintenance_fields")
        for field in allowed - {"checked"}:
            if field in proposed:
                row[field] = copy.deepcopy(proposed[field])
        return

    if candidate["type"] != "SELECTION_EVIDENCE_UPDATE":
        raise ValueError("selection_candidate_type")
    rows = registry["evidence"]
    index = _selection_record_index(rows, candidate, source_field="source")
    row = rows[index]
    if row.get("model") != candidate["target"]:
        raise ValueError("selection_evidence_target")
    allowed = {
        "state", "state_reason", "reviewed", "last_attempt_at", "last_error",
    }
    if not set(proposed) or not set(proposed) <= allowed:
        raise ValueError("selection_evidence_maintenance_fields")
    for field in ("state", "state_reason", "reviewed"):
        if field in proposed:
            row[field] = copy.deepcopy(proposed[field])
    # T6 uses SUPPRESSED as an operation disposition. The v2 registry keeps
    # the narrower evidence-state enum and records the reason as STALE.
    if row.get("state") == "SUPPRESSED":
        row["state"] = "STALE"


def _apply_selection_add(registry, candidate):
    proposed = candidate["proposed"]
    new_identity = set(proposed) == {
        "model_record", "source_record", "evidence_record",
    }
    existing_identity = set(proposed) == {"source_record", "evidence_record"}
    if not (new_identity or existing_identity):
        raise ValueError("selection_add_shape")
    model_id, source_id = candidate["target"], candidate["source_id"]
    if proposed["source_record"].get("id") != source_id \
            or proposed["evidence_record"].get("model") != model_id \
            or proposed["evidence_record"].get("source") != source_id:
        raise ValueError("selection_add_identity")
    if candidate["type"] == "SELECTION_EVIDENCE_ADD":
        if any(row["id"] == model_id for row in registry["models"]) \
                or any(row["id"] == source_id for row in registry["sources"]) \
                or any(row["id"] == proposed["evidence_record"].get("id")
                       for row in registry["evidence"]) \
                or proposed["model_record"].get("id") != model_id:
            raise ValueError("selection_add_duplicate")
        registry["models"].append(copy.deepcopy(proposed["model_record"]))
        registry["sources"].append(copy.deepcopy(proposed["source_record"]))
        registry["evidence"].append(copy.deepcopy(proposed["evidence_record"]))
        return

    if candidate["type"] != "SELECTION_EVIDENCE_UPDATE" or not existing_identity:
        raise ValueError("selection_add_type")
    else:
        if not any(row["id"] == model_id for row in registry["models"]):
            raise ValueError("selection_model_missing")
        matches = [
            index for index, row in enumerate(registry["sources"])
            if row["id"] == source_id
        ]
        if len(matches) != 1:
            raise ValueError("selection_source_missing")
        registry["sources"][matches[0]] = copy.deepcopy(proposed["source_record"])
        evidence_matches = [
            index for index, row in enumerate(registry["evidence"])
            if row["id"] == proposed["evidence_record"].get("id")
        ]
        if len(evidence_matches) != 1:
            raise ValueError("selection_evidence_missing")
        registry["evidence"][evidence_matches[0]] = copy.deepcopy(
            proposed["evidence_record"],
        )


def materialize_source_updates(group: list[dict], context: dict) -> dict[str, bytes]:
    """Materialize authenticated updates to ordinary monitored-source records.

    Never alter guidance or the separate model-selection evidence registry.
    Scoped evidence is usable only against the exact live source record.
    """
    ordered = _ordered_group(group)
    sources = context.get("sources")
    selection = context.get("selection_registry")
    if not isinstance(sources, dict) or not isinstance(selection, dict) \
            or not isinstance(selection.get("sources"), list):
        raise ValueError("source_update_context")
    selection_ids = {row["id"] for row in selection["sources"]}
    working = copy.deepcopy(sources)
    receipts = context.get("receipts", {})
    seen = set()
    for candidate in ordered:
        ident = candidate["source_id"]
        if candidate["type"] != "SOURCE_UPDATE" or ident in seen \
                or ident in selection_ids:
            raise ValueError("source_update_domain_conflict")
        seen.add(ident)
        row = working.get(ident)
        if not isinstance(row, dict) or row.get("id") != ident \
                or row.get("target") != candidate["target"] \
                or candidate["expected_record_digest"] != hashlib.sha256(canonical(row)).hexdigest():
            raise ValueError("source_update_record_changed")
        scoped = _candidate_context(context, candidate["candidate_id"])
        if not isinstance(scoped.get("sources"), dict) \
                or scoped["sources"].get(ident) != row:
            raise ValueError("source_update_record_changed")
        scoped["sources"] = copy.deepcopy(working)
        assessment = assess(candidate, receipts.get(candidate["candidate_id"]), scoped)
        if assessment["disposition"] != "READY":
            raise ValueError("source_update_not_ready")
        proposed = candidate["proposed"]
        operation = candidate["operation_kind"]
        if operation == "SEMANTIC":
            # An independently adopted changed fingerprint is not a successful
            # unchanged refresh. Keep the old review/inspection dates.
            changes = {
                "content_sha256": proposed["content_sha256"],
                "verification_state": "STALE",
                "last_error": "verified_changed",
            }
        elif operation == "SUPPRESS":
            if not set(proposed) <= {"verification_state", "last_attempt_at", "last_error"}:
                raise ValueError("source_update_maintenance_fields")
            changes = proposed
        elif operation in {"REFRESH", "RESTORE"}:
            if not set(proposed) <= {
                "checked", "content_sha256", "expires", "inspected",
                "last_attempt_at", "last_error", "verification_state",
            }:
                raise ValueError("source_update_maintenance_fields")
            changes = proposed
        else:
            raise ValueError("source_update_operation")
        row.update(copy.deepcopy(changes))
    return {"registry/sources.json": _encode(list(working.values()))}


def plan_selection(candidate: dict, context: dict) -> dict[str, bytes]:
    """Materialize one authenticated selection admission or maintenance candidate."""
    try:
        value = validate_candidate(candidate)
    except (ValueError, TypeError, KeyError):
        raise ValueError("selection_candidate_invalid") from None
    if not isinstance(context, dict):
        raise ValueError("selection_context_invalid")
    semantic_add = value["type"] == "SELECTION_EVIDENCE_ADD" \
        and value["operation_kind"] == "SEMANTIC"
    semantic_update = value["type"] == "SELECTION_EVIDENCE_UPDATE" \
        and value["operation_kind"] == "SEMANTIC"
    semantic_source_update = value["type"] == "SOURCE_UPDATE" \
        and value["operation_kind"] == "SEMANTIC"
    maintenance_update = value["type"] == "SELECTION_EVIDENCE_UPDATE" \
        and value["operation_kind"] in {"SUPPRESS", "REFRESH", "RESTORE"}
    if not (
        semantic_add or semantic_update or semantic_source_update or maintenance_update
    ):
        raise ValueError("selection_candidate_type")
    registry, candidate_context = _selection_assess(value, context)
    updated = copy.deepcopy(registry)
    if semantic_add or semantic_update:
        _apply_selection_add(updated, value)
    else:
        _apply_selection_maintenance(updated, value, candidate_context)

    # A single record cannot advance a shared source/evidence cohort. Callers
    # must use refresh_cohort for REFRESH/RESTORE operations.
    if maintenance_update and value["operation_kind"] in {"REFRESH", "RESTORE"}:
        raise ValueError("selection_cohort_required")
    from model_selection import validate as validate_selection

    validate_selection(updated)
    return {
        "registry/model-selection.json": _encode(updated),
    }


def refresh_cohort(
    source: dict,
    evidence: list[dict],
    observation: dict,
    context: dict,
) -> dict[str, bytes]:
    """Apply one T6 maintenance observation as an authenticated atomic cohort."""
    from model_selection import validate as validate_selection

    if not isinstance(source, dict) or not isinstance(evidence, list) \
            or not isinstance(observation, dict) or not isinstance(context, dict):
        raise ValueError("selection_cohort_input")
    registry = context.get("selection_registry")
    if not isinstance(registry, dict) or registry.get("schema_version") != 2:
        raise ValueError("selection_registry_missing")
    validate_selection(registry)
    current_sources = [
        row for row in registry["sources"] if row.get("id") == source.get("id")
    ]
    if len(current_sources) != 1 or current_sources[0] != source:
        raise ValueError("selection_source_changed")
    current_evidence = [
        row for row in registry["evidence"] if row.get("source") == source["id"]
    ]
    supplied = {row.get("id"): row for row in evidence if isinstance(row, dict)}
    if len(supplied) != len(evidence) or len(supplied) != len(evidence) \
            or any(supplied.get(row["id"]) != row for row in current_evidence):
        raise ValueError("selection_evidence_changed")
    if set(supplied) != {row["id"] for row in current_evidence}:
        raise ValueError("selection_evidence_incomplete")

    entries = observation.get("entries")
    if not isinstance(entries, list):
        raise ValueError("selection_observation_entries")
    maintenance_entries = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("candidate"), dict):
            raise ValueError("selection_observation_entry")
        candidate = validate_candidate(entry["candidate"])
        if candidate["operation_kind"] == "SEMANTIC":
            continue
        if candidate["type"] not in {"SOURCE_UPDATE", "SELECTION_EVIDENCE_UPDATE"} \
                or candidate["source_id"] != source["id"]:
            raise ValueError("selection_observation_scope")
        if entry.get("observation", {}).get("operation_kind") \
                != candidate["operation_kind"]:
            raise ValueError("selection_observation_binding")
        maintenance_entries.append((candidate, entry["observation"]))
    if not maintenance_entries:
        raise ValueError("selection_maintenance_missing")

    evidence_candidates = [
        candidate for candidate, _ in maintenance_entries
        if candidate["type"] == "SELECTION_EVIDENCE_UPDATE"
    ]
    operations = {candidate["operation_kind"] for candidate, _ in maintenance_entries}
    if len(operations) != 1:
        raise ValueError("selection_cohort_operation_mixed")
    operation = next(iter(operations))
    expected_active = {
        row["id"] for row in current_evidence
        if row["state"] == "ACTIVE"
    } if operation == "SUPPRESS" else {
        row["id"] for row in current_evidence
        if row["state"] not in {"WITHDRAWN", "UNVERIFIED"}
    }
    record_ids = []
    for candidate in evidence_candidates:
        index = _selection_record_index(
            current_evidence, candidate, source_field="source",
        )
        record_ids.append(current_evidence[index]["id"])
    if len(record_ids) != len(set(record_ids)) or set(record_ids) != expected_active:
        raise ValueError("selection_cohort_evidence_incomplete")

    source_candidates = [
        candidate for candidate, _ in maintenance_entries
        if candidate["type"] == "SOURCE_UPDATE"
    ]
    if len(source_candidates) > 1:
        raise ValueError("selection_cohort_source_duplicate")
    source_candidate = source_candidates[0] if source_candidates else None
    if source_candidate is not None:
        if any(
            candidate["dependencies"] != [source_candidate["candidate_id"]]
            for candidate in evidence_candidates
        ):
            raise ValueError("selection_cohort_dependency")
    elif any(
        candidate["dependencies"]
        or candidate["operation_kind"] in {"REFRESH", "RESTORE"}
        for candidate in evidence_candidates
    ):
        raise ValueError("selection_cohort_source_missing")

    updated = copy.deepcopy(registry)
    for candidate, _ in maintenance_entries:
        _, candidate_context = _selection_assess(candidate, context)
        _apply_selection_maintenance(updated, candidate, candidate_context)
    validate_selection(updated)
    return {
        "registry/model-selection.json": _encode(updated),
    }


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


def _registration_target_excerpt(candidate, context, target_snapshot):
    """Select literal Evidence bound to the registration's exact target source."""
    proposed = candidate["proposed"]
    target_source_id = proposed.get("source_id")
    target_url = proposed.get("source_url")
    evidence = next(
        (item for item in candidate["evidence"]
         if item["source_id"] == target_source_id),
        None,
    )
    snapshots = context.get("source_snapshots")
    source_snapshot = (
        snapshots.get(target_source_id) if isinstance(snapshots, dict) else None
    )
    if evidence is None or not isinstance(source_snapshot, dict) \
            or not isinstance(target_snapshot, dict):
        raise ValueError("registration_target_evidence_missing")
    content = source_snapshot.get("normalized_content")
    digest = evidence.get("source_sha256")
    locator = evidence.get("locator")
    if not isinstance(content, str) or source_snapshot.get("complete") is not True \
            or source_snapshot.get("final_url") != target_url \
            or source_snapshot.get("sha256") != digest \
            or compass.digest(content) != digest \
            or target_snapshot.get("complete") is not True \
            or target_snapshot.get("final_url") != target_url \
            or target_snapshot.get("sha256") != digest \
            or target_snapshot.get("normalized_content") != content \
            or not isinstance(locator, dict):
        raise ValueError("registration_target_evidence_mismatch")
    start, end = locator.get("start"), locator.get("end")
    if type(start) is not int or type(end) is not int \
            or start < 0 or end <= start or end > len(content):
        raise ValueError("registration_target_evidence_mismatch")
    excerpt = content[start:end]
    if compass.digest(excerpt) != locator.get("excerpt_sha256"):
        raise ValueError("registration_target_evidence_mismatch")
    lifecycle = proposed.get("lifecycle")
    if candidate["type"] in {"MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE"} \
            and lifecycle != "unknown":
        detected, lifecycle_quote = _explicit_lifecycle(
            excerpt, proposed.get("candidate_value"),
        )
        if detected != lifecycle:
            raise ValueError("registration_lifecycle_evidence_mismatch")
        excerpt = lifecycle_quote
        if len(excerpt) > 150 or len(excerpt.split()) > 20:
            raise ValueError("registration_lifecycle_evidence_bounds")
    else:
        excerpt = excerpt[:150]
    words = list(re.finditer(r"\S+", excerpt))
    if len(words) > 20 and lifecycle == "unknown":
        excerpt = excerpt[:words[19].end()]
    if len(excerpt) < 8:
        raise ValueError("registration_target_evidence_mismatch")
    return excerpt


def _registration_group_order(group):
    values = [validate_candidate(item) for item in group]
    by_id = {item["candidate_id"]: item for item in values}
    if len(by_id) != len(values):
        raise ValueError("duplicate_registration_candidate")
    if any(item["type"] not in {
        "SOURCE_REGISTER", "MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE",
    } for item in values):
        raise ValueError("registration_candidate_type")
    return _ordered_group(values)


def plan_registration(candidate: dict, context: dict) -> dict[str, bytes]:
    """Materialize one authenticated registration component without external effects."""
    try:
        selected = validate_candidate(candidate)
    except (ValueError, TypeError, KeyError):
        raise ValueError("registration_candidate_invalid") from None
    if not isinstance(context, dict):
        raise ValueError("registration_context_invalid")
    group = context.get("registration_group", [selected])
    if not isinstance(group, list) or not group:
        raise ValueError("registration_group_invalid")
    components = dependency_groups(group, {})
    component = next(
        (
            items for items in components
            if any(item["candidate_id"] == selected["candidate_id"] for item in items)
        ),
        None,
    )
    if component is None:
        raise ValueError("registration_candidate_outside_group")
    ordered = _registration_group_order(component)
    receipts = context.get("receipts")
    if not isinstance(receipts, dict):
        raise ValueError("registration_receipts_missing")
    working = {
        "sources": copy.deepcopy(context.get("sources")),
        "targets": copy.deepcopy(context.get("targets")),
        "practices": copy.deepcopy(context.get("practices")),
    }
    if not all(isinstance(working[field], dict) for field in working):
        raise ValueError("registration_registry_missing")
    today = context.get("today_utc")
    if not isinstance(today, str):
        raise ValueError("registration_date_missing")

    materialized = False
    for item in ordered:
        item_context = _candidate_context(context, item["candidate_id"])
        result = assess(
            item,
            receipts.get(item["candidate_id"]),
            item_context,
        )
        if result["disposition"] != "READY":
            raise ValueError("registration_candidate_not_ready:" + result["reason"])
        indexes = item_context.get("discovery_indexes")
        index = indexes.get(item["proposed"]["index"]) \
            if isinstance(indexes, dict) else None
        snapshots = item_context.get("registration_snapshots")
        source_url = item["proposed"]["source_url"]
        source_snapshot = snapshots.get(source_url) \
            if isinstance(snapshots, dict) else None
        if source_url == (index or {}).get("url"):
            source_snapshot = item_context.get("source_snapshots", {}).get(item["source_id"])
        if not isinstance(index, dict) or not isinstance(source_snapshot, dict):
            raise ValueError("registration_source_snapshot_missing")
        content = source_snapshot.get("normalized_content")
        if not isinstance(content, str):
            raise ValueError("registration_source_content_missing")
        quote = _registration_target_excerpt(
            item, item_context, source_snapshot,
        )
        if quote not in content:
            raise ValueError("registration_target_evidence_mismatch")
        request = copy.deepcopy(item["proposed"])
        request["evidence_quote"] = quote
        try:
            files, _ = registration.plan(
                request,
                index,
                item_context["observed_candidates"][index["id"]],
                content,
                working["sources"],
                working["targets"],
                working["practices"],
                today,
            )
        except (ValueError, KeyError, TypeError, IndexError):
            raise ValueError("registration_plan_rejected") from None
        working["sources"] = compass.index(
            json.loads(files["registry/sources.json"]),
        )
        working["targets"] = compass.index(
            json.loads(files["registry/targets.json"]),
        )
        materialized = True

    if not materialized:
        raise ValueError("registration_group_empty")
    output = {
        "registry/sources.json": adoption.encode(
            list(working["sources"].values()),
        ).encode("utf-8"),
        "registry/targets.json": adoption.encode(
            list(working["targets"].values()),
        ).encode("utf-8"),
        "docs/BEST_PRACTICES.md": compass.render(
            working["sources"], working["targets"], working["practices"],
        ).encode("utf-8"),
    }
    if set(output) != registration.PATHS \
            or any(not isinstance(value, bytes) for value in output.values()):
        raise ValueError("registration_write_scope")
    return output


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
            targets=context["targets"] if candidate["provenance"]["origin"] == "gemini-extractor"
            else None,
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
        candidate_context["practices"] = copy.deepcopy(working["practices"])
        result = assess(
            candidate,
            receipts.get(candidate["candidate_id"]),
            candidate_context,
        )
        if result["disposition"] != "READY":
            raise ValueError("candidate_not_ready:" + result["reason"])
        # The split-run handoff carries evidence per candidate, not in the
        # shared snapshot map. Use the exact snapshots just assessed while
        # retaining the current working registries and accumulated mutations.
        _apply_practice(candidate, {
            **working, "source_snapshots": candidate_context["source_snapshots"],
        })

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
