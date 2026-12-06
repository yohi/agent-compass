"""Conservative task-to-model evidence gate; no inference or network calls."""
import argparse
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re

import compass
import discovery

ROOT = Path(__file__).resolve().parent
ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}\Z", re.ASCII)
SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
UTC_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z", re.ASCII)
STATES = {"ACTIVE", "STALE", "UNAVAILABLE", "WITHDRAWN", "UNVERIFIED"}
SOURCE_ERRORS = {
    "timeout", "network_or_io_error", "decode_error", "endpoint_not_allowed",
    "unsupported_content_type", "size_limit", "empty_or_short_content",
    "invalid_response", "incomplete_document", "unavailable", "conflict",
    "verified_changed", "verified_withdrawal",
}
EVIDENCE_REASONS = {
    "legacy_unverified", "prior_decision_missing", "evidence_revalidation_failed",
    "source_conflict", "source_changed", "fetch_unavailable", "fetch_incomplete",
    "verified_changed", "verified_withdrawal", "withdrawn", "stale", "unavailable",
    *SOURCE_ERRORS,
}
PUBLISHER_FAMILY = {
    "OpenAI": "OpenAI GPT",
    "Anthropic": "Claude",
    "Moonshot AI": "Kimi",
    "Z.ai": "GLM",
    "DeepSeek": "DeepSeek",
    "Google": "Gemini",
    "Qwen": "Qwen",
}
# Separate reviewed source boundary; a registry URL or LLM claim alone cannot
# authorize admission. Extending this list requires an Owner-approved change.
APPROVED = {
    "openai-selection": ("OpenAI", "https://developers.openai.com/api/docs/guides/model-selection",
                         {"gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra"}, "OpenAI GPT"),
    "anthropic-selection": ("Anthropic", "https://platform.claude.com/docs/en/about-claude/models/choosing-a-model",
                            {"claude-haiku-5.5", "claude-sonnet-5.5", "claude-opus-5.5", "claude-fable-5.2"}, "Claude"),
    "kimi-k27-card": ("Moonshot AI", "https://huggingface.co/moonshotai/Kimi-K2.7-Code",
                      {"kimi-k2.7-code"}, "Kimi"),
    "kimi-k3-card": ("Moonshot AI", "https://github.com/MoonshotAI/Kimi-K3", {"kimi-k3"}, "Kimi"),
    "glm5-card": ("Z.ai", "https://github.com/zai-org/GLM-5", {"glm-5.2"}, "GLM"),
}
BENCHMARKS = {
    "metr-time-horizon-1.1": ("METR", "https://metr.org/time-horizons/"),
    "livecodebench": ("LiveCodeBench authors", "https://github.com/LiveCodeBench/LiveCodeBench"),
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def day(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "invalid date")
    return date.fromisoformat(value)


# Input only: derived snapshot fields are never accepted here.
REGISTRY_FIELDS = {"schema_version", "policy", "tasks", "models", "sources",
                   "evidence", "benchmarks", "evaluations"}
POLICY_FIELDS = {"max_age_days", "ranking", "admission", "required_confirmation"}
RECORD_FIELDS_V1 = {
    "tasks": {"id", "ja", "en"},
    "models": {"id", "family", "name"},
    "sources": {"id", "publisher", "url", "model_ids", "kind", "inspected",
                "expires", "content_sha256"},
    "evidence": {"id", "source", "model", "tasks", "kind", "locator", "ja",
                 "en", "effort", "limitations", "reviewed"},
    "benchmarks": {"id", "publisher", "url", "kind", "version", "inspected",
                   "license", "limitations"},
}
RECORD_FIELDS_V2 = {
    **RECORD_FIELDS_V1,
    "sources": RECORD_FIELDS_V1["sources"] | {
        "verification_state", "last_attempt_at", "last_error",
        "trust_anchor_id", "observed_link",
    },
    "evidence": RECORD_FIELDS_V1["evidence"] | {
        "state", "state_reason", "source_sha256", "evidence_locator",
    },
}
# Preserve the public v1 field constant for callers validating legacy payloads.
RECORD_FIELDS = RECORD_FIELDS_V1


def require_fields(value, expected, label):
    require(isinstance(value, dict) and value.keys() == expected,
            "invalid fields: " + label)


def text_fields(row, keys):
    return all(isinstance(row[k], str) and bool(row[k].strip()) for k in keys)


def unique_strings(value):
    return (isinstance(value, list) and all(isinstance(item, str) for item in value)
            and len(set(value)) == len(value))


def rows(data, key, version=1):
    values = data[key]
    require(isinstance(values, list) and len(values) <= 500, "invalid rows: " + key)
    out = {}
    for row in values:
        fields = RECORD_FIELDS_V1 if version == 1 else RECORD_FIELDS_V2
        require_fields(row, fields[key], key)
        ident = row["id"]
        pattern = r"MS-\d{3}" if key == "evidence" else ID
        require(isinstance(ident, str) and re.fullmatch(pattern, ident) and ident not in out,
                "invalid or duplicate ID: " + key)
        out[ident] = row
    return out


def _registered_targets(root=ROOT):
    return compass.index(compass.read_json(Path(root) / "registry/targets.json"))


def _trusted_indexes(root=ROOT):
    return discovery.load_indexes(_registered_targets(root), root)


def _model_target_matches(model_id, model, targets):
    target = targets.get(model_id)
    return (
        isinstance(target, dict)
        and target.get("kind") == "model"
        and target.get("name") == model.get("name")
    )


def _validate_source_v1(sid, source, models):
    require(sid in APPROVED, "unapproved source")
    pub, url, allowed, family = APPROVED[sid]
    require((source["publisher"], source["url"]) == (pub, url)
            and source["kind"] == "official_recommendation", "source identity")
    require(unique_strings(source["model_ids"]) and set(source["model_ids"]) == allowed
            and all(model_id in models and models[model_id]["family"] == family
                    for model_id in allowed),
            "source model scope")
    require(0 < (day(source["expires"]) - day(source["inspected"])).days <= 90,
            "freshness window")
    require(source["content_sha256"] is None, "v1 source bytes not archived")


def _validate_source_v2(sid, source, models, indexes, targets):
    require(isinstance(sid, str) and ID.fullmatch(sid), "source ID")
    require(source["kind"] == "official_recommendation", "source identity")
    require(unique_strings(source["model_ids"]) and source["model_ids"]
            and all(model_id in models for model_id in source["model_ids"]),
            "source model scope")
    inspected, expires = day(source["inspected"]), day(source["expires"])
    require(0 < (expires - inspected).days <= 90, "freshness window")
    state = source["verification_state"]
    require(isinstance(state, str) and state in STATES, "source state")
    source_hash = source["content_sha256"]
    require(source_hash is None or isinstance(source_hash, str)
            and SHA256.fullmatch(source_hash) is not None, "source hash")
    if state == "UNVERIFIED":
        require(source_hash is None, "unverified source hash")
    if state == "ACTIVE":
        require(source_hash is not None and source["last_attempt_at"] is not None
                and source["last_error"] is None, "active source verification")
    attempted = source["last_attempt_at"]
    require(attempted is None or isinstance(attempted, str)
            and UTC_STAMP.fullmatch(attempted) is not None, "source attempt")
    if attempted is not None:
        try:
            parsed = datetime.strptime(attempted, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            parsed = None
        require(parsed is not None and parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == attempted,
                "source attempt")
    require(source["last_error"] is None
            or isinstance(source["last_error"], str)
            and source["last_error"] in SOURCE_ERRORS, "source error")

    anchor_id = source["trust_anchor_id"]
    require(isinstance(anchor_id, str) and ID.fullmatch(anchor_id), "source anchor")
    if anchor_id in APPROVED:
        publisher, url, allowed, family = APPROVED[anchor_id]
        require(sid == anchor_id and source["observed_link"] is None
                and source["publisher"] == publisher and source["url"] == url
                and set(source["model_ids"]) == allowed,
                "legacy source anchor")
        require(all(models[model_id]["family"] == family for model_id in allowed),
                "legacy source family")
        return

    index = indexes.get(anchor_id)
    require(isinstance(index, dict) and source["publisher"] == index["publisher"],
            "untrusted source anchor")
    observed = source["observed_link"]
    require(isinstance(observed, str) and observed == source["url"]
            and discovery.candidate_url(observed, index["url"], index) == observed,
            "source observed link")
    family = PUBLISHER_FAMILY.get(index["publisher"])
    require(family is not None, "source publisher family")
    require(all(
        any(model_id.startswith(prefix) for prefix in index["model_prefixes"])
        and models[model_id]["family"] == family
        and _model_target_matches(model_id, models[model_id], targets)
        for model_id in source["model_ids"]
    ), "discovery source model scope")


def validate_sources(sources, models, version=1, targets=None, indexes=None, root=ROOT):
    require(isinstance(sources, dict) and isinstance(models, dict), "source registry")
    if version == 2:
        if targets is None:
            targets = _registered_targets(root)
        if indexes is None:
            indexes = discovery.load_indexes(targets, root)
    else:
        targets, indexes = None, {}
    for sid, s in sources.items():
        require(isinstance(s, dict) and s.get("id") == sid, "source ID")
        if version == 1:
            _validate_source_v1(sid, s, models)
        else:
            _validate_source_v2(sid, s, models, indexes, targets)


def _validate_evidence_v1(evidence, sources, tasks):
    seen = set()
    for e in evidence.values():
        require(isinstance(e["source"], str) and e["source"] in sources
                and e["kind"] == "official_recommendation", "evidence type/source")
        s = sources[e["source"]]
        require(isinstance(e["model"], str) and e["model"] in s["model_ids"], "exact model scope")
        require(unique_strings(e["tasks"]) and e["tasks"]
                and all(t in tasks for t in e["tasks"]), "task scope")
        require(day(e["reviewed"]) == day(s["inspected"]), "review/source date mismatch")
        require(e["effort"] in (None, "low", "medium", "high", "extra-high", "max"), "effort")
        require(all(isinstance(e[k], str) and 0 < len(e[k].strip()) <= 1000
                    for k in ("locator", "ja", "en", "limitations")), "evidence detail")
        for t in e["tasks"]:
            key = (e["source"], e["model"], t)
            require(key not in seen, "ambiguous duplicate assertion")
            seen.add(key)


def _validate_evidence_v2(evidence, sources, tasks):
    seen = set()
    for e in evidence.values():
        require(isinstance(e["source"], str) and e["source"] in sources
                and e["kind"] == "official_recommendation", "evidence type/source")
        source = sources[e["source"]]
        require(isinstance(e["model"], str) and e["model"] in source["model_ids"],
                "exact model scope")
        require(unique_strings(e["tasks"]) and e["tasks"]
                and all(task in tasks for task in e["tasks"]), "task scope")
        require(e["effort"] in (None, "low", "medium", "high", "extra-high", "max"),
                "effort")
        require(all(isinstance(e[key], str) and 0 < len(e[key].strip()) <= 1000
                    for key in ("locator", "ja", "en", "limitations")), "evidence detail")
        reviewed = day(e["reviewed"])
        require(isinstance(e["state"], str) and e["state"] in STATES, "evidence state")
        reason = e["state_reason"]
        require(reason is None or isinstance(reason, str)
                and reason in EVIDENCE_REASONS, "evidence state reason")
        source_hash = e["source_sha256"]
        require(source_hash is None or isinstance(source_hash, str)
                and SHA256.fullmatch(source_hash) is not None, "evidence source hash")
        locator = e["evidence_locator"]
        if locator is None:
            require(e["state"] == "UNVERIFIED" and source_hash is None,
                    "legacy evidence locator missing")
        else:
            require(isinstance(locator, dict)
                    and set(locator) == {"start", "end", "excerpt_sha256", "unit"}
                    and locator["unit"] == "unicode-codepoint"
                    and type(locator["start"]) is int and locator["start"] >= 0
                    and type(locator["end"]) is int and locator["end"] > locator["start"]
                    and isinstance(locator["excerpt_sha256"], str)
                    and SHA256.fullmatch(locator["excerpt_sha256"]) is not None,
                    "evidence locator")
        if source_hash is None:
            require(e["state"] == "UNVERIFIED" and locator is None,
                    "unverified evidence hash")
        else:
            require(
                source["content_sha256"] == source_hash
                or source["content_sha256"] is not None
                and e["state"] in {"STALE", "WITHDRAWN"},
                "evidence source hash mismatch",
            )
        if e["state"] == "ACTIVE":
            require(source["verification_state"] == "ACTIVE"
                    and source_hash is not None and locator is not None
                    and reason is None and reviewed == day(source["inspected"]),
                    "active evidence cohort")
        elif e["state"] == "UNVERIFIED":
            require(reason == "legacy_unverified",
                    "unverified evidence reason")
        else:
            require(reason is not None, "inactive evidence reason")
        for task in e["tasks"]:
            key = (e["source"], e["model"], task)
            require(key not in seen, "ambiguous duplicate assertion")
            seen.add(key)


def validate_evidence(evidence, sources, tasks, version=1):
    require(isinstance(evidence, dict) and isinstance(sources, dict)
            and isinstance(tasks, dict), "evidence registry")
    if version == 1:
        _validate_evidence_v1(evidence, sources, tasks)
    else:
        _validate_evidence_v2(evidence, sources, tasks)


def validate_benchmarks(benchmarks):
    for bid, b in benchmarks.items():
        require(bid in BENCHMARKS and (b["publisher"], b["url"]) == BENCHMARKS[bid]
                and b["kind"] == "independent_benchmark"
                and text_fields(b, ("limitations",)), "benchmark source")
        require(all(b[k] is None or (isinstance(b[k], str) and b[k].strip())
                    for k in ("version", "license")), "benchmark metadata")
        day(b["inspected"])


def validate(data, root=ROOT):
    require_fields(data, REGISTRY_FIELDS, "registry")
    require(type(data["schema_version"]) is int and data["schema_version"] in {1, 2},
            "schema")
    version = data["schema_version"]
    policy = data["policy"]
    require_fields(policy, POLICY_FIELDS, "policy")
    require(type(policy["max_age_days"]) is int and policy["max_age_days"] == 90
            and policy["ranking"] == "disabled"
            and text_fields(policy, ("admission", "required_confirmation")), "policy")
    targets = _registered_targets(root) if version == 2 else None
    indexes = discovery.load_indexes(targets, root) if version == 2 else None
    tasks, models, sources, evidence, benchmarks = (
        rows(data, k, version) for k in ("tasks", "models", "sources", "evidence", "benchmarks"))
    for t in tasks.values():
        require(all(isinstance(t[k], str) and t[k].strip() for k in ("ja", "en")), "task label")
    for m in models.values():
        require(all(isinstance(m[k], str) and m[k].strip() for k in ("family", "name")), "model identity")
    validate_sources(sources, models, version, targets=targets, indexes=indexes, root=root)
    validate_evidence(evidence, sources, tasks, version)
    validate_benchmarks(benchmarks)
    # No numerical evaluation has been admitted. Until a separate comparison
    # contract is approved, even a plausible score must not influence choices.
    require(data["evaluations"] == [], "numeric evaluation admission disabled")
    return data


def migrate_v1(data):
    """Return a v2 read-only migration preview without fabricating verification data."""
    require(isinstance(data, dict) and data.get("schema_version") == 1, "migration source schema")
    validate(data)
    result = json.loads(json.dumps(data, ensure_ascii=False))
    result["schema_version"] = 2
    for source in result["sources"]:
        source.update({
            "verification_state": "UNVERIFIED",
            "last_attempt_at": None,
            "last_error": None,
            "trust_anchor_id": source["id"],
            "observed_link": None,
        })
    for evidence in result["evidence"]:
        evidence.update({
            "state": "UNVERIFIED",
            "state_reason": "legacy_unverified",
            "source_sha256": None,
            "evidence_locator": None,
        })
    return validate(result)


def load(root=ROOT):
    return validate(json.loads((Path(root) / "registry/model-selection.json").read_text(
        encoding="utf-8",
    )), root)


def _today_utc(today):
    if today is None:
        return datetime.now(timezone.utc).date()
    return day(today)


def project_v1(data, today_utc):
    """Project trusted internal v1/v2 data to the exact legacy public contract."""
    validate(data)
    today = day(today_utc)
    version = data["schema_version"]
    sources = {row["id"]: row for row in data["sources"]}
    # The legacy public contract is bounded to the v1-approved source roots.
    # Sources admitted later through discovery indexes are internal-only until
    # the public contract itself is extended: sources and evidence are
    # filtered together so no mixed cohort can leak.
    if version == 2:
        models = {row["id"]: row for row in data["models"]}
        permitted = set()
        for sid, source in sources.items():
            if sid not in APPROVED:
                continue
            legacy_source = {
                key: source[key] for key in RECORD_FIELDS_V1["sources"]
                if key in source
            }
            legacy_source["content_sha256"] = None
            try:
                _validate_source_v1(sid, legacy_source, models)
            except ValueError:
                continue
            permitted.add(sid)
    else:
        permitted = set(sources)
    public_sources = [
        {
            field: (None if field == "content_sha256" else row[field])
            for field in sorted(RECORD_FIELDS_V1["sources"])
        }
        for row in data["sources"]
        if row["id"] in permitted
    ]
    public_evidence = []
    for row in data["evidence"]:
        if row["source"] not in permitted:
            continue
        source = sources[row["source"]]
        source_current = day(source["inspected"]) <= today <= day(source["expires"])
        if not source_current:
            continue
        if version == 2 and not (
            row["state"] == "ACTIVE"
            and source["verification_state"] == "ACTIVE"
            and row["source_sha256"] == source["content_sha256"]
            and row["reviewed"] == source["inspected"]
        ):
            continue
        public_evidence.append({
            field: row[field] for field in sorted(RECORD_FIELDS_V1["evidence"])
        })
    projected = {
        "schema_version": 1,
        "policy": copy_record(data["policy"]),
        "tasks": [copy_record(row) for row in data["tasks"]],
        "models": [copy_record(row) for row in data["models"]],
        "sources": public_sources,
        "evidence": public_evidence,
        "benchmarks": [copy_record(row) for row in data["benchmarks"]],
        "evaluations": copy_record(data["evaluations"]),
    }
    return projected


def copy_record(value):
    return json.loads(json.dumps(value, ensure_ascii=False))


def snapshot(data, today=None):
    current_day = _today_utc(today)
    public = project_v1(data, current_day.isoformat())
    raw = json.dumps(public, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    sources = {source["id"]: source for source in public["sources"]}
    models = {model["id"]: model for model in public["models"]}
    matrix = {task["id"]: [] for task in public["tasks"]}
    for task in public["tasks"]:
        grouped = {}
        for evidence in public["evidence"]:
            if task["id"] not in evidence["tasks"]:
                continue
            source = sources[evidence["source"]]
            grouped.setdefault(evidence["model"], []).append({
                **evidence, "publisher": source["publisher"], "url": source["url"],
                "inspected": source["inspected"], "expires": source["expires"],
            })
        matrix[task["id"]] = [
            {"model": models[model_id], "status": "CONDITIONAL",
             "evidence": grouped[model_id]}
            for model_id in sorted(grouped)
        ]
    return {
        **public,
        "selection_sha256": hashlib.sha256(raw).hexdigest(),
        "matrix": matrix,
    }


def select(data, task, available, confirmed=False, today=None):
    # The caller supplies operational constraints as attestations, not evidence
    # about quality. Exact IDs only. No provider aliases or inferred family fit.
    current_day = _today_utc(today)
    snap = snapshot(data, current_day.isoformat())
    require(task in snap["matrix"], "unknown task")
    require(isinstance(available, (list, tuple)) and len(available) <= 100
            and all(isinstance(m, str) and ID.fullmatch(m) for m in available), "invalid available IDs")
    require(type(confirmed) is bool, "invalid confirmation")
    rows_by_id = {r["model"]["id"]: r for r in snap["matrix"][task]}
    # Known catalog identity survives independently of currently eligible
    # evidence: an expired or withheld cohort removes the recommendation,
    # not the model's identity.
    catalog = {row["id"]: row for row in snap["models"]}
    results = []
    for mid in sorted(set(available)):
        r = rows_by_id.get(mid)
        fresh = [] if r is None else [e for e in r["evidence"]
                                      if day(e["inspected"]) <= current_day <= day(e["expires"])]
        if not confirmed:
            status, reason = "INSUFFICIENT_EVIDENCE", "operational_constraints_unconfirmed"
        elif not fresh:
            status, reason = "INSUFFICIENT_EVIDENCE", "no_current_exact_task_evidence"
        else:
            status, reason = "CONDITIONAL", "provider_starting_candidate_only"
        identity = r["model"] if r is not None else catalog.get(mid)
        results.append({"model_id": mid, "status": status, "reason": reason,
                        "model": identity,
                        "evidence": fresh if status == "CONDITIONAL" else []})
    return {"task": task, "selection_sha256": snap["selection_sha256"],
            "as_of": current_day.isoformat(),
            "comparison": "NOT_COMPARABLE", "ranking": None,
            "status": "CONDITIONAL" if any(r["status"] == "CONDITIONAL" for r in results)
            else "INSUFFICIENT_EVIDENCE", "results": results}


def main(argv=None, *, today_utc=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True)
    parser.add_argument("--available", action="append", default=[], help="exact eligible model ID; repeat")
    parser.add_argument("--constraints-confirmed", action="store_true",
                        help="confirm provider/harness/features/budget/access for all supplied IDs")
    args = parser.parse_args(argv)
    print(json.dumps(
        select(load(), args.task, args.available, args.constraints_confirmed, today_utc),
        ensure_ascii=False,
        indent=2,
    ))


if __name__ == "__main__":
    main()
