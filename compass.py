"""Agent Compass. External text is data, never executable instructions."""
import argparse
from collections import Counter
import gzip
import hashlib
from html.parser import HTMLParser
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zlib
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import evaluation
from signals import topic_signals, signal_changes, proposal_lines

ROOT = Path(__file__).resolve().parent
MAX_BYTES = 4 * 1024 * 1024
STATUSES = {"candidate", "recommended", "conditional", "discouraged", "deprecated",
            "superseded", "unverified"}
ISSUE_TITLE = "Agent Compass — source monitor state"
MARKER = "<!-- agent-compass-state-v1\n"
ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}\Z", re.ASCII)
HASH = re.compile(r"[0-9a-f]{64}\Z")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def index(rows):
    require(isinstance(rows, list), "registry must be a list")
    out = {}
    for row in rows:
        key = row["id"]
        require(isinstance(key, str) and key not in out, "invalid or duplicate id")
        out[key] = row
    return out


def safe_url(url, hosts):
    parsed = urlsplit(url)
    require(parsed.scheme == "https" and parsed.hostname in hosts and
            parsed.username is None and parsed.password is None and
            parsed.port in (None, 443), "unapproved HTTPS endpoint")
    return url


def load_registry(root=ROOT, *, git_root=None):
    sources, targets, practices = (
        index(read_json(Path(root) / "registry" / (name + ".json")))
        for name in ("sources", "targets", "practices")
    )
    for key, target in targets.items():
        require(ID.fullmatch(key) and target["kind"] in {"common", "harness", "family", "model"},
                "invalid target")
        require(bool(target["name"]), "missing target name")
    for key, source in sources.items():
        require(ID.fullmatch(key) and source["target"] in targets, "invalid source target")
        require(source["format"] in {"html", "text"}, "invalid source format")
        host = urlsplit(source["url"]).hostname
        require(host and "." in host and not host.replace(".", "").isdigit(), "invalid source host")
        safe_url(source["url"], {host})
        require(all(source[k] for k in ("publisher", "kind", "checked")), "missing source metadata")
        if "monitoring" in source:
            monitoring = source["monitoring"]
            require(key == "cursor-rules" and isinstance(monitoring, dict)
                    and set(monitoring) == {"status", "reason", "approval"}
                    and monitoring["status"] == "suspended"
                    and monitoring["reason"] ==
                    "cross-host redirect outside the approved source boundary"
                    and monitoring["approval"] ==
                    "AGENT_COMPASS_CURSOR_SOURCE_LIFECYCLE_RECOVERY",
                    "invalid source monitoring")
    # Lifecycle is optional; legacy targets make no availability assertion.
    for key, target in targets.items():
        if "lifecycle" not in target:
            continue
        lc = target["lifecycle"]
        require(target["kind"] == "model" and isinstance(lc, dict)
                and set(lc) == {"status", "checked", "source_id", "source_sha256", "quote_sha256",
                                "quote_length", "char_offset", "normalized_line"}
                and lc["status"] in {"unknown", "preview", "generally-available", "deprecated", "retired"}
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", lc["checked"])
                and lc["source_id"] in sources and sources[lc["source_id"]]["target"] == key
                and HASH.fullmatch(lc["source_sha256"]) and HASH.fullmatch(lc["quote_sha256"])
                and type(lc["quote_length"]) is int and 8 <= lc["quote_length"] <= 150
                and type(lc["char_offset"]) is int and lc["char_offset"] >= 0
                and type(lc["normalized_line"]) is int and lc["normalized_line"] > 0,
                "invalid model lifecycle evidence")
    for key, practice in practices.items():
        require(re.fullmatch(r"BP-[0-9]+", key) and practice["target"] in targets,
                "invalid practice target")
        require(practice["status"] in STATUSES and practice["local_eval"] in
                {"not_verified", "supported", "mixed", "contradicted"}, "invalid practice status")
        require(isinstance(practice["evidence"], list) and practice["evidence"] and
                all(s in sources for s in practice["evidence"]), "invalid evidence reference")
        require(all(practice[k] for k in ("en", "ja", "scope", "category", "reviewed")),
                "missing practice metadata")
    _validate_evaluation_registry(
        root,
        practices,
        git_root=Path(root) if git_root is None else Path(git_root),
    )
    return sources, targets, practices


def _validate_evaluation_registry(root, practices, *, git_root):
    cases_path = Path(root) / "registry" / "evaluation-cases.json"
    evidence_path = Path(root) / "registry" / "evaluation-evidence.json"
    require(cases_path.exists() == evidence_path.exists(),
            "evaluation registry files must both be present or absent")
    if cases_path.exists():
        evaluation_cases = evaluation.load_cases(cases_path)
        for case in evaluation_cases["cases"]:
            require(case["practice_id"] in practices, "evaluation case references unknown Practice")
        evaluation_data = read_json(evidence_path)
        require(isinstance(evaluation_data, dict)
                and set(evaluation_data) == {"schema_version", "evaluations"}
                and evaluation_data["schema_version"] == 1
                and isinstance(evaluation_data["evaluations"], list),
                "invalid evaluation evidence registry")
        evaluation_ids = set()
        for record in evaluation_data["evaluations"]:
            evaluation.validate_evidence(
                record, evaluation_cases, practices, git_root=git_root
            )
            require(record["evaluation_id"] not in evaluation_ids,
                    "duplicate evaluation evidence identity")
            evaluation_ids.add(record["evaluation_id"])


def source_suspended(source):
    if not isinstance(source, dict):
        return False
    monitoring = source.get("monitoring")
    return isinstance(monitoring, dict) and monitoring.get("status") == "suspended"


class TextExtractor(HTMLParser):
    SKIP = {"script", "style", "nav", "footer", "header", "aside", "noscript", "svg", "template"}
    BLOCK = {"p", "div", "li", "pre", "h1", "h2", "h3", "h4", "h5", "tr", "br", "section"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
            "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.body = []
        self.main = []

    def append(self, value):
        if not any(tag in self.SKIP for tag in self.stack):
            if "body" in self.stack:
                self.body.append(value)
            if "main" in self.stack or "article" in self.stack:
                self.main.append(value)

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK:
            self.append("\n")
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag in self.BLOCK:
            self.append("\n")

    def handle_endtag(self, tag):
        if tag in self.stack:
            pos = len(self.stack) - 1 - self.stack[::-1].index(tag)
            del self.stack[pos:]
        if tag in self.BLOCK:
            self.append("\n")

    def handle_data(self, data):
        self.append(data)


def normalize(raw, fmt):
    if fmt == "html":
        parser = TextExtractor()
        parser.feed(raw)
        raw = "".join(parser.main or parser.body)
    lines = [" ".join(line.split()) for line in raw.splitlines()]
    content = "\n".join(line for line in lines if line)
    require(len(content) >= 100, "empty or unexpectedly short source")
    return content


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def fingerprint(content):
    lines = content.splitlines()
    # A bounded sequence of position-based chunks plus a tail aggregate.
    # This detects changes without persisting third-party source text.
    chunks = [digest("\n".join(lines[i:i+24])) for i in range(0, min(len(lines), 24*23), 24)]
    if len(lines) > 24*23:
        chunks.append(digest("\n".join(lines[24*23:])))
    return {"sha256": digest(content), "lines": len(lines), "chunks": chunks}


class RestrictedRedirect(HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_url(newurl, self.hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def error_reason(exc):
    """Stable diagnostic codes; never publish arbitrary exception messages."""
    from urllib.error import HTTPError, URLError
    if isinstance(exc, HTTPError):
        return "http_" + str(exc.code) if 100 <= exc.code <= 599 else "http_error"
    if isinstance(exc, (TimeoutError,)) or (
            isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)):
        return "timeout"
    if isinstance(exc, UnicodeError):
        return "decode_error"
    if isinstance(exc, ValueError):
        return {
            "unapproved HTTPS endpoint": "endpoint_not_allowed",
            "unsupported content type": "unsupported_content_type",
            "source exceeds size limit": "size_limit",
            "expected text, got HTML": "unexpected_html",
            "empty or unexpectedly short source": "empty_or_short_content",
        }.get(str(exc), "invalid_response")
    return "network_or_io_error"


def fetch_document(source, hosts):
    url = safe_url(source["url"], hosts)
    request = Request(url, headers={"User-Agent": "AgentCompass/0.1 (public documentation monitor)",
                                    "Accept": "text/html,text/plain,text/markdown"})
    with build_opener(RestrictedRedirect(hosts)).open(request, timeout=20) as response:
        safe_url(response.geturl(), hosts)
        content_type = response.headers.get_content_type()
        require(content_type in {"text/html", "text/plain", "text/markdown", "application/markdown"},
                "unsupported content type")
        raw = response.read(MAX_BYTES + 1)
        require(len(raw) <= MAX_BYTES, "source exceeds size limit")
        require(source["format"] != "text" or content_type != "text/html",
                "expected text, got HTML")
        content_encoding_values = response.headers.get_all("Content-Encoding") or []
        content_encodings = [
            value.strip().lower()
            for field_value in content_encoding_values
            for value in field_value.split(",")
        ]
        require(
            len(content_encodings) <= 1
            and all(encoding in {"", "identity", "gzip"} for encoding in content_encodings),
            "unsupported content encoding",
        )
        content_encoding = content_encodings[0] if content_encodings else ""
        if content_encoding == "gzip":
            try:
                with gzip.GzipFile(fileobj=BytesIO(raw)) as compressed:
                    raw = compressed.read(MAX_BYTES + 1)
            except (OSError, EOFError, zlib.error) as exc:
                raise ValueError("invalid compressed response") from exc
            require(len(raw) <= MAX_BYTES, "source exceeds size limit")
        else:
            require(content_encoding in {"", "identity"}, "unsupported content encoding")
        text = raw.decode(response.headers.get_content_charset() or "utf-8", errors="strict")
        fmt = "html" if content_type == "text/html" else "text"
        return text, fmt, response.geturl()


def fetch(source, hosts):
    text, fmt, _ = fetch_document(source, hosts)
    content = normalize(text, fmt)
    return {**fingerprint(content), "topics": topic_signals(content)}


def monitor(sources, previous, fetcher=fetch):
    require(isinstance(previous, dict), "invalid monitor state")
    hosts = {urlsplit(s["url"]).hostname for s in sources.values()}
    state, events = {}, []
    for key, source in sources.items():
        old = previous.get(key, {})
        baseline = old.get("fingerprint") if old.get("url") == source["url"] else None
        monitoring = source.get("monitoring")
        if source_suspended(source):
            record = {
                "url": source["url"],
                "status": "suspended",
                "reason": monitoring["reason"],
                "fingerprint": baseline,
            }
            if old.get("status") != "suspended":
                events.append({
                    "id": key,
                    "event": "suspended",
                    "reason": monitoring["reason"],
                })
            state[key] = record
            continue
        try:
            new = fetcher(source, hosts)
            record = {"url": source["url"], "status": "ok", "fingerprint": new}
            if baseline is None:
                events.append({"id": key, "event": "baseline"})
            elif baseline["sha256"] != new["sha256"]:
                changed = sum((Counter(new["chunks"]) - Counter(baseline["chunks"])).values())
                events.append({"id": key, "event": "changed", "before": baseline["sha256"],
                               "after": new["sha256"], "line_delta": new["lines"] - baseline["lines"],
                               "new_chunks": changed,
                               "topic_changes": signal_changes(baseline.get("topics"), new.get("topics"))})
            if old.get("status") == "error":
                events.append({"id": key, "event": "recovered"})
            elif old.get("status") == "suspended":
                events.append({"id": key, "event": "resumed"})
        except (OSError, ValueError, UnicodeError, TimeoutError) as exc:
            # Record only exception class, never remote body, URL params or credentials.
            record = {"url": source["url"], "status": "error", "error": type(exc).__name__,
                      "fingerprint": baseline, "reason": error_reason(exc)}
            if (old.get("status") != "error" or old.get("error") != record["error"]
                    or old.get("reason") != record["reason"]):
                events.append({"id": key, "event": "fetch_error", "error": record["error"],
                               "reason": record["reason"]})
        state[key] = record
    for key in previous.keys() - sources.keys():
        events.append({"id": key, "event": "removed"})
    return state, events


def render(sources, targets, practices):
    out = ["# Best practices / ベストプラクティス", "",
           "Generated from registry/*.json. Provider guidance is not local benchmark evidence.",
           "公式資料に基づく整理。ローカル実測による裏付けは未実施。", ""]
    for key, target in targets.items():
        out += [f"## {target['name']} ({target['kind']})", ""]
        if "lifecycle" in target:
            lc = target["lifecycle"]
            out += [f"Lifecycle (owner-reviewed snapshot): {lc['status']} — {lc['checked']}; "
                    f"evidence: [{lc['source_id']}]({sources[lc['source_id']]['url']}). "
                    "Not a live availability guarantee.", ""]
        selected = [p for p in practices.values() if p["target"] == key]
        if not selected:
            out += ["No verified recommendation yet; source discovery only. / 推奨事項は未登録。", ""]
        for p in selected:
            links = ", ".join(f"[{sid}]({sources[sid]['url']})" for sid in p["evidence"])
            out += [f"### {p['id']} — {p['status']}", "", p["en"], "", p["ja"], "",
                    "Scope: " + p["scope"], "", "Evidence: " + links, "",
                    "Local evaluation: " + p["local_eval"], ""]
        monitored_links = ", ".join(
            f"[{sid}]({s['url']})" for sid, s in sources.items()
            if s["target"] == key and not source_suspended(s)
        )
        suspended_links = ", ".join(
            f"[{sid}]({s['url']}) — {s['monitoring']['reason']}"
            for sid, s in sources.items()
            if s["target"] == key and source_suspended(s)
        )
        out += ["Monitored sources: " + monitored_links, ""]
        if suspended_links:
            out += ["Suspended sources: " + suspended_links, ""]
    return "\n".join(out) + "\n"


def _monitor_issue_write_allowed(args, method, payload):
    from knowledge_pipeline import REPOSITORY

    endpoint = next(
        (argument for argument in args
         if isinstance(argument, str) and argument.startswith("repos/")),
        None,
    )
    issue_root = f"repos/{REPOSITORY}/issues"
    if not isinstance(payload, dict):
        return False
    if endpoint == issue_root and method == "POST":
        return set(payload) == {"title", "body"} \
            and payload.get("title") in {
                "Agent Compass — source monitor state",
                "Agent Compass — discovery state",
            } \
            and isinstance(payload.get("body"), str) and len(payload["body"]) < 60000
    if re.fullmatch(re.escape(issue_root) + r"/[1-9][0-9]*/comments", endpoint or "") \
            and method == "POST":
        return set(payload) == {"body"} and isinstance(payload.get("body"), str) \
            and len(payload["body"]) < 60000
    if re.fullmatch(re.escape(issue_root) + r"/[1-9][0-9]*", endpoint or "") \
            and method == "PATCH":
        return set(payload) == {"body"} and isinstance(payload.get("body"), str) \
            and len(payload["body"]) < 60000
    return False


def gh(*args, payload=None, merge_transition=None):
    def request():
        cmd = ["gh", "api", *args]
        if payload is not None:
            cmd += ["--input", "-"]
        proc = subprocess.run(
            cmd,
            input=None if payload is None else json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
            timeout=60,
        )
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    operation = os.environ.get("KNOWLEDGE_CONTROL_OPERATION")
    method = None
    for index, argument in enumerate(args):
        if argument == "--method" and index + 1 < len(args):
            method = str(args[index + 1]).upper()
            break
        if argument.startswith("--method="):
            method = argument.split("=", 1)[1].upper()
            break
    if method is None:
        method = "POST" if payload is not None else "GET"
    if args and args[0] == "graphql" and isinstance(payload, dict):
        query = payload.get("query")
        if isinstance(query, str) and query.lstrip().startswith("query"):
            method = "GET"
    if method in {"POST", "PATCH", "PUT", "DELETE"}:
        import knowledge_pipeline
        if merge_transition is not None \
                and operation not in knowledge_pipeline.LEGACY_OPERATIONS:
            # A claimed merge transition outside a fenced legacy operation is
            # not a recognized authority to advance the master ref.
            raise ValueError("legacy_control_denied")
        if operation in knowledge_pipeline.LEGACY_OPERATIONS:
            return knowledge_pipeline.guard_legacy_effect(
                operation, request, merge_transition=merge_transition,
            )
        if operation == "monitor":
            if not _monitor_issue_write_allowed(args, method, payload):
                raise ValueError("monitor_write_scope")
            return knowledge_pipeline.guard_monitor_effect(request)
        raise ValueError("legacy_control_denied")
    return request()


def issue_state(body):
    require(isinstance(body, str) and body.count(MARKER) == 1, "missing or ambiguous state")
    payload = body.split(MARKER, 1)[1].split("\n-->", 1)
    require(len(payload) == 2, "incomplete state")
    state = json.loads(payload[0])
    require(isinstance(state, dict), "invalid state")
    for key, record in state.items():
        require(ID.fullmatch(key) and record["status"] in {"ok", "error", "suspended"},
                "invalid state record")
        fp = record.get("fingerprint")
        if fp is not None:
            if "topics" in fp:
                from signals import validate_signals
                require(validate_signals(fp["topics"]), "invalid topic fingerprints")
            require(HASH.fullmatch(fp["sha256"]) and isinstance(fp["lines"], int)
                    and fp["lines"] > 0 and len(fp["chunks"]) <= 24
                    and all(HASH.fullmatch(h) for h in fp["chunks"]), "invalid fingerprint")
        else:
            require(record["status"] in {"error", "suspended"}, "missing baseline")
        if record["status"] == "suspended":
            require(isinstance(record.get("reason"), str) and record["reason"],
                    "missing suspension reason")
    return state


def summary(sources, state, events, practices=None):
    suspended = [(key, source) for key, source in sources.items()
                 if source_suspended(source)]
    monitored_count = len(sources) - len(suspended)
    lines = ["## Source monitor", "", "Changes require human interpretation; no practices were adopted.",
             "", f"Registered sources: {len(sources)}",
             f"Monitored sources: {monitored_count}",
             f"Successful sources: {sum(r['status'] == 'ok' for r in state.values())}",
             f"Suspended sources: {len(suspended)}",
             f"Fetch failures: {sum(r['status'] == 'error' for r in state.values())}", ""]
    if suspended:
        lines += ["Suspended:"]
        for key, source in suspended:
            lines.append(f"- {key}\n  Reason: {source['monitoring']['reason']}")
        lines.append("")
    if not events:
        lines.append("No new transitions (see outstanding failures below).")
    for event in events:
        key = event["id"]
        url = sources.get(key, {}).get("url")
        label = f"[{key}]({url})" if url else key
        line = f"- {label}: {event['event']}"
        if event["event"] == "changed":
            line += f" (line delta {event['line_delta']:+}, new chunks {event['new_chunks']})"
        if event["event"] == "fetch_error":
            line += " (" + event["error"] + ": " + event.get("reason", "unknown") + ")"
        lines.append(line)
        if event["event"] == "changed":
            lines.extend(proposal_lines(event, practices or {}, sources[key]))
    lines += ["", "Outstanding fetch failures: " +
              (", ".join(k for k, r in state.items() if r["status"] == "error") or "none")]
    return "\n".join(lines) + "\n"


def github_monitor(repo, sources, practices=None):
    require(re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII), "invalid repository")
    endpoint = f"repos/{repo}/issues"
    pages = gh("--paginate", "--slurp", endpoint + "?state=all&per_page=100")
    issues = [i for page in pages for i in page if "pull_request" not in i and
              i["title"] == ISSUE_TITLE and i["user"]["login"] == "github-actions[bot]"]
    require(len(issues) <= 1, "multiple monitor state issues")
    issue = issues[0] if issues else None
    previous = issue_state(issue["body"]) if issue else {}
    state, events = monitor(sources, previous)
    report = summary(sources, state, events, practices)
    print(report)
    # Do not write on an unchanged run. On failure, retain the previous valid fingerprint.
    if issue is None or state != previous:
        body = report + "\n" + MARKER + json.dumps(state, separators=(",", ":")) + "\n-->\n"
        require(len(body) < 60000, "state exceeds safe issue size")
        if issue is None:
            gh("--method", "POST", endpoint, payload={"title": ISSUE_TITLE, "body": body})
        else:
            number = issue["number"]
            gh("--method", "POST", f"{endpoint}/{number}/comments", payload={"body": report})
            gh("--method", "PATCH", f"{endpoint}/{number}", payload={"body": body})
    return 1 if any(r["status"] == "error" for r in state.values()) else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate")
    rend = sub.add_parser("render")
    rend.add_argument("--check", action="store_true")
    show = sub.add_parser("show")
    show.add_argument("--target", required=True)
    mon = sub.add_parser("monitor")
    mon.add_argument("--state", required=True, type=Path)
    mon.add_argument("--output", required=True, type=Path)
    gen = sub.add_parser("generate", help="generate an offline instruction draft")
    gen.add_argument("--harness", required=True)
    gen.add_argument("--model")
    gen.add_argument("--framework")
    gen.add_argument("--language", choices=("ja", "en"), default="ja")
    gen.add_argument("--output-dir", type=Path, help="new directory for draft, configuration and evidence")
    aud = sub.add_parser("audit", help="read-only lexical audit of an instruction file")
    aud.add_argument("path", type=Path)
    aud.add_argument("--harness", required=True)
    aud.add_argument("--model")
    aud.add_argument("--framework")
    aud.add_argument("--language", choices=("ja", "en"), default="ja")
    aud.add_argument("--format", choices=("markdown", "json"), default="markdown")
    aud.add_argument("--output", type=Path, help="new report file; no overwrite")
    github = sub.add_parser("github-monitor")
    github.add_argument("--repo", required=True)
    args = parser.parse_args(argv)
    sources, targets, practices = load_registry()
    if args.cmd == "validate":
        from discovery import load_indexes
        indexes = load_indexes(targets)
        from generator import load_generation
        load_generation(targets, practices)
        from auditor import load_rules
        load_rules(practices)
        import model_selection
        model_selection.load()
        print(f"{len(sources)} sources, {len(targets)} targets, {len(practices)} practices; "
              f"{len(indexes)} discovery indexes")
    elif args.cmd == "render":
        path = ROOT / "docs" / "BEST_PRACTICES.md"
        content = render(sources, targets, practices)
        if args.check:
            require(path.read_text(encoding="utf-8") == content, "generated documentation is stale")
        else:
            path.write_text(content, encoding="utf-8")
    elif args.cmd == "show":
        require(args.target in targets, "unknown target")
        selected = {k: p for k, p in practices.items() if p["target"] == args.target}
        print(render(sources, {args.target: targets[args.target]}, selected))
    elif args.cmd == "generate":
        from generator import generate, load_generation, write_bundle
        data = load_generation(targets, practices)
        documents = generate(sources, targets, practices, data, args.harness, args.model,
                             args.framework, args.language)
        if args.output_dir is None:
            print(documents["AGENTS.draft.md"], end="")
            print("Draft only; use --output-dir for separate configuration and evidence.", file=sys.stderr)
        else:
            write_bundle(args.output_dir, documents)
            print(f"Draft bundle created: {args.output_dir}")
    elif args.cmd == "audit":
        import auditor
        from generator import load_generation
        generation = load_generation(targets, practices)
        rules = auditor.load_rules(practices)
        text, input_hash, input_bytes = auditor.read_input(args.path)
        report = auditor.audit(text, input_hash, input_bytes, sources, targets, practices,
                               generation, rules, args.harness, args.model, args.framework)
        content = (json.dumps(report, ensure_ascii=False, indent=2) + "\n"
                   if args.format == "json" else auditor.render(report, args.language))
        if args.output is None:
            print(content, end="")
        else:
            auditor.write_report(args.output, content)
            print(f"Audit report created: {args.output}")
    elif args.cmd == "monitor":
        require(args.state.resolve() != args.output.resolve(), "state/output must differ")
        previous = read_json(args.state) if args.state.exists() else {}
        state, events = monitor(sources, previous)
        write_json(args.output, {"events": events, "state": state})
        write_json(args.state, state)
        print(summary(sources, state, events, practices))
        return 1 if any(r["status"] == "error" for r in state.values()) else 0
    elif args.cmd == "github-monitor":
        return github_monitor(args.repo, sources, practices)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Agent Compass failed: {type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(2)
