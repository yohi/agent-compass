"""Policy-bounded, owner-opt-in adoption of public, candidate-only PRs."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import adoption
import advisory
import compass
import generator

ROOT = Path(__file__).resolve().parent
REPO = adoption.REPO
POLICY_PATH = "registry/adoption-policy.json"
REGISTRY_PATHS = ("registry/sources.json", "registry/targets.json", "registry/practices.json",
                  "registry/generation.json", "registry/audit.json")
MODES = {"manual", "assisted", "conservative"}
BOT = "github-actions[bot]"
# Conservative lexical exclusion, not proof that advice is safe.
SENSITIVE = re.compile(
    r"\b(?:secur(?:ity|e)|permission|credential|password|secret|sandbox|auth(?:entication|orization)?|"
    r"privilege|bypass|disable|network access|tool execution|system prompt|approval|"
    r"system instruction|agent[s]?\.md|delete|destructive|production|billing|paid)\b"
    r"|セキュリティ|権限|認証|認可|秘密|パスワード|サンドボックス|承認|課金|削除|無効化|本番",
    re.IGNORECASE)
# The source proposal may contain 'disable thinking' as legitimate runtime guidance;
# do not exempt other security-related matches. Exact model-scope and placement are mandatory.
SENSITIVE_EXCEPT = re.compile(r"\bdisable\s+(?:the\s+)?thinking(?:\s+mode)?\b|思考(?:モード)?を無効化",
                              re.IGNORECASE)


def require(ok, code):
    if not ok:
        raise ValueError(code)


def gh(*args, payload=None, merge_transition=None):
    return compass.gh(*args, payload=payload, merge_transition=merge_transition)


def mode_value(env):
    mode = env.get("KNOWLEDGE_ADOPTION_MODE", "") or "manual"
    require(mode in MODES, "unsupported_adoption_mode")
    return mode


def _upstream_number(env, name):
    value = env.get(name)
    require(
        isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value),
        "upstream_run_identity",
    )
    return int(value)


def verify_upstream_advisory(endpoint, env):
    """Verify the exact advisory workflow attempt and its successful evaluator job."""
    run_id = _upstream_number(env, "UPSTREAM_RUN_ID")
    attempt = _upstream_number(env, "UPSTREAM_RUN_ATTEMPT")
    workflow_id = _upstream_number(env, "UPSTREAM_WORKFLOW_ID")
    head_sha = env.get("UPSTREAM_HEAD_SHA")
    require(isinstance(head_sha, str) and adoption.commit_sha(head_sha),
            "upstream_run_identity")
    try:
        run = gh(f"{endpoint}/actions/runs/{run_id}/attempts/{attempt}")
    except Exception:
        raise ValueError("upstream_run_unavailable") from None
    owner = REPO.split("/", 1)[0]
    expected = {
        "id": run_id,
        "workflow_id": workflow_id,
        "name": "Independent adoption advisory",
        "path": ".github/workflows/advisory.yml",
        "event": env.get("UPSTREAM_EVENT"),
        "status": "completed",
        "conclusion": "success",
        "head_branch": "master",
        "head_sha": head_sha,
    }
    require(isinstance(run, dict)
            and all(run.get(field) == value for field, value in expected.items())
            # The attempt-specific endpoint pins the attempt; GitHub may omit
            # the optional `run_attempt` field. A present value must still
            # equal the attempt.
            and run.get("run_attempt", attempt) == attempt
            and run.get("event") in {"schedule", "workflow_dispatch"}
            and env.get("UPSTREAM_BRANCH") == "master"
            and env.get("UPSTREAM_CONCLUSION") == "success"
            and isinstance(run.get("repository"), dict)
            and run["repository"].get("full_name") == env.get("UPSTREAM_REPOSITORY") == REPO
            and isinstance(run.get("head_repository"), dict)
            and run["head_repository"].get("full_name") == env.get("UPSTREAM_REPO") == REPO
            and isinstance(run.get("actor"), dict)
            and run["actor"].get("login") == owner
            and isinstance(run.get("triggering_actor"), dict)
            and run["triggering_actor"].get("login") == owner,
            "upstream_run_identity")
    try:
        jobs_page = gh(
            f"{endpoint}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
        )
    except Exception:
        raise ValueError("upstream_job_unavailable") from None
    jobs = jobs_page.get("jobs") if isinstance(jobs_page, dict) else None
    require(
        isinstance(jobs_page, dict)
        and type(jobs_page.get("total_count")) is int
        and isinstance(jobs, list)
        and jobs_page["total_count"] == len(jobs),
        "upstream_jobs_shape",
    )
    evaluator_jobs = [
        job for job in jobs
        if isinstance(job, dict) and job.get("name") == "advisory"
    ]
    require(len(evaluator_jobs) == 1, "upstream_evaluator_job")
    job = evaluator_jobs[0]
    steps = job.get("steps")
    require(
        job.get("run_id") == run_id
        # Same attempt-specific tolerance: absent or null `run_attempt` is
        # acceptable here because the endpoint path pins the attempt; a
        # present value must still equal the attempt.
        and (job.get("run_attempt") is None or job.get("run_attempt") == attempt)
        and job.get("head_sha") == head_sha
        and job.get("status") == "completed"
        and job.get("conclusion") == "success"
        and isinstance(steps, list),
        "upstream_evaluator_job",
    )
    evaluator_steps = [
        step for step in steps
        if isinstance(step, dict)
        and step.get("name") == "Evaluate public candidate PRs"
    ]
    require(
        len(evaluator_steps) == 1
        and evaluator_steps[0].get("status") == "completed"
        and evaluator_steps[0].get("conclusion") == "success",
        "upstream_evaluator_step",
    )
    return {
        "run_id": run_id,
        "run_attempt": attempt,
        "workflow_id": workflow_id,
        "head_sha": head_sha,
    }


def policy():
    p = compass.read_json(ROOT / POLICY_PATH)
    # Registry policy can narrow defaults, not expand authority without code change.
    require(set(p) == {"schema_version", "allowed_targets", "allowed_categories", "allowed_statuses",
                       "allowed_placements", "configuration_kind", "max_items", "max_merges_per_run",
                       "require_complete_source"} and p["schema_version"] == 1, "policy_shape")
    for key, maximum in (("allowed_targets", {"family", "model"}),
                         ("allowed_categories", {"reasoning", "prompting", "context"}),
                         ("allowed_statuses", {"conditional", "recommended"}),
                         ("allowed_placements", {"configuration", "author-guidance"})):
        require(isinstance(p[key], list) and bool(p[key]) and set(p[key]) <= maximum, "policy_scope")
    require(p["configuration_kind"] == "api-or-runtime" and type(p["max_items"]) is int
            and 1 <= p["max_items"] <= 3 and p["max_merges_per_run"] == 1
            and p["require_complete_source"] is True, "policy_limits")
    return p


def selected_advice(comments, report, head):
    """Read the exact existing bot ADOPT comment; never execute model-authored text."""
    marker = f"<!-- {advisory.COMMENT_MARKER}:{head} -->"
    found = [c for c in comments if c.get("user", {}).get("login") == BOT
             and isinstance(c.get("body"), str) and c["body"].startswith(marker)]
    if len(found) != 1:
        return None
    c = found[0]
    body = c["body"]
    require(len(body.encode()) <= 30000 and type(c.get("id")) is int and c["id"] > 0, "advice_shape")
    # Reject altered/ambiguous evidence when update metadata is available.
    require(c.get("created_at") == c.get("updated_at") and c.get("created_at") is not None,
            "advice_edited")
    lines = body.splitlines()
    if len(lines) < 15 or lines[1] != "## Independent adoption advisory — ADOPT":
        return None
    def field(prefix):
        vals = [s[len(prefix):] for s in lines if s.startswith(prefix)]
        require(len(vals) == 1, "advice_field")
        return vals[0]
    require(field("- Proposal HEAD: ") == head
            and field("- Source snapshot SHA-256: ") == report["source_sha256"], "advice_identity")
    master = field("- Registry base: ")
    reviewer = field("- Reviewer: ").split(" / ")
    require(adoption.commit_sha(master) and len(reviewer) == 2
            and advisory.valid_model(*reviewer), "advice_provenance")
    require("Exact source/record validation passed; semantic judgment is unverified model advice." in lines,
            "advice_validation")
    require(all(any(line.startswith(f"- {i}. **ADOPT** — ") for line in lines)
                for i in range(1, len(report["proposals"]) + 1)), "advice_incomplete")
    # Only the exact structured decisions block is consumed.
    fence = chr(96) * 3
    pattern = r"(?m)^" + fence + r"json\n([\s\S]*?)\n" + fence + r"$"
    blocks = re.findall(pattern, body)
    require(len(blocks) == 1, "advice_decisions")
    selected = adoption.decisions(blocks[0], len(report["proposals"]))
    require(len(selected) == len(report["proposals"]), "advice_partial")
    return {"comment_id": c["id"], "comment_sha256": compass.digest(body),
            "registry_base": master, "provider": reviewer[0], "model": reviewer[1],
            "decisions": selected}


def eligible(report, selected, targets, source, content, p):
    items = report["proposals"]
    if report["partial_source"] or len(content.encode()) > 30000 or not (1 <= len(items) <= p["max_items"]):
        return False
    if len(selected) != len(items):
        return False
    for item, d in zip(items, selected):
        proposed = item["proposed"]
        if (item["action"] != "add" or item["practice_id"] != ""
                or proposed["target"] != source["target"]
                or targets.get(proposed["target"], {}).get("kind") not in p["allowed_targets"]
                or proposed["category"] not in p["allowed_categories"]
                or proposed["local_eval"] != "not_verified"
                or d["status"] not in p["allowed_statuses"]
                or d["placement"] not in p["allowed_placements"]):
            return False
        if d["placement"] == "configuration" and d.get("configuration_kind") != p["configuration_kind"]:
            return False
        text = " ".join(proposed[k] for k in ("en", "ja", "scope", "reason"))
        if SENSITIVE.search(SENSITIVE_EXCEPT.sub("", text)):
            return False
    return True


def same_registry(endpoint, old, master):
    """Allow intervening code-only commits, not a changed registry review context."""
    if old == master:
        return True
    # Compare exact immutable file blobs rather than trusting a truncated diff.
    comparison = gh(f"{endpoint}/compare/{old}...{master}")
    if comparison.get("behind_by") != 0 or comparison.get("status") not in {"ahead", "identical"}:
        return False
    for path in REGISTRY_PATHS:
        a = gh(f"{endpoint}/contents/{path}?ref={old}")
        b = gh(f"{endpoint}/contents/{path}?ref={master}")
        if a.get("type") != "file" or b.get("type") != "file" or a.get("sha") != b.get("sha"):
            return False
    return True


def comments_for(endpoint, number):
    pages = gh("--paginate", "--slurp", f"{endpoint}/issues/{number}/comments?per_page=100")
    return [c for page in pages for c in page]


def check_candidate(endpoint, pr, master, registries, p):
    number, head = pr["number"], pr["head"]["sha"]
    current = adoption.get_pr(endpoint, number, head)
    require(current["user"]["login"] == BOT, "candidate_author")
    report, path, raw = adoption.get_candidate(endpoint, number, head, current)
    advice = selected_advice(comments_for(endpoint, number), report, head)
    if advice is None or not same_registry(endpoint, advice["registry_base"], master):
        return None
    s, t, practices, g, audit = registries
    source = s.get(report["source_id"])
    require(source and source["url"] == report["source_url"], "source_registration_changed")
    body, fmt, _ = compass.fetch_document(source, {urlsplit(source["url"]).hostname})
    content = compass.normalize(body, fmt)
    adoption.validate_report(report, source, practices, content)
    if not eligible(report, advice["decisions"], t, source, content, p):
        return None
    return current, report, path, raw, advice, content


def read_pr(endpoint, number, head, draft=None, sleep=time.sleep):
    for attempt in range(6):
        pr = gh(f"{endpoint}/pulls/{number}")
        require(pr["state"] == "open"
                and pr["head"]["repo"]["full_name"] == REPO
                and pr["base"]["repo"]["full_name"] == REPO
                and pr["base"]["ref"] == "master" and pr["user"]["login"] == BOT
                and re.fullmatch(r"compass-proposals/[a-f0-9]{64}", pr["head"]["ref"]),
                "prepared_pr_scope_changed")
        if pr["head"]["sha"] == head and (draft is None or pr["draft"] is draft):
            return pr
        # Only tolerate API propagation lag when the branch ref is already exact.
        require(adoption.current_ref(endpoint, pr["head"]["ref"]) == head, "prepared_ref_changed")
        if attempt < 5:
            sleep(2)
    raise ValueError("prepared_pr_state_timeout")


def blob_id(text):
    raw = text.encode("utf-8")
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def read_data(endpoint, path, ref, limit=4000000):
    entry = gh(f"{endpoint}/contents/{path}?ref={ref}")
    require(entry["type"] == "file" and entry["encoding"] == "base64"
            and type(entry["size"]) is int and 0 < entry["size"] <= limit, "prepared_data_shape")
    raw = base64.b64decode("".join(entry["content"].split()), validate=True)
    require(len(raw) == entry["size"], "prepared_data_size")
    text = raw.decode("utf-8")
    require(blob_id(text) == entry["sha"], "prepared_blob_identity")
    return text


def tree_files(endpoint, commit):
    obj = gh(f"{endpoint}/git/commits/{commit}")
    tree = gh(f"{endpoint}/git/trees/{obj['tree']['sha']}?recursive=1")
    require(tree.get("truncated") is False, "tree_truncated")
    rows = {x["path"]: (x["mode"], x["type"], x["sha"]) for x in tree["tree"]
            if x["type"] != "tree"}
    require(len(rows) == sum(x["type"] != "tree" for x in tree["tree"]), "tree_duplicate")
    return rows


def receipt_for(receipt, report, advice, raw, p, number, head, master, mode):
    receipt.update(state="AUTO_POLICY_SELECTED_PENDING_MERGE",
                   semantic_evidence="MODEL_ADVISORY_OWNER_POLICY_AUTHORIZED",
                   pr=number, approved_head=head, master_base=master,
                   actor=BOT, proposal_file_sha256=compass.digest(raw),
                   auto_adoption={"mode": mode, "policy_sha256": compass.digest(
                       json.dumps(p, sort_keys=True, ensure_ascii=True)), **advice})
    return receipt


def verify_prepared(endpoint, master, pr, registries, p):
    """Reconstruct expected data only; never check out or execute candidate code."""
    number, head = pr["number"], pr["head"]["sha"]
    pr = read_pr(endpoint, number, head)
    identity = pr["head"]["ref"].removeprefix("compass-proposals/")
    receipt_path = f"adoptions/{identity}.json"
    receipt = adoption.parse_json(read_data(endpoint, receipt_path, head, 40000), 40000)
    old, origin = receipt["master_base"], receipt["approved_head"]
    require(adoption.commit_sha(old) and adoption.commit_sha(origin)
            and receipt["state"] == "AUTO_POLICY_SELECTED_PENDING_MERGE"
            and receipt["auto_adoption"]["mode"] == "conservative"
            and receipt["pr"] == number, "prepared_receipt_scope")
    obj = gh(f"{endpoint}/git/commits/{head}")
    require([v["sha"] for v in obj["parents"]] == [origin, old], "prepared_parents")
    require(same_registry(endpoint, old, master), "prepared_registry_changed")
    source_id = receipt["source_id"]
    require(compass.ID.fullmatch(source_id), "prepared_source_id")
    path = f"proposals/{source_id}/{identity}.json"
    raw = read_data(endpoint, path, origin, adoption.MAX_PROPOSAL)
    report = adoption.parse_json(raw, adoption.MAX_PROPOSAL)
    require(adoption.proposal_path(report) == path, "prepared_proposal_identity")
    original = gh(f"{endpoint}/git/commits/{origin}")
    require([v["sha"] for v in original["parents"]] == [report["base_commit"]], "candidate_parent")
    original_base = tree_files(endpoint, report["base_commit"])
    require(path not in original_base, "candidate_already_present")
    expected_origin = {**original_base, path: ("100644", "blob", blob_id(raw))}
    require(tree_files(endpoint, origin) == expected_origin, "candidate_commit_scope")
    advice = selected_advice(comments_for(endpoint, number), report, origin)
    require(advice is not None and same_registry(endpoint, advice["registry_base"], master),
            "prepared_advice_changed")
    s, t, practices, g, audit = registries
    source = s.get(source_id)
    require(source and source["url"] == report["source_url"], "source_registration_changed")
    body, fmt, _ = compass.fetch_document(source, {urlsplit(source["url"]).hostname})
    content = compass.normalize(body, fmt)
    adoption.validate_report(report, source, practices, content)
    require(eligible(report, advice["decisions"], t, source, content, p), "prepared_policy_changed")
    files, expected = adoption.plan(report, advice["decisions"], *registries, content,
                                    receipt["source_checked"])
    expected = receipt_for(expected, report, advice, raw, p, number, origin, old, "conservative")
    require(receipt == expected, "prepared_receipt_mismatch")
    old_tree = tree_files(endpoint, old)
    current_tree = tree_files(endpoint, master)
    require(all(old_tree.get(k) == current_tree.get(k) for k in adoption.DATA_PATHS)
            and path not in old_tree and receipt_path not in old_tree
            and path not in current_tree and receipt_path not in current_tree, "prepared_data_base_changed")
    additions = {**files, path: raw, receipt_path: adoption.encode(expected)}
    # Unchanged files retain their existing bytes. The preparation wrote only
    # files whose generated text differed from the original trusted checkout.
    expected_delta = {k: v for k, v in additions.items()
                      if old_tree.get(k) != ("100644", "blob", blob_id(v))}
    require("registry/practices.json" in expected_delta
            and "registry/audit.json" not in expected_delta, "auto_write_scope")
    expected_old_tree = {**old_tree, **{k: ("100644", "blob", blob_id(v))
                                       for k, v in expected_delta.items()}}
    require(tree_files(endpoint, head) == expected_old_tree, "prepared_tree_mismatch")
    expected_merge_tree = {**current_tree, **{k: ("100644", "blob", blob_id(v))
                                            for k, v in expected_delta.items()}}
    return files, expected_merge_tree, receipt_path


def registries_now():
    s, t, practices = compass.load_registry()
    return (s, t, practices, generator.load_generation(t, practices),
            compass.read_json(ROOT / "registry/audit.json"))


def validation_title(number, head, master, nonce):
    return f"Adoption validation PR {number} {head} {master} {nonce}"


VALIDATION_PATH = ".github/workflows/validate-adoption.yml"


def validation_mismatches(run, run_id, master, title):
    # Only local field names are logged; never print arbitrary API values.
    expected = {
        "id": (run.get("id"), run_id),
        "head_sha": (run.get("head_sha"), master),
        "head_branch": (run.get("head_branch"), "master"),
        "event": (run.get("event"), "workflow_dispatch"),
        "path": (run.get("path"), VALIDATION_PATH),
        "display_title": (run.get("display_title"), title),
        "actor": ((run.get("actor") or {}).get("login"), BOT),
        "triggering_actor": ((run.get("triggering_actor") or {}).get("login"), BOT),
        "repository": ((run.get("repository") or {}).get("full_name"), REPO),
        "head_repository": ((run.get("head_repository") or {}).get("full_name"), REPO),
    }
    return [key for key, (actual, wanted) in expected.items() if actual != wanted]


def validation_jobs_ok(jobs):
    return (jobs.get("total_count") == 1 and len(jobs.get("jobs", [])) == 1
            and jobs["jobs"][0].get("name") == "validate"
            and jobs["jobs"][0].get("conclusion") == "success"
            and any(x.get("name") == "Validate exact prepared adoption" and x.get("conclusion") == "success"
                    for x in jobs["jobs"][0].get("steps", [])))


def validation_runs(endpoint, master):
    result = gh(f"{endpoint}/actions/workflows/validate-adoption.yml/runs"
                f"?event=workflow_dispatch&branch=master&head_sha={master}&per_page=100")
    require(isinstance(result, dict) and isinstance(result.get("workflow_runs"), list),
            "validation_list_shape")
    # Bounded search: a missed older result is not accepted as evidence.
    return result["workflow_runs"]


def wait_validation(endpoint, master, head, title, run_id, sleep, reused=False):
    mismatches = []
    identity_waits = 0
    for attempt in range(48):
        if run_id is None:
            matched = [r for r in validation_runs(endpoint, master) if r.get("display_title") == title]
            require(len(matched) <= 1, "validation_run_ambiguous")
            if matched:
                run_id = matched[0]["id"]
        if run_id is not None:
            require(type(run_id) is int and run_id > 0, "validation_run_id")
            try:
                run = gh(f"{endpoint}/actions/runs/{run_id}")
            except subprocess.CalledProcessError as exc:
                if advisory.diagnostic(exc) != "github_http_404" or identity_waits >= 5:
                    raise
                identity_waits += 1
                print("AUTO_ADOPTION_CI_IDENTITY_WAIT", run_id, "run_not_visible", flush=True)
                if attempt < 47:
                    sleep(10)
                continue
            mismatches = validation_mismatches(run, run_id, master, title)
            if mismatches:
                identity_waits += 1
                print("AUTO_ADOPTION_CI_IDENTITY_WAIT", run_id, ",".join(mismatches), flush=True)
                require(identity_waits <= 5, "validation_run_identity")
            elif run.get("status") == "completed":
                require(run.get("conclusion") == "success", "validation_ci_failed")
                run_attempt = run.get("run_attempt")
                require(type(run_attempt) is int and run_attempt > 0, "validation_run_attempt")
                # Bind jobs to the exact run attempt, not an earlier/later rerun.
                jobs = gh(f"{endpoint}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100")
                require(validation_jobs_ok(jobs), "validation_job_missing")
                if reused:
                    print("AUTO_ADOPTION_CI_REUSED", run_id, head, flush=True)
                print("AUTO_ADOPTION_CI_VERIFIED", run_id, head, flush=True)
                return
        if attempt < 47:
            sleep(10)
    require(not mismatches, "validation_run_identity")
    raise ValueError("validation_ci_timeout")


def dispatch_validation(endpoint, master, number, head, env, sleep=time.sleep):
    nonce = env.get("GITHUB_RUN_ID", "") + "-" + env.get("GITHUB_RUN_ATTEMPT", "")
    require(re.fullmatch(r"[0-9]+-[0-9]+", nonce), "validation_nonce")
    title = validation_title(number, head, master, nonce)
    require(adoption.current_ref(endpoint, "master") == master, "master_changed_before_ci")
    # The master SHA binds the exact trusted validator and policy as well as
    # its inputs. Never reuse a result after master or prepared HEAD changes.
    prefix = validation_title(number, head, master, "")
    for run in validation_runs(endpoint, master):
        previous = run.get("display_title", "")
        run_id = run.get("id")
        if (isinstance(previous, str) and previous.startswith(prefix)
                and re.fullmatch(r"[0-9]+-[0-9]+", previous[len(prefix):])
                and type(run_id) is int and run_id > 0
                and run.get("status") == "completed" and run.get("conclusion") == "success"
                and not validation_mismatches(run, run_id, master, previous)):
            wait_validation(endpoint, master, head, previous, run_id, sleep, reused=True)
            require(adoption.current_ref(endpoint, "master") == master, "master_changed_after_ci")
            return
    result = gh("--method", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10",
                f"{endpoint}/actions/workflows/validate-adoption.yml/dispatches",
                payload={"ref": "master", "inputs": {"proposal_pr": str(number),
                         "prepared_head": head, "expected_master": master, "nonce": nonce}})
    run_id = result.get("workflow_run_id") if isinstance(result, dict) else None
    wait_validation(endpoint, master, head, title, run_id, sleep)
    require(adoption.current_ref(endpoint, "master") == master, "master_changed_after_ci")


def validate_dispatched(repo, master, env):
    require(repo == REPO and adoption.commit_sha(master)
            and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and env.get("GITHUB_ACTOR") == BOT and env.get("TRIGGERING_ACTOR") == BOT
            and env.get("EXPECTED_MASTER") == master, "validation_execution_context")
    number, head = env.get("PROPOSAL_PR", ""), env.get("PREPARED_HEAD", "")
    require(re.fullmatch(r"[1-9][0-9]{0,9}", number) and adoption.commit_sha(head),
            "validation_inputs")
    endpoint = f"repos/{repo}"
    require(adoption.current_ref(endpoint, "master") == master, "master_changed")
    pr = read_pr(endpoint, int(number), head)
    files, _, _ = verify_prepared(endpoint, master, pr, registries_now(), policy())
    adoption.validate_build(files)
    require(adoption.current_ref(endpoint, "master") == master, "master_changed_during_validation")
    read_pr(endpoint, int(number), head)
    print("EXACT_PREPARED_ADOPTION_VALIDATED", head, flush=True)
    return 0


def only_optional_bot_ci_pending(endpoint, head):
    """Do not approve pending PR runs. A successful trusted dispatch replaces
    the local validation evidence only; GitHub's merge rules remain authoritative."""
    branch = gh(f"{endpoint}/branches/master")
    if branch.get("protected") is not False:
        return False
    checks = gh(f"{endpoint}/commits/{head}/check-runs?per_page=100")
    if checks["total_count"] != len(checks["check_runs"]) or any(
            c["status"] != "completed" or c["conclusion"] not in {"success", "neutral", "skipped"}
            for c in checks["check_runs"]):
        return False
    status = gh(f"{endpoint}/commits/{head}/status?per_page=100")
    if status["total_count"] != len(status["statuses"]) or any(
            x["state"] != "success" for x in status["statuses"]):
        return False
    runs = gh(f"{endpoint}/actions/runs?head_sha={head}&per_page=100")
    if runs["total_count"] != len(runs["workflow_runs"]):
        return False
    pending = [r for r in runs["workflow_runs"] if r["status"] != "completed"
               or r["conclusion"] != "success"]
    return bool(pending) and all(r["head_sha"] == head and r["event"] == "pull_request"
              and r["path"] == ".github/workflows/validate.yml"
              and r["actor"]["login"] == BOT and r["status"] == "completed"
              and r["conclusion"] == "action_required" for r in pending)


def prepare(endpoint, master, candidate, registries, p, mode):
    pr, report, path, raw, advice, content = candidate
    number, head, branch = pr["number"], pr["head"]["sha"], pr["head"]["ref"]
    files, receipt = adoption.plan(report, advice["decisions"], *registries, content,
                                    datetime.now(timezone.utc).date().isoformat())
    receipt = receipt_for(receipt, report, advice, raw, p, number, head, master, mode)
    receipt_path = f"adoptions/{report['identity']}.json"
    require(not (ROOT / receipt_path).exists() and not (ROOT / path).exists(), "already_adopted_or_merged")
    changed = {k: v for k, v in files.items() if (ROOT / k).read_text(encoding="utf-8") != v}
    require("registry/practices.json" in changed and "registry/audit.json" not in changed, "auto_write_scope")
    adoption.validate_build(files)
    require(adoption.current_ref(endpoint, "master") == master, "master_changed_during_validation")
    adoption.get_pr(endpoint, number, head)
    require(adoption.current_ref(endpoint, branch) == head, "candidate_ref_changed")
    # Re-read exact advisory before writing; edits/deletion are fail-closed.
    require(selected_advice(comments_for(endpoint, number), report, head) == advice, "advice_changed")
    tree = gh(f"{endpoint}/git/commits/{master}")["tree"]["sha"]
    additions = {**changed, path: raw, receipt_path: adoption.encode(receipt)}
    result = gh("--method", "POST", f"{endpoint}/git/trees", payload={"base_tree": tree, "tree": [
        {"path": k, "mode": "100644", "type": "blob", "content": v} for k, v in sorted(additions.items())]})
    new = gh("--method", "POST", f"{endpoint}/git/commits", payload={
        "message": f"Prepare policy-selected knowledge adoption for PR #{number}",
        "tree": result["sha"], "parents": [head, master]})
    require(adoption.current_ref(endpoint, "master") == master
            and adoption.current_ref(endpoint, branch) == head, "ref_changed_before_update")
    gh("--method", "PATCH", f"{endpoint}/git/refs/heads/{branch}",
       payload={"sha": new["sha"], "force": False})
    require(adoption.current_ref(endpoint, branch) == new["sha"], "ref_readback_failed")
    print("AUTO_ADOPTION_PREPARED", number, new["sha"], flush=True)
    return number, new["sha"], result["sha"], receipt_path


def verify_merge_inputs(endpoint, master, head, branch, expected_tree):
    """Verify a conflict-free three-way file tree using immutable Git objects.

    PR base.sha and refs/pull/N/merge can describe an older base. Neither is
    authority for the current master. Do not write or update either branch.
    """
    require(re.fullmatch(r"compass-proposals/[a-f0-9]{64}", branch), "prepared_branch")
    require(adoption.current_ref(endpoint, "master") == master, "master_changed_before_merge")
    require(adoption.current_ref(endpoint, branch) == head, "prepared_ref_changed_before_merge")
    commit = gh(f"{endpoint}/git/commits/{head}")
    parents = commit["parents"]
    require(len(parents) == 2 and adoption.commit_sha(parents[1]["sha"]), "prepared_parents")
    old = parents[1]["sha"]
    comparison = gh(f"{endpoint}/compare/{master}...{head}")
    require(comparison.get("merge_base_commit", {}).get("sha") == old, "unexpected_merge_base")
    old_tree = tree_files(endpoint, old)
    current_tree = old_tree if old == master else tree_files(endpoint, master)
    prepared_tree = tree_files(endpoint, head)
    # Only non-overlapping or identical file changes are allowed. Refuse
    # even text-mergeable overlapping changes instead of guessing content.
    projected = dict(current_tree)
    for path in set(old_tree) | set(prepared_tree):
        before, after = old_tree.get(path), prepared_tree.get(path)
        if before == after:
            continue
        current = current_tree.get(path)
        require(current == before or current == after, "overlapping_merge_change")
        if after is None:
            projected.pop(path, None)
        else:
            projected[path] = after
    # Reject file/directory path collisions, including gitlinks.
    for path in projected:
        parts = path.split("/")
        require(not any("/".join(parts[:i]) in projected for i in range(1, len(parts))),
                "merge_path_collision")
    if isinstance(expected_tree, dict):
        require(projected == expected_tree, "projected_merge_tree_mismatch")
    else:
        require(old == master and commit["tree"]["sha"] == expected_tree
                and projected == prepared_tree, "projected_merge_tree_mismatch")
    # Exact live refs again after immutable-object checks, as close as
    # possible to the ordinary GitHub merge call.
    require(adoption.current_ref(endpoint, "master") == master, "master_changed_before_merge")
    require(adoption.current_ref(endpoint, branch) == head, "prepared_ref_changed_before_merge")
    print("AUTO_ADOPTION_MERGE_INPUTS_VERIFIED", master, head, flush=True)


def canonical_merged_master(endpoint, master, head, expected_tree, live):
    """Read-only canonical check that ``live`` is an exact merge of ``head``.

    The commit at ``live`` must carry the expected tree and the exact
    ``[master, head]`` parents, and the live master ref must still point at
    ``live``. Used by both the fenced merge-transition proof and the response
    -lost reconciliation so acceptance is one identical canonical contract.
    Raises on any mismatch and returns the verified merge SHA.
    """
    actual = gh(f"{endpoint}/git/commits/{live}")
    if not isinstance(actual, dict) or not isinstance(actual.get("tree"), dict):
        raise ValueError("merged_tree_or_base_changed")
    if isinstance(expected_tree, dict):
        tree_matches = tree_files(endpoint, live) == expected_tree
    else:
        tree_matches = actual["tree"].get("sha") == expected_tree
    parents = (
        [row.get("sha") for row in actual["parents"]]
        if isinstance(actual.get("parents"), list) else None
    )
    require(tree_matches and parents == [master, head], "merged_tree_or_base_changed")
    require(adoption.current_ref(endpoint, "master") == live,
            "master_advanced_after_merge")
    return live


def reconcile_merge_landing(endpoint, master, head, expected_tree, number):
    """Read-only reconcile of a merge whose response was lost or refused.

    The live master ref decides: unchanged means the merge did not land and the
    run stays uncertain; an exact verified merge commit is remembered as a
    verified transition; anything else fails closed. No merge API retry.
    """
    live = adoption.current_ref(endpoint, "master")
    if live == master:
        print("AUTO_ADOPTION_MERGE_RESPONSE_LOST", number, flush=True)
        raise ValueError("merge_reconcile_required") from None
    try:
        canonical_merged_master(endpoint, master, head, expected_tree, live)
    except ValueError:
        print("AUTO_ADOPTION_MERGE_RECONCILE_MISMATCH", number, live, flush=True)
        raise ValueError("merge_reconcile_required") from None
    import knowledge_pipeline
    knowledge_pipeline.record_legacy_transition("legacy_auto_adoption", master, live)
    return live


def merge_and_publish(endpoint, master, prepared, env, sleep=time.sleep):
    number, head, expected_tree, receipt_path = prepared
    require(adoption.current_ref(endpoint, "master") == master, "master_changed_before_merge")
    dispatch_validation(endpoint, master, number, head, env, sleep)
    pr = read_pr(endpoint, number, head)
    # Drafts cannot merge. Mark ready only if still draft.
    if pr["draft"]:
        query = ("mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id})"
                 "{pullRequest{isDraft headRefOid}}}")
        result = gh("graphql", payload={"query": query, "variables": {"id": pr["node_id"]}})
        require(not result.get("errors") and result["data"]["markPullRequestReadyForReview"]["pullRequest"]
                == {"isDraft": False, "headRefOid": head}, "ready_for_review_failed")
    for attempt in range(4):
        pr = read_pr(endpoint, number, head, draft=False)
        if pr.get("mergeable") is not None and pr.get("mergeable_state") != "unknown":
            break
        if attempt < 3:
            sleep(3)
    # Existing branch rules and checks are authoritative. No --admin, approval or
    # invented check status. If checks are pending/blocked, leave prepared PR for Owner.
    state = pr.get("mergeable_state")
    acceptable = state == "clean" or (state == "unstable" and only_optional_bot_ci_pending(endpoint, head))
    if pr.get("mergeable") is not True or not acceptable:
        print("AUTO_ADOPTION_PENDING_GITHUB_CHECKS", number, flush=True)
        return "PENDING"
    verify_merge_inputs(endpoint, master, head, pr["head"]["ref"], expected_tree)
    # GitHub's REST merge SHA guards the HEAD, not an atomic expected-base SHA.
    # The merge is fenced; a legitimate merge advances the master ref, so the
    # transition must be canonically verified before any later effect reuses it.
    fence_verified = []

    def verified_transition(live):
        sha = canonical_merged_master(
            endpoint, master, head, expected_tree, live["master_sha"])
        fence_verified.append(sha)
        return sha
    try:
        merged = gh("--method", "PUT", f"{endpoint}/pulls/{number}/merge",
                    payload={"sha": head, "merge_method": "merge",
                             "commit_title": f"Adopt policy-selected knowledge (#{number})"},
                    merge_transition=verified_transition)
        require(merged.get("merged") is True and adoption.commit_sha(merged.get("sha")),
                "merge_rejected")
        sha = merged["sha"]
        verified = False
    except subprocess.CalledProcessError:
        # The merge PUT response was lost, so the merge may or may not have
        # landed. Do not retry: a retry could double-apply or merge onto an
        # unrelated master. Reconcile against the live master ref instead.
        sha = reconcile_merge_landing(endpoint, master, head, expected_tree, number)
        verified = True
    except ValueError as error:
        if str(error) != "legacy_control_reconcile_required":
            raise
        # The fence refused to bless the observed master change: an unrelated
        # update raced the merge, or the result did not match the prepared
        # identity. Reconcile read-only with the same canonical checks.
        sha = reconcile_merge_landing(endpoint, master, head, expected_tree, number)
        verified = True
    if not verified and not fence_verified:
        # Canonical commit/tree and live ref verification before deployment
        # whenever the fenced transition proof has not already verified it.
        sha = canonical_merged_master(endpoint, master, head, expected_tree, sha)
    print("AUTO_ADOPTION_MERGED", number, sha, flush=True)
    # GITHUB_TOKEN merges do not trigger ordinary push workflows. Explicit dispatch
    # is supported; existing portal-health workflow verifies the published snapshot.
    gh("--method", "POST", f"{endpoint}/actions/workflows/pages.yml/dispatches", payload={"ref": "master"})
    print("AUTO_ADOPTION_PAGES_DISPATCHED", sha, flush=True)
    return "MERGED"


def run(repo, master, env, event):
    require(repo == REPO and adoption.commit_sha(master)
            and event in {"schedule", "workflow_dispatch", "workflow_run"}, "auto_execution_context")
    mode = mode_value(env)
    if mode == "manual":
        print("AUTO_ADOPTION_DISABLED")
        return 0
    if event == "workflow_dispatch":
        require(env.get("REPOSITORY_OWNER") == env.get("GITHUB_ACTOR")
                == env.get("TRIGGERING_ACTOR") == "yohi", "owner_authorization")
    if event == "workflow_run":
        require(env.get("UPSTREAM_BRANCH") == "master" and env.get("UPSTREAM_REPO") == REPO
                and env.get("UPSTREAM_CONCLUSION") == "success", "upstream_scope")
        env["KNOWLEDGE_CONTROL_UPSTREAM_VERIFIED"] = "false"
        verify_upstream_advisory(endpoint=f"repos/{repo}", env=env)
        env["KNOWLEDGE_CONTROL_UPSTREAM_VERIFIED"] = "true"
    p = policy()
    endpoint = f"repos/{repo}"
    require(adoption.current_ref(endpoint, "master") == master, "master_changed")
    registries = registries_now()
    pages = gh("--paginate", "--slurp", f"{endpoint}/pulls?state=open&base=master&per_page=100")
    candidates = [pr for page in pages for pr in page if pr["user"]["login"] == BOT and pr["head"]["repo"]
                  and pr["head"]["repo"]["full_name"] == REPO
                  and re.fullmatch(r"compass-proposals/[a-f0-9]{64}", pr["head"]["ref"])]
    for pr in sorted(candidates, key=lambda v: v["number"]):
        # Resume only bot-policy conservative receipts; never touch an owner
        # selection or assisted draft. No new candidate commit or LLM call.
        if mode == "conservative":
            identity = pr["head"]["ref"].removeprefix("compass-proposals/")
            changed = gh("--paginate", "--slurp", f"{endpoint}/pulls/{pr['number']}/files?per_page=100")
            if any(x["filename"] == f"adoptions/{identity}.json" for page in changed for x in page):
                if event != "workflow_dispatch":
                    print("AUTO_ADOPTION_PREPARED_OWNER_RESUME_REQUIRED", pr["number"], flush=True)
                    continue
                try:
                    _, expected_tree, receipt_path = verify_prepared(endpoint, master, pr, registries, p)
                except (ValueError, KeyError, TypeError, IndexError, OSError) as exc:
                    code = exc.args[0] if type(exc) is ValueError and len(exc.args) == 1 and isinstance(exc.args[0], str) and re.fullmatch(r"[a-z_]{1,80}", exc.args[0]) else advisory.diagnostic(exc)
                    print("AUTO_ADOPTION_OWNER_REVIEW_REQUIRED", pr["number"], code, flush=True)
                    continue
                print("AUTO_ADOPTION_RESUMED", pr["number"], pr["head"]["sha"], flush=True)
                merge_and_publish(endpoint, master, (pr["number"], pr["head"]["sha"],
                                  expected_tree, receipt_path), env)
                return 0
        if pr["draft"] is not True:
            continue
        try:
            candidate = check_candidate(endpoint, pr, master, registries, p)
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            print("AUTO_ADOPTION_OWNER_REVIEW_REQUIRED", pr["number"], flush=True)
            continue
        if candidate is None:
            print("AUTO_ADOPTION_OWNER_REVIEW_REQUIRED", pr["number"], flush=True)
            continue
        # At most one preparation per run: validated local registry is then modified.
        prepared = prepare(endpoint, master, candidate, registries, p, mode)
        if mode == "conservative":
            merge_and_publish(endpoint, master, prepared, env)
        return 0
    print("AUTO_ADOPTION_NO_ELIGIBLE_CANDIDATE")
    return 0


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--validate-prepared"]:
            sys.exit(validate_dispatched(os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_SHA"), os.environ))
        require(not sys.argv[1:], "unknown_arguments")
        sys.exit(run(os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_SHA"),
                     os.environ, os.environ.get("GITHUB_EVENT_NAME")))
    except Exception as exc:
        # Fixed reason codes only, never external response or model text.
        code = exc.args[0] if type(exc) is ValueError and len(exc.args) == 1 and isinstance(exc.args[0], str) \
            and re.fullmatch(r"[a-z_]{1,80}", exc.args[0]) else advisory.diagnostic(exc)
        print("AUTO_ADOPTION_STOPPED:", code, file=sys.stderr, flush=True)
        sys.exit(1)
