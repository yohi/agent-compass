"""Conservative task-to-model evidence gate; no inference or network calls."""
import argparse
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}\Z", re.ASCII)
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


def rows(data, key):
    values = data[key]
    require(isinstance(values, list) and len(values) <= 500, "invalid rows: " + key)
    out = {}
    for row in values:
        ident = row["id"]
        pattern = r"MS-\d{3}" if key == "evidence" else ID
        require(isinstance(ident, str) and re.fullmatch(pattern, ident) and ident not in out,
                "invalid or duplicate ID: " + key)
        out[ident] = row
    return out


def validate(data):
    require(type(data["schema_version"]) is int and data["schema_version"] == 1, "schema")
    require(data["policy"]["max_age_days"] == 90 and data["policy"]["ranking"] == "disabled", "policy")
    tasks, models, sources, evidence, benchmarks = (
        rows(data, k) for k in ("tasks", "models", "sources", "evidence", "benchmarks"))
    for t in tasks.values():
        require(all(isinstance(t[k], str) and t[k].strip() for k in ("ja", "en")), "task label")
    for m in models.values():
        require(all(isinstance(m[k], str) and m[k].strip() for k in ("family", "name")), "model identity")
    for sid, s in sources.items():
        require(sid in APPROVED, "unapproved source")
        pub, url, allowed, family = APPROVED[sid]
        require((s["publisher"], s["url"]) == (pub, url)
                and s["kind"] == "official_recommendation", "source identity")
        require(set(s["model_ids"]) == allowed and all(m in models and models[m]["family"] == family
                    for m in allowed), "source model scope")
        require(0 < (day(s["expires"]) - day(s["inspected"])).days <= 90, "freshness window")
        require(s["content_sha256"] is None, "v1 source bytes not archived")
    seen = set()
    for e in evidence.values():
        require(e["source"] in sources and e["kind"] == "official_recommendation", "evidence type/source")
        s = sources[e["source"]]
        require(e["model"] in s["model_ids"], "exact model scope")
        require(isinstance(e["tasks"], list) and e["tasks"] and len(set(e["tasks"])) == len(e["tasks"])
                and all(t in tasks for t in e["tasks"]), "task scope")
        require(day(e["reviewed"]) == day(s["inspected"]), "review/source date mismatch")
        require(e["effort"] in (None, "low", "medium", "high", "extra-high", "max"), "effort")
        require(all(isinstance(e[k], str) and 0 < len(e[k].strip()) <= 1000
                    for k in ("locator", "ja", "en", "limitations")), "evidence detail")
        for t in e["tasks"]:
            key = (e["source"], e["model"], t)
            require(key not in seen, "ambiguous duplicate assertion")
            seen.add(key)
    for bid, b in benchmarks.items():
        require(bid in BENCHMARKS and (b["publisher"], b["url"]) == BENCHMARKS[bid]
                and b["kind"] == "independent_benchmark" and bool(b["limitations"]), "benchmark source")
        day(b["inspected"])
    # No numerical evaluation has been admitted. Until a separate comparison
    # contract is approved, even a plausible score must not influence choices.
    require(data["evaluations"] == [], "numeric evaluation admission disabled")
    return data


def load():
    return validate(json.loads((ROOT / "registry/model-selection.json").read_text(encoding="utf-8")))


def snapshot(data):
    validate(data)
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    sources = {s["id"]: s for s in data["sources"]}
    models = {m["id"]: m for m in data["models"]}
    matrix = {}
    for task in data["tasks"]:
        grouped = {}
        for e in data["evidence"]:
            if task["id"] not in e["tasks"]:
                continue
            s = sources[e["source"]]
            grouped.setdefault(e["model"], []).append({
                **e, "publisher": s["publisher"], "url": s["url"],
                "inspected": s["inspected"], "expires": s["expires"],
            })
        matrix[task["id"]] = [
            {"model": models[mid], "status": "CONDITIONAL", "evidence": grouped[mid]}
            for mid in sorted(grouped)]
    return {"schema_version": 1, "selection_sha256": hashlib.sha256(raw).hexdigest(),
            **data, "matrix": matrix}


def select(data, task, available, confirmed=False, today=None):
    # The caller supplies operational constraints as attestations, not evidence
    # about quality. Exact IDs only. No provider aliases or inferred family fit.
    snap = snapshot(data)
    require(task in snap["matrix"], "unknown task")
    require(isinstance(available, (list, tuple)) and len(available) <= 100
            and all(isinstance(m, str) and ID.fullmatch(m) for m in available), "invalid available IDs")
    require(type(confirmed) is bool, "invalid confirmation")
    today = day(today) if today is not None else datetime.now(timezone.utc).date()
    rows_by_id = {r["model"]["id"]: r for r in snap["matrix"][task]}
    results = []
    for mid in sorted(set(available)):
        r = rows_by_id.get(mid)
        fresh = [] if r is None else [e for e in r["evidence"]
                                      if day(e["inspected"]) <= today <= day(e["expires"])]
        if not confirmed:
            status, reason = "INSUFFICIENT_EVIDENCE", "operational_constraints_unconfirmed"
        elif not fresh:
            status, reason = "INSUFFICIENT_EVIDENCE", "no_current_exact_task_evidence"
        else:
            status, reason = "CONDITIONAL", "provider_starting_candidate_only"
        results.append({"model_id": mid, "status": status, "reason": reason,
                        "model": r["model"] if r else None,
                        "evidence": fresh if status == "CONDITIONAL" else []})
    return {"task": task, "selection_sha256": snap["selection_sha256"], "as_of": today.isoformat(),
            "comparison": "NOT_COMPARABLE", "ranking": None,
            "status": "CONDITIONAL" if any(r["status"] == "CONDITIONAL" for r in results)
            else "INSUFFICIENT_EVIDENCE", "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True)
    parser.add_argument("--available", action="append", default=[], help="exact eligible model ID; repeat")
    parser.add_argument("--constraints-confirmed", action="store_true",
                        help="confirm provider/harness/features/budget/access for all supplied IDs")
    args = parser.parse_args()
    print(json.dumps(select(load(), args.task, args.available, args.constraints_confirmed),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
