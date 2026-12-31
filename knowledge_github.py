"""GitHub REST adapters for the fenced knowledge pipeline.

Mutating methods are called only through ``knowledge_pipeline``'s fenced
endpoint wrappers. This module deliberately does not bootstrap missing state
refs, receipt issues, or activation configuration.
"""
from __future__ import annotations

import argparse
import base64
from copy import deepcopy
from datetime import UTC, date, datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import subprocess
import sys
import tempfile
import zipfile
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import compass
import knowledge_batch
import knowledge_domains
import knowledge_pipeline
import knowledge_runtime_budget
import knowledge_state
from knowledge_types import canonical, revision_digest, validate_candidate


REPOSITORY = knowledge_pipeline.REPOSITORY
_GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}\Z")
_STATE_PATH = re.compile(
    r"state/(?:meta\.json|(?:candidates|attempts|batches|extraction_work)/[0-9a-f]{64}\.json)\Z",
)
_STATE_DIRECTORIES = frozenset({
    "state", "state/candidates", "state/attempts", "state/batches",
    "state/extraction_work",
})
_RECEIPT_MARKER = "<!-- agent-compass-knowledge-receipt-v1\n"
_BOT_LOGIN = "github-actions[bot]"
_BOT_ID = 41898282
_GITHUB_APP_ID = 15368
_GITHUB_APP_SLUG = "github-actions"
_HANDOFF_MAX_BYTES = 32 * 1024 * 1024
_HANDOFF_MAX_CANDIDATES = 100
_POLICY_PATHS = (
    ".github/workflows/knowledge-pipeline.yml",
    "knowledge_github.py",
    "knowledge_pipeline.py",
    "knowledge_state.py",
    "knowledge_batch.py",
    "knowledge_curator.py",
    "knowledge_domains.py",
    "knowledge_policy.py",
    "knowledge_types.py",
    "knowledge_extractor.py",
    "knowledge_applicability.py",
    "maintenance.py",
    "advisory.py",
    "compass.py",
    "model_selection.py",
    "registry/knowledge-policy.json",
    "registry/maintenance.json",
    "registry/knowledge-control.json",
)
_ADAPTER_ERROR_CODES = (
    (subprocess.CalledProcessError, "SUBPROCESS_ERROR"),
    (OSError, "IO_ERROR"),
    (ValueError, "VALUE_ERROR"),
    (KeyError, "KEY_ERROR"),
    (TypeError, "TYPE_ERROR"),
)


def _adapter_error_code(exc):
    """Map an exception to a fixed code without exposing its message or data."""
    if type(exc) is ValueError and str(exc) in _HANDOFF_BINDING_ERRORS | {
        "handoff_file", "handoff_size", "handoff_unavailable", "handoff_shape",
        "handoff_identity", "handoff_candidates", "handoff_write_failed",
    }:
        return str(exc).upper()
    if isinstance(exc, GitHubAPIError):
        return "GITHUB_API_ERROR"
    for kind, code in _ADAPTER_ERROR_CODES:
        if isinstance(exc, kind):
            return code
    return "UNEXPECTED_ERROR"


class GitHubAPIError(RuntimeError):
    def __init__(self, status=None, *, rate_limit_remaining=None, rate_limit_reset=None,
                 retry_after=None, rate_limited=False):
        super().__init__("github_api_unavailable")
        self.status = status
        self.rate_limit_remaining = rate_limit_remaining
        self.rate_limit_reset = rate_limit_reset
        self.retry_after = retry_after
        self.rate_limited = rate_limited

    def diagnostic(self):
        # Never include response bodies, request paths, headers or exception text.
        result = {}
        if type(self.status) is int and 100 <= self.status <= 599:
            result["http_status"] = self.status
        for field in ("rate_limit_remaining", "rate_limit_reset", "retry_after"):
            value = getattr(self, field)
            if type(value) is int and 0 <= value <= 2**63 - 1:
                result[field] = value
        if self.rate_limited is True:
            result["rate_limited"] = True
        return result


def _split_github_api_headers(output):
    """Split gh api --include output; trust only bounded numeric diagnostics."""
    match = re.match(r"HTTP/[^\s]+ ([0-9]{3})[^\r\n]*\r?\n", output or "")
    if not match:
        return None, {}, output
    parts = re.split(r"\r?\n\r?\n", output, maxsplit=1)
    if len(parts) != 2:
        return int(match.group(1)), {}, ""
    values = {}
    names = {
        "x-ratelimit-remaining": "rate_limit_remaining",
        "x-ratelimit-reset": "rate_limit_reset",
        "retry-after": "retry_after",
    }
    for line in parts[0].splitlines()[1:]:
        key, sep, value = line.partition(":")
        value = value.strip()
        if sep and key.lower() in names and re.fullmatch(r"[0-9]{1,18}", value):
            values[names[key.lower()]] = int(value)
    return int(match.group(1)), values, parts[1]


def _binary_quota_headers(headers):
    """Extract only the same bounded numeric headers as the REST adapter."""
    values = {}
    for header, key in (
        ("X-RateLimit-Remaining", "rate_limit_remaining"),
        ("X-RateLimit-Reset", "rate_limit_reset"),
        ("Retry-After", "retry_after"),
    ):
        value = headers.get(header, "") if headers is not None else ""
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value.strip()):
            values[key] = int(value)
    return values


class _SingleHttpsRedirect(HTTPRedirectHandler):
    """Follow one signed-log redirect without forwarding the repository token."""

    def __init__(self, observe_headers=None):
        super().__init__()
        self.redirect_count = 0
        self._observe_headers = observe_headers

    def observe_initial_response(self, headers):
        # A storage response is not a response to the GitHub API request.
        if self.redirect_count == 0 and self._observe_headers is not None:
            self._observe_headers(_binary_quota_headers(headers))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.redirect_count == 0 and urlsplit(req.full_url).hostname == "api.github.com" \
                and urlsplit(req.full_url).scheme == "https":
            self.observe_initial_response(headers)
        parsed = urlsplit(newurl)
        self.redirect_count += 1
        if self.redirect_count != 1 or parsed.scheme != "https" \
                or not parsed.hostname or parsed.username is not None \
                or parsed.password is not None:
            raise GitHubAPIError()
        return Request(
            newurl,
            headers={"User-Agent": "AgentCompass/0.1", "Accept": "text/plain"},
            method="GET",
        )


def _positive_env_int(env, key):
    value = env.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", value):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _strict_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("github_json_duplicate_key")
        value[key] = item
    return value


def _candidate_handoff_path(env, root):
    runner_temp = env.get("RUNNER_TEMP")
    run_id = _positive_env_int(env, "GITHUB_RUN_ID")
    run_attempt = _positive_env_int(env, "GITHUB_RUN_ATTEMPT")
    if not isinstance(runner_temp, str) or not Path(runner_temp).is_absolute() \
            or run_id is None or run_attempt is None:
        raise ValueError("handoff_unavailable")
    try:
        temporary = Path(runner_temp).resolve(strict=True)
        project = Path(root).resolve(strict=True)
        temporary.relative_to(project)
    except ValueError:
        pass
    except OSError:
        raise ValueError("handoff_unavailable") from None
    else:
        raise ValueError("handoff_path_in_checkout")
    if not temporary.is_dir():
        raise ValueError("handoff_unavailable")
    return temporary / f"agent-compass-knowledge-{run_id}-{run_attempt}.json"


def _normalize_handoff_groups(candidate_groups, contexts):
    groups = []
    seen = set()
    if candidate_groups is None:
        groups = [(candidate_id,) for candidate_id in sorted(contexts)]
    else:
        for group in candidate_groups:
            if not isinstance(group, (list, tuple)) or not group \
                    or any(not isinstance(ident, str) for ident in group) \
                    or not all(ident in contexts for ident in group) \
                    or len(set(group)) != len(group) \
                    or seen.intersection(group):
                continue
            groups.append(tuple(group))
            seen.update(group)

    return groups


def _fit_groups(fitted, contexts, groups):
    for group in groups:
        if not all(candidate_id in contexts for candidate_id in group) \
                or len(fitted["candidate_contexts"]) + len(group) \
                > _HANDOFF_MAX_CANDIDATES:
            continue
        fitted["candidate_contexts"].update({
            candidate_id: contexts[candidate_id] for candidate_id in group
        })
        try:
            size = len(canonical(fitted, max_text_chars=compass.MAX_BYTES)) + 1
        except (TypeError, ValueError, UnicodeError):
            size = _HANDOFF_MAX_BYTES + 1
        if size > _HANDOFF_MAX_BYTES:
            for candidate_id in group:
                fitted["candidate_contexts"].pop(candidate_id, None)

    return fitted


def _expand_optional_snapshots(fitted, expansion_snapshots):
    # Keep the optional pool out of the serialized envelope. Only selected
    # complete snapshots enter the existing map, without changing the schema.
    remaining = _HANDOFF_MAX_BYTES - (
        len(canonical(fitted, max_text_chars=compass.MAX_BYTES)) + 1
    )
    for candidate_id, binding in sorted(fitted["candidate_contexts"].items()):
        optional = (expansion_snapshots or {}).get(candidate_id, {})
        if not optional:
            continue
        snapshots = dict(binding["source_snapshots"])
        fitted["candidate_contexts"][candidate_id] = {
            **binding, "source_snapshots": snapshots,
        }
        for source_id in sorted(optional):
            if len(snapshots) >= 32:
                break
            if source_id in snapshots:
                continue
            snapshot = optional[source_id]
            # Compact canonical JSON: a new map entry adds its encoded key,
            # value and, for a nonempty map, one comma. No document is trimmed.
            try:
                cost = len(canonical(
                    {source_id: snapshot}, max_text_chars=compass.MAX_BYTES,
                )) - 2 + bool(snapshots)
            except (TypeError, ValueError, UnicodeError):
                continue
            if cost > remaining:
                continue
            snapshots[source_id] = snapshot
            remaining -= cost

    return fitted


def _fit_handoff_payload(
    payload, expansion_snapshots=None, *, candidate_groups=None,
):
    """Fit every mandatory binding before spending capacity on optional evidence."""
    contexts = payload["candidate_contexts"]
    fitted = {**payload, "candidate_contexts": {}}
    if len(canonical(fitted, max_text_chars=compass.MAX_BYTES)) + 1 > _HANDOFF_MAX_BYTES:
        raise ValueError("handoff_size")
    groups = _normalize_handoff_groups(candidate_groups, contexts)
    _fit_groups(fitted, contexts, groups)
    _expand_optional_snapshots(fitted, expansion_snapshots)

    return fitted


def _collect_resume_priorities(resume_candidates):
    valid_by_id = {}
    priority_by_id = {}
    for entry in resume_candidates if isinstance(resume_candidates, (list, tuple)) else ():
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            continue
        priority, candidate = entry
        if type(priority) is not int or priority not in {0, 1, 2}:
            continue
        try:
            checked = validate_candidate(candidate)
        except (KeyError, TypeError, ValueError):
            continue
        ident = checked.get("candidate_id")
        if isinstance(ident, str):
            valid_by_id[ident] = checked
            priority_by_id[ident] = min(priority, priority_by_id.get(ident, priority))

    return valid_by_id, priority_by_id


def _rotate_groups(grouped, today):
    classes = sorted(grouped)
    if not classes:
        return []
    for priority in classes:
        grouped[priority].sort(key=lambda row: row[0])
    if today is None:
        return [
            group for priority in classes for group in grouped[priority]
        ]

    day = date.fromisoformat(today).toordinal()
    phase = day % len(classes)
    rotation = day // len(classes)
    class_order = []
    for offset in range(len(classes)):
        priority = classes[(phase + offset) % len(classes)]
        rows = grouped[priority]
        start = rotation % len(rows)
        class_order.extend(rows[start:] + rows[:start])
    return class_order


def _write_candidate_handoff(path, payload):
    data = canonical(payload, max_text_chars=compass.MAX_BYTES) + b"\n"
    if len(data) > _HANDOFF_MAX_BYTES or not path.parent.is_dir():
        raise ValueError("handoff_size")
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".agent-compass-knowledge-",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    except OSError:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except OSError:
                pass
        raise ValueError("handoff_write_failed") from None


_HANDOFF_BINDING_ERRORS = frozenset({
    "handoff_candidate_identity", "handoff_candidate_evidence",
    "handoff_candidate_snapshots", "handoff_candidate_snapshot",
    "handoff_candidate_source_context", "handoff_candidate_locator",
    "handoff_candidate_excerpt",
})


def _handoff_binding_error(exc):
    message = str(exc)
    if type(exc) is ValueError and message in _HANDOFF_BINDING_ERRORS:
        return message
    return "handoff_candidate_invalid"


def _validate_handoff_binding(candidate_id, binding, context):
    if not isinstance(candidate_id, str) \
            or knowledge_state.SHA256_RE.fullmatch(candidate_id) is None \
            or not isinstance(binding, dict):
        raise ValueError("handoff_candidate_identity")
    if any(binding.get(key) != value for key, value in {
        "context_digest": context["context_digest"],
        "policy_identity": context["policy_identity"],
        "master_sha": context["master_sha"],
        "workflow_blob_sha": context["workflow_blob_sha"],
        "control_epoch": context["control_epoch"],
    }.items()):
        raise ValueError("handoff_candidate_identity")
    evidence = binding.get("verified_evidence")
    if not isinstance(evidence, list) or not evidence or len(evidence) > 32 \
            or binding.get("evidence_digest") != hashlib.sha256(
                canonical(evidence),
            ).hexdigest():
        raise ValueError("handoff_candidate_evidence")
    snapshots = binding.get("source_snapshots", {})
    registrations = binding.get("registration_snapshots", {})
    for name, values in (
        ("source_snapshots", snapshots),
        ("registration_snapshots", registrations),
    ):
        if not isinstance(values, dict) or len(values) > 32:
            raise ValueError("handoff_candidate_snapshots")
        for snapshot in values.values():
            if not isinstance(snapshot, dict) \
                    or snapshot.get("complete") is not True \
                    or not isinstance(snapshot.get("final_url"), str) \
                    or not isinstance(snapshot.get("normalized_content"), str) \
                    or compass.digest(snapshot["normalized_content"]) \
                    != snapshot.get("sha256"):
                raise ValueError("handoff_candidate_snapshot")
    source_context = binding.get("source_context")
    if not isinstance(source_context, list) or len(source_context) > 32 \
            or len(canonical(source_context)) > 10_000 \
            or len(source_context) != len(evidence):
        raise ValueError("handoff_candidate_source_context")
    for item, source_row in zip(evidence, source_context):
        if not isinstance(item, dict) \
                or set(item) != {"source_id", "source_sha256", "locator"} \
                or not isinstance(item.get("source_id"), str) \
                or not isinstance(source_row, dict) \
                or source_row.get("source_id") != item.get("source_id") \
                or source_row.get("source_sha256") != item.get("source_sha256") \
                or source_row.get("complete") is not True:
            raise ValueError("handoff_candidate_source_context")
        snapshot = snapshots.get(item["source_id"])
        locator = item.get("locator")
        if not isinstance(snapshot, dict) or not isinstance(locator, dict) \
                or snapshot.get("sha256") != item["source_sha256"]:
            raise ValueError("handoff_candidate_evidence")
        content = snapshot.get("normalized_content")
        start, end = locator.get("start"), locator.get("end")
        if locator.get("unit") != "unicode-codepoint" \
                or type(start) is not int or type(end) is not int \
                or start < 0 or end <= start or end > len(content):
            raise ValueError("handoff_candidate_locator")
        excerpt = content[start:end]
        if compass.digest(excerpt) != locator.get("excerpt_sha256") \
                or source_row.get("url") != snapshot.get("final_url") \
                or source_row.get("excerpt") != excerpt[:2000]:
            raise ValueError("handoff_candidate_excerpt")


def _allowed_evidence_sources(checked, sources, indexes, snapshots):
    allowed = {}
    for source_id, source in sources.items():
        if not isinstance(source, dict) or source.get("id") != source_id \
                or source.get("target") not in {checked["target"], "common"}:
            continue
        allowed[source_id] = {
            "url": source.get("url"),
            "publisher": source.get("publisher"),
        }
    for index_id, index in indexes.items():
        if not isinstance(index, dict) or index.get("id") != index_id \
                or index.get("target") != checked["target"]:
            continue
        allowed[index_id] = {
            "url": index.get("url"),
            "publisher": index.get("publisher"),
        }
    proposed = checked.get("proposed", {})
    proposed_source_id = proposed.get("source_id")
    proposed_url = proposed.get("source_url")
    proposed_index = indexes.get(proposed.get("index")) \
        if isinstance(indexes, dict) else None
    if isinstance(proposed_source_id, str) and isinstance(proposed_url, str) \
            and isinstance(proposed_index, dict):
        try:
            import discovery
            parsed_url = urlsplit(proposed_url)
            index_url = urlsplit(proposed_index["url"])
            in_scope = (
                discovery.candidate_url(
                    proposed_url, proposed_index["url"], proposed_index,
                ) == proposed_url
                and parsed_url.hostname == index_url.hostname
            )
        except (KeyError, TypeError, ValueError):
            in_scope = False
        snapshot = snapshots.get(proposed_source_id)
        if in_scope and isinstance(snapshot, dict) \
                and snapshot.get("final_url") == proposed_url:
            allowed[proposed_source_id] = {
                "url": proposed_url,
                "publisher": proposed_index.get("publisher"),
            }

    return allowed


def _expansion_snapshots(candidate, binding, maintenance_snapshots):
    """Select only already observed, in-scope, intact optional documents."""
    sources = binding.get("sources")
    indexes = binding.get("discovery_indexes", {})
    snapshots = binding.get("source_snapshots")
    if not all(isinstance(value, dict) for value in (
        sources, indexes, snapshots, maintenance_snapshots,
    )):
        return {}
    # Prefer the candidate's own observation when both maps contain a source.
    # Required evidence is retained separately, without replacing its snapshot.
    observed = {**maintenance_snapshots, **snapshots}
    allowed = _allowed_evidence_sources(candidate, sources, indexes, observed)
    existing = {item["source_id"] for item in candidate["evidence"]}
    optional = {}
    for source_id in sorted(allowed):
        if source_id in existing:
            continue
        source = allowed[source_id]
        snapshot = observed.get(source_id)
        if (
            not isinstance(source.get("publisher"), str)
            or not source["publisher"].strip()
            or not isinstance(source.get("url"), str)
            or not isinstance(snapshot, dict)
            or snapshot.get("complete") is not True
            or snapshot.get("final_url") != source["url"]
        ):
            continue
        content = snapshot.get("normalized_content")
        if not isinstance(content, str) or not content:
            continue
        try:
            if compass.digest(content) != snapshot.get("sha256"):
                continue
            canonical(snapshot, max_text_chars=compass.MAX_BYTES)
        except (TypeError, ValueError, UnicodeError):
            continue
        optional[source_id] = snapshot
    return optional


def _scope_handoff_binding(candidate, binding):
    """Retain exact evidence snapshots and the registration materialization URL."""
    evidence_ids = {item["source_id"] for item in candidate["evidence"]}
    snapshots = binding.get("source_snapshots", {})
    registrations = binding.get("registration_snapshots", {})
    if not isinstance(snapshots, dict) or not isinstance(registrations, dict):
        raise ValueError("handoff_candidate_snapshots")
    scoped = {**binding, "source_snapshots": {
        key: value for key, value in snapshots.items() if key in evidence_ids
    }}
    if "registration_snapshots" in binding:
        urls = set()
        if candidate["type"] in {
            "SOURCE_REGISTER", "MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE",
        }:
            url = candidate["proposed"].get("source_url")
            if isinstance(url, str):
                urls.add(url)
        scoped["registration_snapshots"] = {
            key: value for key, value in registrations.items() if key in urls
        }
    return deepcopy(scoped)


def _read_candidate_handoff(path, context, runtime):
    required = {
        "schema_version", "repository", "run_id", "run_attempt",
        "master_sha", "workflow_blob_sha", "control_epoch",
        "context_digest", "policy_identity", "candidate_contexts",
    }
    try:
        if path.is_symlink() or not path.is_file() \
                or path.stat().st_size > _HANDOFF_MAX_BYTES:
            raise ValueError("handoff_file")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(_HANDOFF_MAX_BYTES + 1)
        if len(raw) > _HANDOFF_MAX_BYTES:
            raise ValueError("handoff_size")
        payload = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_strict_object,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise ValueError("handoff_unavailable") from None
    if not isinstance(payload, dict) or set(payload) != required \
            or type(payload.get("schema_version")) is not int \
            or payload["schema_version"] != 1 \
            or raw != canonical(payload, max_text_chars=compass.MAX_BYTES) + b"\n":
        raise ValueError("handoff_shape")
    expected = {
        "repository": REPOSITORY,
        "run_id": runtime.get("run_id"),
        "run_attempt": runtime.get("run_attempt"),
        "master_sha": context.get("master_sha"),
        "workflow_blob_sha": context.get("workflow_blob_sha"),
        "control_epoch": context.get("control_epoch"),
        "context_digest": context.get("context_digest"),
        "policy_identity": context.get("policy_identity"),
    }
    if any(payload.get(key) != value for key, value in expected.items()):
        raise ValueError("handoff_identity")
    contexts = payload.get("candidate_contexts")
    if not isinstance(contexts, dict) \
            or len(contexts) > _HANDOFF_MAX_CANDIDATES:
        raise ValueError("handoff_candidates")
    for candidate_id, binding in contexts.items():
        _validate_handoff_binding(candidate_id, binding, context)
    return contexts


def build_providers(endpoint, *, env=None):
    """Wire the existing typed pipeline contracts to trusted local adapters."""
    import discovery
    import knowledge_curator
    import knowledge_domains

    environment = dict(endpoint.env if env is None else env)
    curator_provider = knowledge_curator.CuratorProvider.from_environment(
        environment,
        environment.get("GITHUB_EVENT_NAME"),
        endpoint,
    )
    extractor = None
    extractor_disabled_reason = "configuration_unavailable"
    gemini_key = environment.get("GEMINI_API_KEY", "")
    if environment.get("GITHUB_EVENT_NAME") in {"pull_request", "pull_request_target"}:
        extractor_disabled_reason = "pr_event"
    elif environment.get("GEMINI_FREE_TIER_CONFIRMED") != "true":
        extractor_disabled_reason = "free_tier_unconfirmed"
    elif (not isinstance(gemini_key, str) or not 0 < len(gemini_key) <= 512
          or "\n" in gemini_key or "\r" in gemini_key):
        extractor_disabled_reason = "credential_unavailable"
    if environment.get("GEMINI_FREE_TIER_CONFIRMED") == "true" \
            and environment.get("GITHUB_EVENT_NAME") not in {"pull_request", "pull_request_target"} \
            and isinstance(gemini_key, str) and 0 < len(gemini_key) <= 512 \
            and "\n" not in gemini_key and "\r" not in gemini_key:
        try:
            import maintenance
            import knowledge_extractor
            extractor_config = maintenance.config(environment)

            def extractor(source, content, context, store, control_endpoint, runtime, epoch, now, clock):
                return knowledge_extractor.extract_observation(
                    store, control_endpoint, runtime, epoch, source, content,
                    context["targets"], context["practices"], context["registry_sha256"],
                    gemini_key, True, extractor_config, now, clock=clock,
                )
        except (TypeError, ValueError):
            extractor = None

    def discover_candidates(snapshot, today, *, resume_candidates=()):
        if not isinstance(snapshot, dict) \
                or not isinstance(snapshot.get("context"), dict):
            return []
        context = snapshot["context"]
        targets = context.get("targets")
        sources = context.get("sources")
        practices = context.get("practices")
        if not all(isinstance(value, dict) for value in (targets, sources, practices)):
            return []
        indexes = discovery.load_indexes(targets, root=endpoint.root)
        known_urls = {
            row["url"].rstrip("/")
            for row in list(sources.values()) + list(indexes.values())
            if isinstance(row, dict) and isinstance(row.get("url"), str)
        }
        observations = []
        observed_candidates = {}
        source_snapshots = deepcopy(context.get("source_snapshots", {}))
        registration_snapshots = deepcopy(context.get("registration_snapshots", {}))
        if not isinstance(source_snapshots, dict):
            source_snapshots = {}
        if not isinstance(registration_snapshots, dict):
            registration_snapshots = {}
        resume_by_id = {}
        resume_priorities = []
        for entry in resume_candidates if isinstance(
            resume_candidates, (list, tuple),
        ) else ():
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                continue
            priority, saved_candidate = entry
            if type(priority) is not int or priority not in {0, 1, 2}:
                continue
            try:
                checked = validate_candidate(saved_candidate)
            except (KeyError, TypeError, ValueError):
                continue
            if checked.get("type") not in {
                "SOURCE_REGISTER", "MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE",
            } or checked.get("state") not in {
                "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE",
                "CURATED", "READY",
            }:
                continue
            ident = checked.get("candidate_id")
            if not isinstance(ident, str) or ident in resume_by_id:
                continue
            saved_copy = deepcopy(checked)
            resume_by_id[ident] = saved_copy
            resume_priorities.append((priority, saved_copy))
        for index_id, index in sorted(indexes.items()):
            host = urlsplit(index["url"]).hostname
            try:
                raw, fmt, final_url = endpoint._source_fetcher(index, {host})
                if final_url != index["url"]:
                    continue
                content = compass.normalize(raw, fmt)
                all_pairs = discovery.extract(raw, fmt, index["url"], index, set())
                pairs = {
                    ident: pair for ident, pair in all_pairs.items()
                    if not (
                        pair[0] == "link"
                        and pair[1].rstrip("/") in known_urls
                    )
                }
                normalized_pairs = sorted(
                    set(pairs.values()), key=lambda pair: (pair[0], pair[1]),
                )
                normalized_all_pairs = sorted(
                    set(all_pairs.values()), key=lambda pair: (pair[0], pair[1]),
                )
                source_hash = compass.digest(content)
            except Exception:
                continue
            checked_at = datetime.now(timezone.utc).replace(
                microsecond=0,
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            snapshot_value = {
                "final_url": index["url"],
                "normalized_content": content,
                "complete": True,
                "sha256": source_hash,
            }
            source_snapshots[index_id] = snapshot_value
            registration_snapshots[index["url"]] = snapshot_value
            observations.append({
                "id": index_id,
                "normalized_content": content,
                "complete": True,
                "final_url": index["url"],
                "sha256": source_hash,
                "checked_at": checked_at,
                "candidates": normalized_pairs,
            })
            observed_candidates[index_id] = {
                discovery.identity(kind, value): [kind, value]
                for kind, value in normalized_all_pairs
            }

        context["discovery_indexes"] = deepcopy(indexes)
        context["observed_candidates"] = observed_candidates
        candidate_contexts = context.get("candidate_contexts")
        if not isinstance(candidate_contexts, dict):
            candidate_contexts = {}
            context["candidate_contexts"] = candidate_contexts
        for entry in resume_candidates if isinstance(
            resume_candidates, (list, tuple),
        ) else ():
            saved_candidate = entry[1] if isinstance(entry, (list, tuple)) \
                and len(entry) == 2 else None
            ident = saved_candidate.get("candidate_id") \
                if isinstance(saved_candidate, dict) else None
            if isinstance(ident, str):
                candidate_contexts.pop(ident, None)
        canonical_registry = {
            "sources": sources,
            "targets": targets,
            "practices": practices,
        }
        try:
            candidates = knowledge_domains.discover_candidates(
                indexes, observations, canonical_registry,
            )
        except (KeyError, TypeError, ValueError):
            return []

        selected = []
        page_fetches = 0
        page_bytes = 0
        failed_link_urls = set()
        admitted_candidate_ids = set()
        candidates_by_id = {
            candidate["candidate_id"]: candidate
            for candidate in candidates if isinstance(candidate, dict)
            and isinstance(candidate.get("candidate_id"), str)
        }
        candidates_by_id.update({
            ident: candidate for ident, candidate in resume_by_id.items()
        })
        selected_candidates = endpoint._select_dependency_closed_candidates(
            list(candidates_by_id.values()),
            knowledge_batch.MAX_BATCH_CANDIDATES,
            today=today,
            resume_candidates=resume_priorities,
        )
        selected_by_id = {
            candidate["candidate_id"]: candidate
            for candidate in selected_candidates
            if isinstance(candidate, dict)
            and isinstance(candidate.get("candidate_id"), str)
        }
        group_members = {}
        selected_positions = {
            ident: position for position, ident in enumerate(selected_by_id)
        }
        try:
            components = knowledge_domains.dependency_groups(
                selected_candidates, {},
            )
        except (TypeError, ValueError):
            return []
        for component in components:
            try:
                ordered_component = knowledge_domains._ordered_group(component)
            except (TypeError, ValueError):
                continue
            member_ids = {
                candidate["candidate_id"] for candidate in ordered_component
                if isinstance(candidate, dict)
                and isinstance(candidate.get("candidate_id"), str)
            }
            if member_ids:
                group_members[tuple(sorted(member_ids))] = member_ids
        ordered_group_ids = sorted(
            group_members,
            key=lambda group: min(selected_positions.get(ident, 0) for ident in group),
        )
        endpoint._discovery_group_order = tuple(ordered_group_ids)
        restored_ids = set()
        verified_bindings = {}
        selected_candidate_ids = set(selected_by_id)
        for ident in selected_candidate_ids:
            candidate_contexts.pop(ident, None)
        for candidate in selected_candidates:
            try:
                candidate = validate_candidate(candidate)
            except (KeyError, TypeError, ValueError):
                continue
            ident = candidate["candidate_id"]
            saved_candidate = resume_by_id.get(ident)
            is_saved = saved_candidate is not None
            if not is_saved:
                candidate = deepcopy(candidate)
            prior_bound_ids = admitted_candidate_ids | restored_ids
            if not set(candidate["dependencies"]) <= prior_bound_ids:
                continue
            proposed = candidate.get("proposed", {})
            index = indexes.get(proposed.get("index"))
            source_url = proposed.get("source_url")
            if not isinstance(index, dict) or not isinstance(source_url, str):
                continue
            target_id = proposed.get("target_id")
            registration_type = candidate.get("type")
            candidate_value = proposed.get("candidate_value")
            target_row = targets.get(target_id)
            if registration_type == "SOURCE_REGISTER":
                if not isinstance(target_row, dict) \
                        or target_row.get("id") != target_id \
                        or target_id != index.get("target") \
                        or candidate.get("target") != index.get("target") \
                        or proposed.get("target_name") != target_row.get("name"):
                    continue
            elif registration_type == "MODEL_REGISTER":
                if target_row is not None \
                        or not isinstance(candidate_value, str) \
                        or compass.ID.fullmatch(candidate_value) is None \
                        or target_id != candidate_value \
                        or candidate.get("target") != index.get("target") \
                        or proposed.get("target_name") != candidate_value \
                        or not any(
                            candidate_value.startswith(prefix)
                            for prefix in index.get("model_prefixes", [])
                        ):
                    continue
            elif registration_type == "MODEL_LIFECYCLE_UPDATE":
                if not isinstance(target_row, dict) \
                        or target_row.get("id") != target_id \
                        or target_row.get("kind") != "model" \
                        or target_id != candidate_value \
                        or candidate.get("target") != candidate_value \
                        or proposed.get("target_name") != target_row.get("name"):
                    continue
            if registration_type in {
                "SOURCE_REGISTER", "MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE",
            }:
                pair = (proposed.get("candidate_kind"), proposed.get("candidate_value"))
                if not all(isinstance(value, str) for value in pair):
                    continue
                expected_kind = (
                    "link" if candidate["type"] == "SOURCE_REGISTER"
                    else "model-mention"
                )
                if pair[0] != expected_kind:
                    continue
                if observed_candidates.get(index.get("id"), {}).get(
                    discovery.identity(*pair),
                ) != list(pair):
                    continue
                if expected_kind == "model-mention":
                    index_snapshot = source_snapshots.get(index.get("id"))
                    index_text = index_snapshot.get("normalized_content") \
                        if isinstance(index_snapshot, dict) else None
                    if not any(
                        pair[1].startswith(prefix)
                        for prefix in index.get("model_prefixes", [])
                    ) or not isinstance(index_text, str) \
                            or not knowledge_domains.registration.literal_model(
                                index_text, pair[1],
                            ):
                        continue
                if source_url != index.get("url") \
                        and observed_candidates.get(index.get("id"), {}).get(
                            discovery.identity("link", source_url),
                        ) != ["link", source_url]:
                    continue
            if source_url != index["url"] and (
                discovery.candidate_url(source_url, index["url"], index) != source_url
                or urlsplit(source_url).hostname
                != urlsplit(index["url"]).hostname
            ):
                continue
            proposed_source_id = proposed.get("source_id")
            if isinstance(proposed_source_id, str) \
                    and proposed_source_id != candidate.get("source_id"):
                registered_source = sources.get(proposed_source_id)
                if isinstance(registered_source, dict) \
                        and (
                            registered_source.get("id") != proposed_source_id
                            or registered_source.get("url") != source_url
                            or registered_source.get("target") != target_id
                        ):
                    continue
                if any(
                    isinstance(row, dict)
                    and isinstance(row.get("url"), str)
                    and row.get("url", "").rstrip("/") == source_url.rstrip("/")
                    and (
                        row.get("id") != proposed_source_id
                        or row.get("target") != target_id
                    )
                    for row in sources.values()
                ):
                    continue
            if source_url != index["url"] \
                    and source_url not in registration_snapshots:
                if page_fetches >= 10 or page_bytes >= 32 * 1024 * 1024 \
                        or source_url in failed_link_urls:
                    continue
                page_host = urlsplit(source_url).hostname
                page_fetches += 1
                try:
                    raw, fmt, final_url = endpoint._source_fetcher(
                        {"url": source_url, "format": index["format"]},
                        {page_host},
                    )
                    raw_size = (
                        len(raw.encode("utf-8")) if isinstance(raw, str)
                        else len(raw) if isinstance(raw, bytes)
                        else None
                    )
                    if raw_size is None:
                        failed_link_urls.add(source_url)
                        continue
                    page_bytes += raw_size
                    if page_bytes > 32 * 1024 * 1024:
                        failed_link_urls.add(source_url)
                        continue
                    if final_url != source_url:
                        failed_link_urls.add(source_url)
                        continue
                    linked_content = compass.normalize(raw, fmt)
                except Exception:
                    failed_link_urls.add(source_url)
                    continue
                registration_snapshots[source_url] = {
                    "final_url": source_url,
                    "normalized_content": linked_content,
                    "complete": True,
                    "sha256": compass.digest(linked_content),
                }
            index_snapshot = source_snapshots.get(index["id"])
            if not isinstance(index_snapshot, dict):
                continue
            linked_snapshot = registration_snapshots.get(source_url)
            if not isinstance(linked_snapshot, dict):
                continue
            if isinstance(proposed_source_id, str) \
                    and proposed_source_id != candidate.get("source_id"):
                content = linked_snapshot.get("normalized_content")
                if not isinstance(content, str) or len(content) < 8:
                    continue
                if not is_saved:
                    end = min(len(content), 1500)
                    additional_evidence = {
                        "source_id": proposed_source_id,
                        "source_sha256": linked_snapshot["sha256"],
                        "locator": {
                            "unit": "unicode-codepoint",
                            "start": 0,
                            "end": end,
                            "excerpt_sha256": compass.digest(content[:end]),
                        },
                    }
                    if not any(
                        item.get("source_id") == proposed_source_id
                        for item in candidate["evidence"]
                        if isinstance(item, dict)
                    ):
                        candidate = deepcopy(candidate)
                        candidate["evidence"].append(additional_evidence)
                    try:
                        candidate = validate_candidate(candidate)
                    except (KeyError, TypeError, ValueError):
                        continue
                source_snapshots[proposed_source_id] = linked_snapshot

            evidence = deepcopy(candidate["evidence"])
            source_context = []
            context_chars = 0
            evidence_context_valid = True
            for item in evidence:
                evidence_source_id = item.get("source_id")
                evidence_snapshot = source_snapshots.get(evidence_source_id)
                if not isinstance(evidence_snapshot, dict) \
                        and evidence_source_id == index["id"]:
                    evidence_snapshot = index_snapshot
                if not isinstance(evidence_snapshot, dict):
                    evidence_context_valid = False
                    break
                content = evidence_snapshot.get("normalized_content")
                locator = item.get("locator")
                if not isinstance(content, str) or not isinstance(locator, dict) \
                        or evidence_snapshot.get("complete") is not True \
                        or evidence_snapshot.get("sha256") != item.get("source_sha256") \
                        or compass.digest(content) != item.get("source_sha256"):
                    evidence_context_valid = False
                    break
                start, end = locator.get("start"), locator.get("end")
                if type(start) is not int or type(end) is not int \
                        or start < 0 or end <= start or end > len(content):
                    evidence_context_valid = False
                    break
                excerpt = content[start:end]
                if compass.digest(excerpt) != locator.get("excerpt_sha256"):
                    evidence_context_valid = False
                    break
                excerpt_start = max(0, start - 240)
                excerpt_end = min(len(content), end + 240)
                bounded_excerpt = excerpt[:2000]
                row = sources.get(evidence_source_id)
                source_index = indexes.get(evidence_source_id)
                if isinstance(row, dict):
                    source_url_for_evidence = row.get("url")
                    publisher = row.get("publisher")
                elif isinstance(source_index, dict):
                    source_url_for_evidence = source_index.get("url")
                    publisher = source_index.get("publisher")
                elif evidence_source_id == proposed_source_id:
                    source_url_for_evidence = source_url
                    publisher = index.get("publisher")
                else:
                    evidence_context_valid = False
                    break
                if not isinstance(source_url_for_evidence, str) \
                        or evidence_snapshot.get("final_url") != source_url_for_evidence:
                    evidence_context_valid = False
                    break
                row = {
                    "source_id": evidence_source_id,
                    "url": source_url_for_evidence,
                    "publisher": publisher,
                    "source_sha256": item["source_sha256"],
                    "complete": evidence_snapshot.get("complete") is True,
                    "excerpt": bounded_excerpt,
                    "preceding_context": content[excerpt_start:start][-240:],
                    "following_context": content[end:excerpt_end][:240],
                    "excerpt_truncated": len(bounded_excerpt) != len(excerpt),
                }
                row_size = len(canonical(row))
                if context_chars + row_size > 10_000:
                    evidence_context_valid = False
                    break
                context_chars += row_size
                source_context.append(row)
            if not evidence_context_valid or not source_context:
                continue

            if candidate["state"] == "DISCOVERED" and not is_saved:
                candidate["state"] = "VALIDATED"
                candidate = validate_candidate(candidate)
            current_practices = [
                deepcopy(row) for row in practices.values()
                if isinstance(row, dict) and row.get("target") == candidate["target"]
            ][:25]
            candidate_context = {
                "candidate_revision_digest": revision_digest(candidate),
                "candidate_reobservation_digest": knowledge_pipeline._reobservation_digest(candidate),
                "verified_evidence": evidence,
                "evidence_digest": hashlib.sha256(canonical(evidence)).hexdigest(),
                "context_digest": context["context_digest"],
                "policy_identity": context["policy_identity"],
                "master_sha": context["master_sha"],
                "workflow_blob_sha": context["workflow_blob_sha"],
                "control_epoch": context["control_epoch"],
                "today_utc": today,
                "source_context": source_context,
                "current_records": {
                    "target": deepcopy(targets.get(candidate["target"])),
                    "practices": current_practices,
                },
                "omissions": [],
                "conflicts": deepcopy(context.get("conflicts", [])),
                "evidence_qualifiers": [
                    {
                        "source_id": row["source_id"],
                        "preceding": row["preceding_context"],
                        "following": row["following_context"],
                    }
                    for row in source_context
                ],
                "source_snapshots": deepcopy(source_snapshots),
                "registration_snapshots": deepcopy(registration_snapshots),
                "discovery_indexes": deepcopy(indexes),
                "observed_candidates": deepcopy(observed_candidates),
                "sources": deepcopy(sources),
                "targets": deepcopy(targets),
                "practices": deepcopy(practices),
            }
            if is_saved and not knowledge_pipeline._staged_evidence_matches(
                saved_candidate, candidate_context, context,
            ):
                continue
            verified_bindings[candidate["candidate_id"]] = candidate_context
            if is_saved:
                restored_ids.add(candidate["candidate_id"])
            else:
                selected.append(candidate)
                admitted_candidate_ids.add(candidate["candidate_id"])
        complete_group_ids = set()
        complete_candidates = []
        for group in ordered_group_ids:
            members = group_members[group]
            if not members <= set(verified_bindings):
                continue
            complete_group_ids.update(members)
            complete_candidates.extend(
                candidate for candidate in selected
                if candidate["candidate_id"] in members
            )
        for ident in complete_group_ids:
            candidate_contexts[ident] = verified_bindings[ident]
        context["source_snapshots"] = source_snapshots
        context["registration_snapshots"] = registration_snapshots
        return complete_candidates

    def maintain(candidate, observation, context, _store, fenced_endpoint,
                 _clock, authority):
        receipt = knowledge_domains.maintenance_receipt(
            candidate, observation, context, authority,
        )
        pointer = knowledge_state.publish_receipt(
            receipt, fenced_endpoint, authority,
        )
        return {"candidate": deepcopy(candidate), "pointer": dict(pointer)}

    def fetch_evidence(candidate, requests):
        try:
            checked = validate_candidate(candidate)
        except (KeyError, TypeError, ValueError):
            raise ValueError("evidence_candidate_invalid") from None
        if not isinstance(requests, list) \
                or len(requests) > knowledge_curator.MAX_EVIDENCE_REQUESTS \
                or any(
                    not isinstance(request, str)
                    or not request.strip()
                    or len(request) > knowledge_curator.MAX_EVIDENCE_REQUEST_CHARS
                    for request in requests
                ):
            raise ValueError("evidence_requests_invalid")
        pipeline_context = endpoint._pipeline_context
        candidate_contexts = pipeline_context.get("candidate_contexts") \
            if isinstance(pipeline_context, dict) else None
        binding = candidate_contexts.get(checked["candidate_id"]) \
            if isinstance(candidate_contexts, dict) else None
        if not isinstance(binding, dict) \
                or binding.get("verified_evidence") != checked["evidence"] \
                or binding.get("evidence_digest") != hashlib.sha256(
                    canonical(checked["evidence"]),
                ).hexdigest() \
                or binding.get("context_digest") != pipeline_context.get(
                    "context_digest",
                ) \
                or binding.get("policy_identity") != pipeline_context.get(
                    "policy_identity",
                ):
            raise ValueError("evidence_context_unavailable")

        sources = binding.get("sources")
        indexes = binding.get("discovery_indexes", {})
        snapshots = binding.get("source_snapshots")
        if not isinstance(sources, dict) or not isinstance(indexes, dict) \
                or not isinstance(snapshots, dict):
            raise ValueError("evidence_sources_unavailable")
        allowed = _allowed_evidence_sources(checked, sources, indexes, snapshots)

        existing_ids = {item["source_id"] for item in checked["evidence"]}
        expanded_evidence = deepcopy(checked["evidence"])
        expanded_context = deepcopy(binding)
        source_context = expanded_context.get("source_context")
        if not isinstance(source_context, list):
            raise ValueError("evidence_source_context_unavailable")
        qualifiers = expanded_context.get("evidence_qualifiers")
        if not isinstance(qualifiers, list):
            qualifiers = []
        stopwords = {
            "a", "an", "and", "another", "about", "evidence", "for",
            "from", "independent", "more", "official", "provide", "source",
            "the", "this", "with",
        }
        selected_ids = set(existing_ids)
        for request in requests:
            terms = {
                token.casefold()
                for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}", request)
                if token.casefold() not in stopwords
            }
            if len(terms) < 2 or len(expanded_evidence) >= 32:
                continue
            match = None
            for source_id in sorted(allowed):
                if source_id in selected_ids:
                    continue
                source = allowed[source_id]
                snapshot = snapshots.get(source_id)
                if not isinstance(snapshot, dict) \
                        or snapshot.get("complete") is not True \
                        or snapshot.get("final_url") != source.get("url"):
                    continue
                content = snapshot.get("normalized_content")
                source_hash = snapshot.get("sha256")
                if not isinstance(content, str) or not content \
                        or compass.digest(content) != source_hash:
                    continue
                sentences = list(re.finditer(r"[^.!?\n]+[.!?]?", content))
                for sentence in sentences:
                    text = sentence.group(0)
                    matched_terms = {
                        term for term in terms
                        if re.search(
                            r"(?<![A-Za-z0-9_])" + re.escape(term)
                            + r"(?![A-Za-z0-9_])",
                            text,
                            flags=re.IGNORECASE,
                        )
                    }
                    if len(matched_terms) < 2:
                        continue
                    start = sentence.start()
                    end = sentence.end()
                    while start < end and content[start].isspace():
                        start += 1
                    while end > start and content[end - 1].isspace():
                        end -= 1
                    if end - start > 1500:
                        term_match = re.search(
                            r"(?<![A-Za-z0-9_])" + re.escape(
                                sorted(matched_terms)[0],
                            ) + r"(?![A-Za-z0-9_])",
                            content[start:end],
                            flags=re.IGNORECASE,
                        )
                        if term_match is None:
                            continue
                        center = start + term_match.start()
                        start = max(start, center - 500)
                        end = min(end, start + 1500)
                    match = (source_id, source, snapshot, content, start, end)
                    break
                if match is not None:
                    break
            if match is None:
                continue
            source_id, source, snapshot, content, start, end = match
            excerpt = content[start:end]
            if not excerpt:
                continue
            item = {
                "source_id": source_id,
                "source_sha256": snapshot["sha256"],
                "locator": {
                    "unit": "unicode-codepoint",
                    "start": start,
                    "end": end,
                    "excerpt_sha256": compass.digest(excerpt),
                },
            }
            expanded_evidence.append(item)
            selected_ids.add(source_id)
            preceding = content[max(0, start - 240):start]
            following = content[end:min(len(content), end + 240)]
            source_context.append({
                "source_id": source_id,
                "url": source["url"],
                "publisher": source.get("publisher"),
                "source_sha256": snapshot["sha256"],
                "complete": True,
                "excerpt": excerpt[:2000],
                "preceding_context": preceding,
                "following_context": following,
                "excerpt_truncated": len(excerpt) > 2000,
            })
            qualifiers.append({
                "source_id": source_id,
                "preceding": preceding,
                "following": following,
            })
        try:
            validate_candidate({
                **checked,
                "evidence": expanded_evidence,
            })
        except (KeyError, TypeError, ValueError):
            raise ValueError("evidence_expansion_invalid") from None
        expanded_context["verified_evidence"] = expanded_evidence
        expanded_context["evidence_digest"] = hashlib.sha256(
            canonical(expanded_evidence),
        ).hexdigest()
        expanded_context["source_context"] = source_context
        expanded_context["evidence_qualifiers"] = qualifiers
        return {"evidence": expanded_evidence, "context": expanded_context}

    return {
        "discover_candidates": discover_candidates,
        "fetch_source": endpoint.fetch_source,
        "fetch_evidence": fetch_evidence,
        "maintain": maintain,
        "curate": knowledge_curator.curate,
        "curator_provider": curator_provider,
        "extract": extractor,
        "extractor_disabled_reason": extractor_disabled_reason if extractor is None else None,
    }


class GitHubPipelineEndpoint:
    """Concrete repository adapter used behind the pipeline's live fences."""

    def __init__(
        self, *, api=None, env=None, stdout=None, log_fetcher=None, root=None,
        source_fetcher=None, publication_builder=None, portal_verifier=None,
        local_blob_reader=None,
    ):
        self._api_counts = {}
        self._api_limit = None
        self._api_remaining = {}
        self._receipt_jobs_cache = {}
        self._receipt_jobs_cache_bytes = 0
        self._receipt_log_cache = {}
        self._receipt_log_cache_bytes = 0
        self._api = api if api is not None else (
            lambda method, path, payload: self._default_api(
                method, path, payload, observe_headers=self._observe_api_headers,
            )
        )
        self.env = dict(os.environ if env is None else env)
        self.stdout = sys.stdout if stdout is None else stdout
        self._log_fetcher = log_fetcher or self._download_job_log
        # An injected API has no relationship to the local object database.
        self._local_blob_reader = local_blob_reader or (
            self._read_checkout_blob if api is None else lambda _sha: None
        )
        self._source_fetcher = source_fetcher or compass.fetch_document
        self._publication_builder = publication_builder
        self._portal_verifier = portal_verifier
        self.root = Path(__file__).resolve().parent if root is None else Path(root)
        self.store = None
        self.stage = None
        self.candidate_handoff_path = None
        self._runtime_context = None
        self._pipeline_context = None
        self._curator_attestations = []
        self._validation_authorities = {}
        self._validation_denial_reason = None
        self._pending_effect = None
        self._publication_manifests = {}
        # Immutable verified bytes from the last fully read state tree only.
        # Never cache the ref, control, or receipt evidence.
        self._state_blob_cache = {}
        # Fully verified state trees by commit SHA: (tree SHA, files). A commit
        # SHA fixes both; the ref naming the current commit is always re-read.
        self._state_tree_cache = {}
        # Successful receipt authority only. Every authentication still reads
        # the receipt comment, issue and run fresh.
        self._receipt_authority_cache = None
        # Commit-addressed policy identities only; never cache mutable run/receipt proof.
        self._receipt_policy_cache = {}
        self._maintenance_issuer_cache = {}
        # Only immutable commit/path -> blob SHA bindings.
        self._committed_workflow_cache = {}
        self._runtime_denial_reason = None
        self._control = knowledge_pipeline.GitHubControlEndpoint(
            gh=self._control_get,
        )

    @staticmethod
    def _default_api(method, path, payload=None, *, observe_headers=None, token=None):
        # Collect response quota headers on all REST calls, without a separate
        # /rate_limit request. Do not expose arbitrary headers or response data.
        command = ["gh", "api", "--method", method, path, "--include"]
        input_data = None
        if payload is not None:
            command.extend(["--input", "-"])
            input_data = json.dumps(payload, ensure_ascii=False)
        options = {}
        if token is not None:
            options["env"] = {**os.environ, "GH_TOKEN": token}
            options["env"].pop("KNOWLEDGE_BATCH_PR_TOKEN", None)
        try:
            result = subprocess.run(
                command,
                input=input_data,
                text=True,
                capture_output=True,
                check=True,
                timeout=60,
                shell=False,
                **options,
            )
        except subprocess.CalledProcessError as exc:
            match = re.search(r"\bHTTP\s+([0-9]{3})\b", exc.stderr or "")
            header_status, limits, _ = _split_github_api_headers(exc.stdout or "")
            status = int(match.group(1)) if match else header_status
            rate_limited = (
                status == 429
                or (status == 403 and (
                    limits.get("rate_limit_remaining") == 0
                    or "retry_after" in limits
                    or "rate limit" in (exc.stderr or "").lower()
                ))
            )
            raise GitHubAPIError(status, rate_limited=rate_limited, **limits) from None
        except (OSError, subprocess.SubprocessError):
            raise GitHubAPIError() from None
        status, limits, output = _split_github_api_headers(result.stdout)
        if status is None or not 200 <= status < 300:
            raise GitHubAPIError(status, rate_limited=(
                status == 429 or status == 403 and (
                    limits.get("rate_limit_remaining") == 0 or "retry_after" in limits
                )
            ), **limits)
        if observe_headers is not None:
            observe_headers(limits)
        if not output.strip():
            return None
        try:
            return json.loads(output, object_pairs_hook=_strict_object)
        except (json.JSONDecodeError, TypeError, ValueError):
            raise GitHubAPIError() from None

    @staticmethod
    def _api_category(path):
        # A fixed, bounded vocabulary; never emit raw paths, IDs or queries.
        prefix = f"repos/{REPOSITORY}/"
        relative = path[len(prefix):].split("?", 1)[0] if path.startswith(prefix) else ""
        if relative == "contents/registry/knowledge-control.json":
            return "control_blob"
        if relative == "git/ref/heads/master":
            return "master_ref"
        if relative.startswith(("git/ref/heads/knowledge-state/", "git/refs/heads/knowledge-state/")):
            return "state_ref"
        if relative.startswith(("git/ref", "git/refs")):
            return "other_ref"
        if relative.startswith("git/blobs"):
            return "git_blob"
        if relative.startswith("git/commits"):
            return "git_commit"
        if relative.startswith("git/trees"):
            return "git_tree"
        if relative.startswith("issues/"):
            if relative.startswith("issues/comments/"):
                return "receipt_comment_detail"
            if relative.endswith("/comments"):
                return "receipt_comment_list"
            return "issue"
        if relative.startswith("actions/runs/"):
            return "attempt_jobs" if "/jobs" in relative else (
                "artifact_metadata" if relative.endswith("/artifacts") else "run"
            )
        if relative.startswith("actions/workflows/"):
            return "workflow"
        if relative.startswith("pulls"):
            return "pull_request"
        if relative.startswith("contents/"):
            return "contents"
        if relative.startswith(("commits/", "branches/", "rulesets", "rules/branches/")):
            return "validation"
        return "other"

    def _observe_api_headers(self, values):
        self._api_remaining = {
            field: values[field] for field in ("rate_limit_remaining", "rate_limit_reset")
            if type(values.get(field)) is int and 0 <= values[field] <= 2**63 - 1
        }
        if self._api_remaining.get("rate_limit_remaining") == 0:
            self._api_limit = {"kind": "PRIMARY", **self._api_remaining}

    @staticmethod
    def _select_dependency_closed_candidates(
        candidates, limit, *, today=None, resume_candidates=(),
    ):
        """Select whole dependency components with bounded daily rotation."""
        if not isinstance(candidates, list) or type(limit) is not int or limit < 1:
            return []
        valid_by_id, priority_by_id = _collect_resume_priorities(
            resume_candidates,
        )
        for candidate in candidates:
            try:
                checked = validate_candidate(candidate)
            except (KeyError, TypeError, ValueError):
                continue
            ident = checked.get("candidate_id")
            if isinstance(ident, str) and ident not in valid_by_id:
                valid_by_id[ident] = checked
        try:
            groups = knowledge_domains.dependency_groups(
                list(valid_by_id.values()), {},
            )
        except (TypeError, ValueError):
            return []
        grouped = {}
        for group in groups:
            try:
                ordered = knowledge_domains._ordered_group(group)
            except (TypeError, ValueError):
                continue
            if not ordered:
                continue
            key = tuple(sorted(
                candidate["candidate_id"] for candidate in ordered
            ))
            priority = min(
                priority_by_id.get(candidate["candidate_id"], 3)
                for candidate in ordered
            )
            grouped.setdefault(priority, []).append((key, ordered))
        class_order = _rotate_groups(grouped, today)
        selected = []
        for _key, ordered in class_order:
            if len(selected) + len(ordered) <= limit:
                selected.extend(ordered)
        return selected

    def _record_api_error(self, exc):
        diagnostic = exc.diagnostic()
        if "rate_limit_remaining" in diagnostic:
            self._api_remaining = {
                key: diagnostic[key] for key in ("rate_limit_remaining", "rate_limit_reset")
                if key in diagnostic
            }
        if exc.rate_limited is not True and exc.status != 429:
            return
        remaining = diagnostic.get("rate_limit_remaining")
        if remaining == 0:
            kind = "PRIMARY"
        elif (type(remaining) is int and remaining > 0) or "retry_after" in diagnostic:
            kind = "SECONDARY"
        else:
            kind = "RATE_LIMIT_UNKNOWN"
        self._api_limit = {"kind": kind, **diagnostic}

    def _counted_api(self, category, method, call):
        key = category + "_" + (method if method in {"GET", "POST", "PATCH", "PUT", "DELETE"} else "OTHER")
        row = self._api_counts.setdefault(
            key, {"attempted": 0, "returned": 0, "failed": 0, "deferred": 0},
        )
        # Once the stage observes a rate limit, further calls cannot produce
        # fresh authority. Fail closed, without sleeping or replaying a write.
        if self._api_limit is not None:
            row["deferred"] += 1
            raise GitHubAPIError(rate_limited=True)
        row["attempted"] += 1
        try:
            value = call()
        except Exception as exc:
            row["failed"] += 1
            if isinstance(exc, GitHubAPIError):
                self._record_api_error(exc)
            raise
        row["returned"] += 1
        return value

    def api_metrics(self):
        return {
            "schema_version": 1,
            "categories": deepcopy(self._api_counts),
            "attempted": sum(row["attempted"] for row in self._api_counts.values()),
            "deferred": sum(row["deferred"] for row in self._api_counts.values()),
            "rate_limit": deepcopy(self._api_limit),
            "last_primary_headers": deepcopy(self._api_remaining),
        }

    def _request(self, method, path, payload=None):
        category = self._api_category(path)
        if method != "GET" and category in {"receipt_comment_list", "receipt_comment_detail"}:
            category = "receipt_comment"
        return self._counted_api(category, method, lambda: self._api(method, path, payload))

    def _read_job_log(self, job_id):
        return self._counted_api("job_log", "GET", lambda: self._log_fetcher(job_id))

    @staticmethod
    def _binary_http_error(exc):
        # A failed signed storage redirect is not evidence about GitHub quota.
        if urlsplit(exc.url).hostname != "api.github.com":
            return GitHubAPIError()
        values = _binary_quota_headers(exc.headers)
        rate_limited = exc.code == 429 or exc.code == 403 and (
            values.get("rate_limit_remaining") == 0 or "retry_after" in values
        )
        if exc.code == 403 and not rate_limited:
            # GitHub sometimes reports secondary limits only in its JSON
            # message. Read at most 8193 bytes and never retain or emit it.
            try:
                raw = exc.read(8193)
                if isinstance(raw, bytes) and len(raw) <= 8192:
                    body = json.loads(raw)
                    message = body.get("message") if isinstance(body, dict) else None
                    rate_limited = isinstance(message, str) and re.search(
                        r"\b(?:secondary rate limit|(?:api )?rate limit exceeded)\b",
                        message, re.IGNORECASE,
                    ) is not None
            except (OSError, ValueError, TypeError):
                pass
        return GitHubAPIError(exc.code, rate_limited=rate_limited, **values)

    def _download_job_log(self, job_id):
        token = self.env.get("GH_TOKEN") or self.env.get("GITHUB_TOKEN")
        if not isinstance(token, str) or not token:
            raise GitHubAPIError()
        self._positive_id(job_id, "github_job_id")
        request = Request(
            f"https://api.github.com/repos/{REPOSITORY}/actions/jobs/{job_id}/logs",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": "Bearer " + token,
                "User-Agent": "AgentCompass/0.1",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="GET",
        )
        redirect = _SingleHttpsRedirect(self._observe_api_headers)
        try:
            opener = build_opener(redirect)
            with opener.open(request, timeout=60) as response:
                redirect.observe_initial_response(response.headers)
                raw = response.read(1024 * 1024 + 1)
        except HTTPError as exc:
            if redirect.redirect_count:
                raise GitHubAPIError() from None
            raise self._binary_http_error(exc) from None
        except Exception:
            raise GitHubAPIError() from None
        if len(raw) > 1024 * 1024:
            raise ValueError("github_job_log_size")
        try:
            return raw.decode("utf-8", errors="strict")
        except UnicodeError:
            raise ValueError("github_job_log_encoding") from None

    def get_run(self, run_id):
        self._positive_id(run_id, "github_run_id")
        result = self._request(
            "GET", f"repos/{REPOSITORY}/actions/runs/{run_id}",
        )
        if not isinstance(result, dict) or result.get("id") != run_id:
            raise ValueError("github_run_shape")
        return result

    def get_attempt_jobs(self, run_id, run_attempt):
        self._positive_id(run_id, "github_run_id")
        self._positive_id(run_attempt, "github_run_attempt")
        jobs = []
        total_count = None
        for page in range(1, knowledge_state.MAX_RECEIPT_LOOKUP_PAGES + 1):
            result = self._request(
                "GET",
                f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/"
                f"{run_attempt}/jobs?per_page=100&page={page}",
            )
            if not isinstance(result, dict) or not isinstance(result.get("jobs"), list) \
                    or type(result.get("total_count")) is not int \
                    or result["total_count"] < 0:
                raise ValueError("github_jobs_shape")
            if total_count is None:
                total_count = result["total_count"]
                if total_count > knowledge_state.MAX_RECEIPT_LOOKUP:
                    raise ValueError("github_jobs_limit")
            elif result["total_count"] != total_count:
                raise ValueError("github_jobs_changed")
            batch = result["jobs"]
            if len(batch) > 100 or any(not isinstance(job, dict) for job in batch):
                raise ValueError("github_jobs_shape")
            jobs.extend(batch)
            if len(jobs) > total_count:
                raise ValueError("github_jobs_count")
            if len(jobs) == total_count:
                return {"total_count": total_count, "jobs": jobs}
            if not batch:
                raise ValueError("github_jobs_incomplete")
        raise ValueError("github_jobs_incomplete")

    def get_receipt_attempt_jobs(self, run_id, run_attempt, run):
        """Reuse only fully fetched jobs for a freshly verified completed attempt."""
        self._positive_id(run_id, "github_run_id")
        self._positive_id(run_attempt, "github_run_attempt")
        if not isinstance(run, dict) or run.get("id") != run_id \
                or run.get("status") != "completed" \
                or type(run.get("run_attempt")) is not int \
                or run["run_attempt"] != run_attempt:
            raise ValueError("github_receipt_attempt")
        key = (REPOSITORY, run_id, run_attempt)
        cached = self._receipt_jobs_cache.get(key)
        if cached is not None:
            return deepcopy(cached)
        return self.get_attempt_jobs(run_id, run_attempt)

    def cache_authenticated_receipt_attempt_jobs(
        self, run_id, run_attempt, run, jobs_page,
    ):
        """Retain a complete jobs snapshot only after Receipt authentication."""
        self._positive_id(run_id, "github_run_id")
        self._positive_id(run_attempt, "github_run_attempt")
        if not isinstance(run, dict) or run.get("id") != run_id \
                or run.get("status") != "completed" \
                or type(run.get("run_attempt")) is not int \
                or run["run_attempt"] != run_attempt:
            raise ValueError("github_receipt_attempt")
        if not isinstance(jobs_page, dict) \
                or type(jobs_page.get("total_count")) is not int \
                or not isinstance(jobs_page.get("jobs"), list) \
                or jobs_page["total_count"] != len(jobs_page["jobs"]):
            return
        key = (REPOSITORY, run_id, run_attempt)
        if key in self._receipt_jobs_cache:
            return
        size = len(json.dumps(
            jobs_page, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8"))
        if size <= 4 * 1024 * 1024:
            while self._receipt_jobs_cache and (
                len(self._receipt_jobs_cache) >= 16
                or self._receipt_jobs_cache_bytes + size > 4 * 1024 * 1024
            ):
                oldest = next(iter(self._receipt_jobs_cache))
                removed = self._receipt_jobs_cache.pop(oldest)
                self._receipt_jobs_cache_bytes -= len(json.dumps(
                    removed, ensure_ascii=False, separators=(",", ":"),
                ).encode("utf-8"))
            self._receipt_jobs_cache[key] = deepcopy(jobs_page)
            self._receipt_jobs_cache_bytes += size

    @staticmethod
    def _strip_log_timestamp(line):
        return re.sub(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s?",
            "",
            line,
            count=1,
        )

    def get_step_log(self, run_id, run_attempt, job_id, step_name):
        self._positive_id(run_id, "github_run_id")
        self._positive_id(run_attempt, "github_run_attempt")
        self._positive_id(job_id, "github_job_id")
        if step_name not in {
            knowledge_state.DECISION_STEP, knowledge_state.MAINTENANCE_STEP,
        }:
            raise ValueError("github_step_name")
        page = self.get_attempt_jobs(run_id, run_attempt)
        return self.get_receipt_step_log(run_id, run_attempt, job_id, step_name, page)

    def get_cached_receipt_step_log(self, run_id, run_attempt, job_id, step_name):
        """Return only a step log previously accepted by receipt authentication."""
        self._positive_id(run_id, "github_run_id")
        self._positive_id(run_attempt, "github_run_attempt")
        self._positive_id(job_id, "github_job_id")
        if step_name not in {
            knowledge_state.DECISION_STEP, knowledge_state.MAINTENANCE_STEP,
        }:
            raise ValueError("github_step_name")
        key = (REPOSITORY, run_id, run_attempt, job_id, step_name)
        return self._receipt_log_cache.get(key)

    def cache_authenticated_receipt_step_log(
        self, run_id, run_attempt, job_id, step_name, log, expected_line,
    ):
        """Retain a bounded completed-attempt log only after marker validation."""
        self._positive_id(run_id, "github_run_id")
        self._positive_id(run_attempt, "github_run_attempt")
        self._positive_id(job_id, "github_job_id")
        if step_name not in {
            knowledge_state.DECISION_STEP, knowledge_state.MAINTENANCE_STEP,
        } or not isinstance(log, str) or not isinstance(expected_line, str) \
                or log.splitlines().count(expected_line) != 1:
            return
        key = (REPOSITORY, run_id, run_attempt, job_id, step_name)
        size = len(log.encode("utf-8"))
        if size <= 8 * 1024 * 1024 and key not in self._receipt_log_cache:
            while self._receipt_log_cache and (
                len(self._receipt_log_cache) >= 8
                or self._receipt_log_cache_bytes + size > 8 * 1024 * 1024
            ):
                oldest = next(iter(self._receipt_log_cache))
                removed = self._receipt_log_cache.pop(oldest)
                self._receipt_log_cache_bytes -= len(removed.encode("utf-8"))
            self._receipt_log_cache[key] = log
            self._receipt_log_cache_bytes += size

    def get_receipt_step_log(self, run_id, run_attempt, job_id, step_name, jobs_page):
        """Read one step log from the supplied exact-attempt jobs page."""
        self._positive_id(run_id, "github_run_id")
        self._positive_id(run_attempt, "github_run_attempt")
        self._positive_id(job_id, "github_job_id")
        if step_name not in {
            knowledge_state.DECISION_STEP, knowledge_state.MAINTENANCE_STEP,
        }:
            raise ValueError("github_step_name")
        if not isinstance(jobs_page, dict) or not isinstance(jobs_page.get("jobs"), list) \
                or type(jobs_page.get("total_count")) is not int \
                or jobs_page["total_count"] != len(jobs_page["jobs"]) \
                or any(not isinstance(job, dict) for job in jobs_page["jobs"]):
            raise ValueError("github_jobs_shape")
        selected = [job for job in jobs_page["jobs"] if job.get("id") == job_id]
        if len(selected) != 1:
            raise ValueError("github_job_identity")
        steps = selected[0].get("steps")
        if not isinstance(steps, list):
            raise ValueError("github_job_steps")
        matching = [step for step in steps
                    if isinstance(step, dict) and step.get("name") == step_name]
        if len(matching) != 1 or matching[0].get("conclusion") != "success":
            raise ValueError("github_step_not_successful")
        raw = self._read_job_log(job_id)
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1024 * 1024:
            raise ValueError("github_job_log")
        lines = [self._strip_log_timestamp(line) for line in raw.splitlines()]
        begin = f"KNOWLEDGE_STEP_LOG_BEGIN {step_name}"
        end = f"KNOWLEDGE_STEP_LOG_END {step_name}"
        starts = [index for index, line in enumerate(lines) if line == begin]
        ends = [index for index, line in enumerate(lines) if line == end]
        if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
            raise ValueError("github_step_log_bounds")
        return "\n".join(lines[starts[0] + 1:ends[0]])

    def _control_get(self, *args, payload=None):
        if payload is not None or len(args) != 1 or not isinstance(args[0], str):
            raise GitHubAPIError()
        return self._request("GET", args[0])

    @staticmethod
    def _checked_sha(value, code):
        if not isinstance(value, str) or not _GIT_SHA.fullmatch(value):
            raise ValueError(code)
        return value

    @staticmethod
    def _branch_path(ref):
        if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
            raise ValueError("github_ref")
        branch = ref[len("refs/heads/"):]
        if not _BRANCH.fullmatch(branch) or any(
            part in {"", ".", ".."} for part in branch.split("/")
        ) or branch.endswith(("/", ".lock")):
            raise ValueError("github_ref")
        return quote(branch, safe="/")

    def read_master_control(self):
        return self._control.read_master_control()

    def current_control_epoch(self):
        control = knowledge_pipeline.load_live_control(self)
        return control["epoch"]

    def _git_output(self, *args):
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=self.root,
                capture_output=True,
                check=True,
                timeout=15,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise ValueError("github_checkout_unavailable") from None
        return result.stdout.decode("ascii", errors="strict").strip()

    def _local_head(self):
        head = self._git_output("rev-parse", "HEAD")
        return self._checked_sha(head, "github_checkout_sha")

    def _read_checkout_blob(self, blob_sha):
        """Return a blob already present in the checkout, or None."""
        try:
            return subprocess.run(
                ["git", "--no-replace-objects", "cat-file", "blob", blob_sha],
                cwd=self.root, capture_output=True, check=True, timeout=15,
                shell=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None

    def _git_blob(self, commit, path):
        self._checked_sha(commit, "github_checkout_sha")
        if not isinstance(path, str) or not path or path.startswith("-") \
                or "\x00" in path or ".." in path.split("/"):
            raise ValueError("github_checkout_path")
        value = self._git_output("rev-parse", f"{commit}:{path}")
        return self._checked_sha(value, "github_checkout_blob")

    def committed_workflow_blob_sha(self, master_sha, path):
        """Return the committed blob sha of `path` at `master_sha` from the
        repository API, independent of the local checkout depth."""
        self._checked_sha(master_sha, "github_commit_sha")
        if not isinstance(path, str) or not path or path.startswith("-") \
                or "\x00" in path or ".." in path.split("/"):
            raise ValueError("github_checkout_path")
        key = (master_sha, path)
        if key in self._committed_workflow_cache:
            return self._committed_workflow_cache[key]
        try:
            result = self._request(
                "GET",
                f"repos/{REPOSITORY}/contents/{quote(path, safe='/')}"
                f"?ref={master_sha}",
            )
        except GitHubAPIError:
            raise ValueError("workflow_blob_unavailable") from None
        if not isinstance(result, dict) or result.get("type") != "file" \
                or result.get("path") != path:
            raise ValueError("workflow_blob_unavailable")
        blob = self._checked_sha(result.get("sha"), "workflow_blob_unavailable")
        if len(self._committed_workflow_cache) >= 32:
            self._committed_workflow_cache.pop(next(iter(self._committed_workflow_cache)))
        self._committed_workflow_cache[key] = blob
        return blob

    def committed_receipt_policy_binding(self, master_sha):
        """Independently reconstruct the policy digest from a historical commit."""
        self._checked_sha(master_sha, "github_commit_sha")
        cached = self._receipt_policy_cache.get(master_sha)
        if cached is not None:
            return deepcopy(cached)
        try:
            entries = self._git_tree_entries(master_sha)
            blobs = {}
            for path in _POLICY_PATHS:
                mode, kind, sha = entries[path]
                if mode not in {"100644", "100755"} or kind != "blob":
                    raise ValueError("historical_policy_file")
                blobs[path] = self._checked_sha(sha, "historical_policy_blob")
            binding = {
                "workflow_blob_sha": blobs[".github/workflows/knowledge-pipeline.yml"],
                "policy_identity": hashlib.sha256(canonical(blobs)).hexdigest(),
            }
        except (GitHubAPIError, ValueError, TypeError, KeyError):
            raise ValueError("historical_policy_unavailable") from None
        if len(self._receipt_policy_cache) >= 32:
            self._receipt_policy_cache.pop(next(iter(self._receipt_policy_cache)))
        self._receipt_policy_cache[master_sha] = deepcopy(binding)
        return binding

    def committed_maintenance_issuer_binding(self, master_sha):
        """Reconstruct historical maintenance authority from one immutable commit."""
        self._checked_sha(master_sha, "historical_issuer_unavailable")
        cached = self._maintenance_issuer_cache.get(master_sha)
        if cached is not None:
            return deepcopy(cached)
        try:
            entries = self._git_tree_entries(master_sha)
            required_paths = set(_POLICY_PATHS) | {"registry/knowledge-control.json"}
            blobs = {}
            for path in required_paths:
                mode, kind, sha = entries[path]
                if mode not in {"100644", "100755"} or kind != "blob":
                    raise ValueError("historical_issuer_unavailable")
                blobs[path] = self._checked_sha(
                    sha, "historical_issuer_unavailable",
                )
            control_bytes = self._git_blob_bytes(
                blobs["registry/knowledge-control.json"],
            )
            control = knowledge_pipeline.validate_control(json.loads(
                control_bytes.decode("utf-8"),
                object_pairs_hook=knowledge_pipeline._strict_object,
            ))
            policy_identity = hashlib.sha256(canonical({
                path: blobs[path] for path in _POLICY_PATHS
            })).hexdigest()
            binding = {
                "control_epoch": control["epoch"],
                "writer_authority": control["writer_authority"],
                "pipeline_mode": control["pipeline_mode"],
                "workflow_blob_sha": blobs[
                    ".github/workflows/knowledge-pipeline.yml"
                ],
                "policy_identity": policy_identity,
            }
        except (GitHubAPIError, UnicodeError, ValueError, TypeError, KeyError):
            raise ValueError("historical_issuer_unavailable") from None
        if len(self._maintenance_issuer_cache) >= 32:
            self._maintenance_issuer_cache.pop(
                next(iter(self._maintenance_issuer_cache)),
            )
        self._maintenance_issuer_cache[master_sha] = deepcopy(binding)
        return binding

    def _scheduler_slot_has_prior_run(self, slot, current_run_id):
        try:
            day = datetime.strptime(slot[9:17], "%Y%m%d").date()
            slot_day = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
            created_start = slot_day - knowledge_pipeline.timedelta(days=1)
            created_end = slot_day + knowledge_pipeline.timedelta(days=1)
            created = (
                created_start.isoformat().replace("+00:00", "Z")
                + ".."
                + created_end.isoformat().replace("+00:00", "Z")
            )
            workflow_id = self.env["KNOWLEDGE_PIPELINE_WORKFLOW_ID"]
            query = urlencode({
                "event": "workflow_dispatch",
                "created": created,
                "per_page": "100",
                "page": "1",
            })
            response = self._request(
                "GET",
                f"repos/{REPOSITORY}/actions/workflows/{workflow_id}/runs?{query}",
            )
            if not isinstance(response, dict) \
                    or type(response.get("total_count")) is not int \
                    or not isinstance(response.get("workflow_runs"), list):
                return None
            runs = list(response["workflow_runs"])
            total = response["total_count"]
            if total > 0 and not runs:
                return None
            page = 1
            while len(runs) < total and page < 100:
                page += 1
                page_query = urlencode({
                    "event": "workflow_dispatch",
                    "created": created,
                    "per_page": "100",
                    "page": str(page),
                })
                response = self._request(
                    "GET",
                    f"repos/{REPOSITORY}/actions/workflows/{workflow_id}/runs?"
                    f"{page_query}",
                )
                if not isinstance(response, dict) \
                        or response.get("total_count") != total \
                        or not isinstance(response.get("workflow_runs"), list):
                    return None
                if not response["workflow_runs"]:
                    return None
                runs.extend(response["workflow_runs"])
            if len(runs) != total:
                return None
            return knowledge_pipeline.scheduler_slot_has_prior_run(
                runs, slot, current_run_id,
            )
        except Exception:
            return None

    def persist_scheduler_slot_admission(self, runtime):
        """Pass an accepted CircleCI admission to the next step in this job."""
        if not isinstance(runtime, dict) \
                or runtime.get("event") != "workflow_dispatch" \
                or runtime.get("scheduler_source") != "circleci" \
                or runtime.get("actor") != knowledge_pipeline.SCHEDULER_BOT:
            return False
        slot = runtime.get("scheduler_slot")
        run_id = runtime.get("run_id")
        run_attempt = runtime.get("run_attempt")
        if runtime.get("scheduler_slot_valid") is not True \
                or runtime.get("triggering_actor") != knowledge_pipeline.SCHEDULER_BOT \
                or type(run_id) is not int or run_id <= 0 \
                or type(run_attempt) is not int or run_attempt != 1 \
                or not isinstance(slot, str) \
                or re.fullmatch(r"circleci-[0-9]{8}-1847z", slot) is None:
            raise ValueError("scheduler_slot_admission")
        github_env = self.env.get("GITHUB_ENV")
        if not isinstance(github_env, str) or not github_env:
            raise ValueError("scheduler_slot_admission")
        with Path(github_env).open("a", encoding="utf-8") as stream:
            stream.write(
                "KNOWLEDGE_PIPELINE_SCHEDULER_ADMISSION="
                f"{slot}|{run_id}|{run_attempt}\n"
            )
        return True

    def runtime_context(self, *, job_name="curate", scheduler_stage=None):
        self._runtime_denial_reason = "RUNTIME_ENVIRONMENT"
        repository = self.env.get("GITHUB_REPOSITORY")
        ref = self.env.get("GITHUB_REF")
        master_sha = self.env.get("GITHUB_SHA")
        event = self.env.get("GITHUB_EVENT_NAME")
        workflow_id = _positive_env_int(
            self.env, "KNOWLEDGE_PIPELINE_WORKFLOW_ID",
        )
        run_id = _positive_env_int(self.env, "GITHUB_RUN_ID")
        run_attempt = _positive_env_int(self.env, "GITHUB_RUN_ATTEMPT")
        if repository != REPOSITORY or ref != knowledge_pipeline.MASTER_REF \
                or not isinstance(master_sha, str) or not _GIT_SHA.fullmatch(master_sha) \
                or event not in {"schedule", "workflow_dispatch"} \
                or not knowledge_pipeline.scheduler_source_allowed(self.env, event) \
                or workflow_id is None or run_id is None or run_attempt is None:
            return {}
        scheduler_slot = self.env.get("KNOWLEDGE_PIPELINE_SCHEDULER_SLOT")
        scheduler_source = self.env.get("KNOWLEDGE_PIPELINE_SCHEDULER") or "github"
        if scheduler_stage is None:
            scheduler_stage = getattr(self, "stage", None)
        scheduler_slot_in_window = False
        expected_admission = (
            f"{scheduler_slot}|{run_id}|{run_attempt}"
            if isinstance(scheduler_slot, str) else None
        )
        scheduler_slot_handoff_valid = (
            event == "workflow_dispatch"
            and scheduler_source == "circleci"
            and scheduler_stage == "curate"
            and run_attempt == 1
            and expected_admission is not None
            and re.fullmatch(r"circleci-[0-9]{8}-1847z", scheduler_slot) is not None
            and self.env.get("KNOWLEDGE_PIPELINE_SCHEDULER_ADMISSION")
            == expected_admission
        )
        try:
            self._runtime_denial_reason = "RUNTIME_CHECKOUT"
            if self._local_head() != master_sha:
                return {}
            if self._git_output("status", "--porcelain"):
                return {}
            workflow_blob_sha = self._git_blob(
                master_sha, ".github/workflows/knowledge-pipeline.yml",
            )
            self._runtime_denial_reason = "RUNTIME_CONTROL"
            control = knowledge_pipeline.load_live_control(self)
            if control["master_sha"] != master_sha:
                return {}
            self._runtime_denial_reason = "RUNTIME_RUN_IDENTITY"
            run = self.get_run(run_id)
            if run.get("workflow_id") != workflow_id \
                    or run.get("path") != ".github/workflows/knowledge-pipeline.yml" \
                    or run.get("head_branch") != "master" \
                    or run.get("head_sha") != master_sha \
                    or run.get("event") != event \
                    or run.get("run_attempt") != run_attempt \
                    or run.get("status") not in {"in_progress", "completed"} \
                    or not isinstance(run.get("repository"), dict) \
                    or run["repository"].get("full_name") != REPOSITORY \
                    or not isinstance(run.get("head_repository"), dict) \
                    or run["head_repository"].get("full_name") != REPOSITORY:
                return {}
            scheduler_slot_in_window = (
                event == "workflow_dispatch"
                and scheduler_source == "circleci"
                and scheduler_stage == "maintenance"
                and knowledge_pipeline.scheduler_slot_is_current(
                    scheduler_slot, run.get("created_at"),
                    datetime.now(UTC),
                )
            )
            scheduler_slot_valid = scheduler_slot_in_window \
                or scheduler_slot_handoff_valid
            self._runtime_denial_reason = "RUNTIME_JOB_IDENTITY"
            jobs_page = self.get_attempt_jobs(run_id, run_attempt)
            jobs = [
                job for job in jobs_page["jobs"]
                if job.get("name") == job_name
            ]
            if len(jobs) != 1 or type(jobs[0].get("id")) is not int \
                    or jobs[0]["id"] <= 0 or jobs[0].get("status") != "in_progress":
                return {}
            self._runtime_denial_reason = "RUNTIME_ACTOR_IDENTITY"
            actor = run.get("actor")
            triggering_actor = run.get("triggering_actor")
            if not isinstance(actor, dict) or not isinstance(actor.get("login"), str) \
                    or not isinstance(triggering_actor, dict) \
                    or not isinstance(triggering_actor.get("login"), str):
                return {}
            if actor["login"] == knowledge_pipeline.SCHEDULER_BOT:
                self._runtime_denial_reason = "RUNTIME_SCHEDULER_SLOT"
                if scheduler_source != "circleci" \
                        or triggering_actor["login"] != knowledge_pipeline.SCHEDULER_BOT:
                    return {}
                if not scheduler_slot_handoff_valid and (
                    scheduler_stage != "maintenance"
                    or run_attempt != 1
                    or not scheduler_slot_in_window
                    or self._scheduler_slot_has_prior_run(
                        scheduler_slot, run_id,
                    ) is not False
                ):
                    return {}
                if not scheduler_slot_handoff_valid \
                        and not knowledge_pipeline.scheduler_slot_is_current(
                            scheduler_slot, run.get("created_at"),
                            datetime.now(UTC),
                        ):
                    return {}
            result = {
                "repository": repository,
                "ref": ref,
                "master_sha": master_sha,
                "event": event,
                "actor": actor["login"],
                "triggering_actor": triggering_actor["login"],
                "pipeline_mode": self.env.get("KNOWLEDGE_PIPELINE_MODE"),
                "scheduler_source": scheduler_source,
                "scheduler_slot": scheduler_slot,
                "scheduler_slot_valid": scheduler_slot_valid,
                "workflow_path": ".github/workflows/knowledge-pipeline.yml",
                "workflow_blob_sha": workflow_blob_sha,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "run_attempt": run_attempt,
                "job_id": jobs[0]["id"],
                "control_epoch": control["epoch"],
            }
        except Exception:
            return {}
        self._runtime_denial_reason = None
        self._runtime_context = deepcopy(result)
        return result

    def operational_reconciliation_runtime(self):
        """Authenticate the dedicated, explicit Owner dispatch on live master."""
        runtime = self.runtime_context(job_name="reconcile-operational")
        digest = self.env.get("KNOWLEDGE_OPERATIONAL_RESERVATION_ID")
        if not runtime or runtime.get("event") != "workflow_dispatch" \
                or self.env.get("KNOWLEDGE_OPERATIONAL_RECONCILE") != "true" \
                or not isinstance(digest, str) or not knowledge_state.SHA256_RE.fullmatch(digest):
            return {}
        run = self.get_run(runtime["run_id"])
        repository = self._request("GET", f"repos/{REPOSITORY}")
        owner = repository.get("owner") if isinstance(repository, dict) else None
        if not isinstance(repository, dict) or repository.get("full_name") != REPOSITORY \
                or not isinstance(owner, dict) or owner.get("login") != "yohi" \
                or owner.get("type") != "User" or type(owner.get("id")) is not int \
                or owner["id"] <= 0 or run.get("status") != "in_progress" \
                or run.get("run_attempt") != runtime["run_attempt"] \
                or run.get("head_sha") != runtime["master_sha"] \
                or run.get("path") != runtime["workflow_path"] \
                or run.get("event") != "workflow_dispatch":
            return {}
        for field in ("actor", "triggering_actor"):
            actor = run.get(field)
            if not isinstance(actor, dict) or actor.get("login") != "yohi" \
                    or type(actor.get("id")) is not int or actor["id"] != owner["id"] \
                    or actor.get("type") != "User":
                return {}
        return {**runtime, "mode": "operational_reconciliation", "owner_verified": True,
                "owner_id": owner["id"], "approval_digest": digest}

    def publication_reconciliation_runtime(self):
        """Authenticate the dedicated Owner workflow and pin current State."""
        runtime = self.runtime_context(job_name="reconcile-publication")
        if not runtime or runtime.get("event") != "workflow_dispatch":
            return {}
        environment = self.env
        approval = environment.get("KNOWLEDGE_PUBLICATION_APPROVAL_SHA256")
        batch_id = environment.get("KNOWLEDGE_PUBLICATION_BATCH_ID")
        if not isinstance(approval, str) \
                or not knowledge_state.SHA256_RE.fullmatch(approval) \
                or not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            return {}
        ids = {}
        for field, name in (
            ("pages_run_id", "KNOWLEDGE_PUBLICATION_PAGES_RUN_ID"),
            ("pages_run_attempt", "KNOWLEDGE_PUBLICATION_PAGES_RUN_ATTEMPT"),
            ("health_run_id", "KNOWLEDGE_PUBLICATION_HEALTH_RUN_ID"),
            ("health_run_attempt", "KNOWLEDGE_PUBLICATION_HEALTH_RUN_ATTEMPT"),
        ):
            value = environment.get(name)
            if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
                return {}
            ids[field] = int(value)
        run = self.get_run(runtime["run_id"])
        repository = self._request("GET", f"repos/{REPOSITORY}")
        owner = repository.get("owner") if isinstance(repository, dict) else None
        if not isinstance(repository, dict) or repository.get("full_name") != REPOSITORY \
                or not isinstance(owner, dict) or owner.get("login") != "yohi" \
                or owner.get("type") != "User" or type(owner.get("id")) is not int \
                or owner["id"] <= 0 or run.get("status") != "in_progress" \
                or run.get("run_attempt") != runtime["run_attempt"] \
                or run.get("head_sha") != runtime["master_sha"] \
                or run.get("path") != runtime["workflow_path"] \
                or run.get("event") != "workflow_dispatch":
            return {}
        for field in ("actor", "triggering_actor"):
            actor = run.get(field)
            if not isinstance(actor, dict) or actor.get("login") != "yohi" \
                    or actor.get("type") != "User" \
                    or type(actor.get("id")) is not int \
                    or actor["id"] != owner["id"]:
                return {}
        store = getattr(self, "store", None)
        if store is None:
            return {}
        state_head, state = store.load()
        row = state.get("batches", {}).get(batch_id)
        if not isinstance(row, dict) or row.get("status") not in {
            "MERGED", "PUBLISHED",
        }:
            return {}
        marker = row.get(
            "publication_dispatch"
            if row.get("status") == "MERGED"
            else "publication_dispatch_history",
        )
        if not isinstance(marker, dict):
            return {}
        control = knowledge_pipeline.load_live_control(self)
        if control.get("master_sha") != runtime.get("master_sha") \
                or control.get("epoch") != runtime.get("control_epoch"):
            return {}
        return {
            **runtime,
            "mode": "publication_reconciliation",
            "owner_verified": True,
            "owner_id": owner["id"],
            "approval_digest": approval,
            "batch_id": batch_id,
            "merge_sha": row.get("merge_sha"),
            "expected_dispatch_attempt": marker.get("attempt"),
            "state_head": state_head,
            **ids,
        }

    def publication_writers_absent(self, runtime):
        return self._operational_writers_absent(runtime)

    def _operational_writers_absent(self, runtime):
        # All repository runs are considered potentially writing here, including
        # legacy workflow groups. Do not cancel or modify any competing run.
        seen_self = False
        for status in ("queued", "in_progress", "requested", "waiting", "pending"):
            page = self._request(
                "GET", f"repos/{REPOSITORY}/actions/runs?status={status}&per_page=100&page=1",
            )
            if not isinstance(page, dict) or not isinstance(page.get("workflow_runs"), list) \
                    or type(page.get("total_count")) is not int \
                    or not 0 <= page["total_count"] <= 100 \
                    or len(page["workflow_runs"]) != page["total_count"]:
                return False
            for row in page["workflow_runs"]:
                if not isinstance(row, dict) or type(row.get("id")) is not int \
                        or row["id"] <= 0 or row.get("status") != status \
                        or not isinstance(row.get("repository"), dict) \
                        or row["repository"].get("full_name") != REPOSITORY:
                    return False
                if row["id"] != runtime["run_id"] or seen_self or status != "in_progress" \
                        or row.get("path") != runtime["workflow_path"] \
                        or row.get("head_sha") != runtime["master_sha"] \
                        or row.get("run_attempt") != runtime["run_attempt"]:
                    return False
                seen_self = True
        return seen_self

    def operational_reconciliation_evidence(self, row, runtime):
        """Prove terminal run and historical control, then absence of other runs."""
        if self.operational_reconciliation_runtime() != runtime:
            return None
        run = self.get_run(row["run_id"])
        attempt = run.get("run_attempt")
        conclusion = run.get("conclusion")
        workflow_id = _positive_env_int(self.env, "KNOWLEDGE_PIPELINE_WORKFLOW_ID")
        if run.get("status") != "completed" \
                or not isinstance(conclusion, str) \
                or conclusion not in knowledge_state.OPERATIONAL_TERMINAL_CONCLUSIONS \
                or type(attempt) is not int or attempt <= 0 \
                or workflow_id is None or run.get("workflow_id") != workflow_id \
                or run.get("path") != runtime["workflow_path"] \
                or run.get("head_branch") != "master" or run.get("head_sha") != row["master_sha"] \
                or run.get("event") not in {"schedule", "workflow_dispatch"}:
            return None
        for field in ("repository", "head_repository"):
            if not isinstance(run.get(field), dict) or run[field].get("full_name") != REPOSITORY:
                return None
        for field in ("created_at", "updated_at"):
            if not isinstance(run.get(field), str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", run[field],
            ):
                return None
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        updated = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
        if created > updated or not created.date().isoformat() <= row["day_utc"] <= updated.date().isoformat():
            return None
        blob = self.committed_workflow_blob_sha(row["master_sha"], knowledge_pipeline.CONTROL_PATH)
        raw = self._git_blob_bytes(blob)
        if not raw or len(raw) > knowledge_pipeline.MAX_CONTROL_BYTES \
                or knowledge_pipeline._git_blob_sha(raw) != blob:
            return None
        historical = knowledge_pipeline.validate_control(json.loads(
            raw.decode("utf-8", errors="strict"), object_pairs_hook=_strict_object,
        ))
        if historical["epoch"] != row["epoch"] or (
            historical["writer_authority"], historical["pipeline_mode"]
        ) != ("pipeline", "autonomous"):
            return None
        jobs = self.get_attempt_jobs(row["run_id"], attempt)["jobs"]
        if not jobs or any(not isinstance(job, dict) or job.get("status") != "completed" for job in jobs):
            return None
        if not any(job.get("name") == "curate" for job in jobs):
            return None
        # A rerun can change the latest attempt; require fresh terminal readback.
        if self.get_run(row["run_id"]) != run or not self._operational_writers_absent(runtime):
            return None
        return {"target_run_attempt": attempt, "target_conclusion": conclusion}

    def pipeline_snapshot(self):
        runtime = self._runtime_context
        if not isinstance(runtime, dict):
            runtime = self.runtime_context()
        if not isinstance(runtime, dict) or not isinstance(runtime.get("master_sha"), str) \
                or self._local_head() != runtime["master_sha"]:
            raise ValueError("pipeline_checkout_identity")

        import compass
        import generator
        import model_selection
        from knowledge_types import canonical

        sources, targets, practices = compass.load_registry(self.root)
        generation = generator.load_generation(targets, practices, root=self.root)
        audit = compass.read_json(self.root / "registry/audit.json")
        selection = compass.read_json(self.root / "registry/model-selection.json")
        model_selection.validate(selection)
        evidence = selection.get("evidence")
        if not isinstance(evidence, list):
            raise ValueError("pipeline_selection_evidence")

        registry_paths = (
            "registry/sources.json",
            "registry/targets.json",
            "registry/practices.json",
            "registry/generation.json",
            "registry/audit.json",
            "registry/model-selection.json",
            "registry/discovery.json",
        )
        registry_blobs = {
            path: self._git_blob(runtime["master_sha"], path)
            for path in registry_paths
        }
        registry_sha256 = hashlib.sha256(canonical(registry_blobs)).hexdigest()
        policy_blobs = {
            path: self._git_blob(runtime["master_sha"], path)
            for path in _POLICY_PATHS
        }
        policy_identity = hashlib.sha256(canonical(policy_blobs)).hexdigest()
        context_digest = hashlib.sha256(canonical({
            "registry_sha256": registry_sha256,
            "sources": sources,
            "targets": targets,
            "practices": practices,
            "generation": generation,
            "audit": audit,
            "selection_registry": selection,
            "control_epoch": runtime["control_epoch"],
        })).hexdigest()
        today = datetime.now(timezone.utc).date().isoformat()
        context = {
            "registry_sha256": registry_sha256,
            "sources": deepcopy(sources),
            "targets": deepcopy(targets),
            "practices": deepcopy(practices),
            "generation": generation,
            "audit": audit,
            "selection_registry": selection,
            "source_snapshots": {},
            "conflicts": [],
            "today_utc": today,
            "context_digest": context_digest,
            "policy_identity": policy_identity,
            "master_sha": runtime["master_sha"],
            "workflow_blob_sha": runtime["workflow_blob_sha"],
            "control_epoch": runtime["control_epoch"],
            "evidence": deepcopy(evidence),
            "candidate_contexts": {},
            "receipts": {},
        }
        if self.stage == "curate":
            if not isinstance(self.candidate_handoff_path, Path) \
                    or not isinstance(runtime, dict):
                raise ValueError("pipeline_handoff_unavailable")
            context["candidate_contexts"].update(
                _read_candidate_handoff(
                    self.candidate_handoff_path, context, runtime,
                ),
            )
        result = {
            "sources": list(sources.values()),
            "evidence": deepcopy(evidence),
            "observations": [],
            "context": context,
        }
        if not knowledge_pipeline.knowledge_batch.shared_context_complete(context):
            raise ValueError("pipeline_context_incomplete")
        self._pipeline_context = context
        return result

    def fetch_source(self, source, today_utc):
        """Fetch one trusted registry URL and return a bounded observation."""
        if not isinstance(source, dict) or not isinstance(source.get("url"), str):
            raise ValueError("github_source_identity")
        parsed = urlsplit(source["url"])
        if parsed.scheme != "https" or not parsed.hostname \
                or parsed.username is not None or parsed.password is not None:
            raise ValueError("github_source_url")
        if not isinstance(today_utc, str) \
                or re.fullmatch(r"\d{4}-\d{2}-\d{2}", today_utc) is None:
            raise ValueError("github_source_day")
        fetch_source = dict(source)
        fetch_source.setdefault("format", "html")
        try:
            raw, fmt, final_url = self._source_fetcher(
                fetch_source, {parsed.hostname},
            )
            if final_url != source["url"]:
                return {
                    "status": "INCOMPLETE",
                    "normalized_content": None,
                    "sha256": None,
                    "final_url": final_url if isinstance(final_url, str) else None,
                    "complete": False,
                    "error": "redirected_source",
                }
            content = compass.normalize(raw, fmt)
        except Exception as exc:
            return {
                "status": "UNAVAILABLE",
                "normalized_content": None,
                "sha256": None,
                "final_url": None,
                "complete": False,
                "error": compass.error_reason(exc),
            }
        source_hash = compass.digest(content)
        previous_hash = source.get("content_sha256")
        status = (
            "VERIFIED_UNCHANGED"
            if previous_hash == source_hash else "VERIFIED_CHANGED"
        )
        return {
            "status": status,
            "normalized_content": content,
            "sha256": source_hash,
            "final_url": source["url"],
            "complete": True,
            "error": None,
        }

    def _batch_pull_token(self, effect_guard):
        """Only the exact autonomous batch PR creation gets the scoped App token."""
        if self.env.get("KNOWLEDGE_BATCH_APP_CI") != "true":
            return None
        runtime = self._runtime_context
        if not isinstance(runtime, dict) or runtime.get("pipeline_mode") != "autonomous":
            return None
        token = self.env.get("KNOWLEDGE_BATCH_PR_TOKEN")
        if not callable(effect_guard) or not isinstance(token, str) or not token:
            raise ValueError("github_batch_app_token_unavailable")
        return token

    def create_batch_fenced(self, batch_id, base, branch, files, expected_tree, *, effect_guard):
        return self.create_batch(
            batch_id, base, branch, files, expected_tree, _effect_guard=effect_guard,
        )

    def create_batch(self, batch_id, base, branch, files, expected_tree, *, _effect_guard=None):
        """Create one immutable batch commit and its ordinary pull request."""
        pr_token = self._batch_pull_token(_effect_guard)

        def post(path, payload):
            if pr_token is not None and path == f"repos/{REPOSITORY}/pulls":
                def effect():
                    return self._counted_api("pull_request", "POST", lambda: self._default_api(
                        "POST", path, payload, observe_headers=self._observe_api_headers,
                        token=pr_token,
                    ))
            else:
                def effect():
                    return self._request("POST", path, payload)
            return _effect_guard(effect) if _effect_guard is not None else effect()

        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            raise ValueError("github_batch_id")
        self._checked_sha(base, "github_batch_base")
        if branch != f"knowledge-batches/{batch_id}":
            raise ValueError("github_batch_branch")
        normalized = knowledge_batch._checked_files(files)
        if normalized != files:
            raise ValueError("github_batch_files")
        file_digests = {
            path: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for path, content in normalized.items()
        }
        computed_tree = hashlib.sha256(canonical({
            "base": base,
            "files": file_digests,
        })).hexdigest()
        if expected_tree != computed_tree:
            raise ValueError("github_batch_tree_digest")
        if self.current_ref("master") != base:
            raise ValueError("github_batch_base_changed")
        full_ref = "refs/heads/" + branch
        existing_commit_sha = self.get_ref(full_ref)

        parent = self._request(
            "GET", f"repos/{REPOSITORY}/git/commits/{base}",
        )
        if not isinstance(parent, dict) or parent.get("sha") != base:
            raise ValueError("github_batch_base_commit")
        parent_tree = parent.get("tree") if isinstance(parent, dict) else None
        base_tree = parent_tree.get("sha") if isinstance(parent_tree, dict) else None
        self._checked_sha(base_tree, "github_batch_base_tree")
        entries = [
            {
                "path": path,
                "mode": "100644",
                "type": "blob",
                "content": content,
            }
            for path, content in normalized.items()
        ]
        tree = post(
            f"repos/{REPOSITORY}/git/trees",
            {"base_tree": base_tree, "tree": entries},
        )
        tree_sha = tree.get("sha") if isinstance(tree, dict) else None
        self._checked_sha(tree_sha, "github_batch_tree")
        if existing_commit_sha is not None:
            existing_commit = self._request(
                "GET",
                f"repos/{REPOSITORY}/git/commits/{existing_commit_sha}",
            )
            self._checked_sha(
                existing_commit.get("sha")
                if isinstance(existing_commit, dict) else None,
                "github_batch_existing_commit",
            )
            existing_tree = (
                existing_commit.get("tree")
                if isinstance(existing_commit, dict) else None
            )
            parents = (
                existing_commit.get("parents")
                if isinstance(existing_commit, dict) else None
            )
            if existing_commit["sha"] != existing_commit_sha \
                    or not isinstance(existing_tree, dict) \
                    or existing_tree.get("sha") != tree_sha \
                    or not isinstance(parents, list) or len(parents) != 1 \
                    or not isinstance(parents[0], dict) \
                    or parents[0].get("sha") != base \
                    or self.get_ref(full_ref) != existing_commit_sha:
                raise ValueError("github_batch_existing_commit")
            commit_sha = existing_commit_sha
        else:
            commit = post(
                f"repos/{REPOSITORY}/git/commits",
                {
                    "message": f"Prepare knowledge batch {batch_id[:12]}",
                    "tree": tree_sha,
                    "parents": [base],
                },
            )
            commit_sha = commit.get("sha") if isinstance(commit, dict) else None
            self._checked_sha(commit_sha, "github_batch_commit")
            parents = commit.get("parents")
            if not isinstance(commit.get("tree"), dict) \
                    or commit["tree"].get("sha") != tree_sha \
                    or not isinstance(parents, list) or len(parents) != 1 \
                    or not isinstance(parents[0], dict) \
                    or parents[0].get("sha") != base:
                raise ValueError("github_batch_commit_readback")

            created_ref = post(
                f"repos/{REPOSITORY}/git/refs",
                {"ref": full_ref, "sha": commit_sha},
            )
            obj = created_ref.get("object") if isinstance(created_ref, dict) else None
            if not isinstance(created_ref, dict) \
                    or created_ref.get("ref") != full_ref or not isinstance(obj, dict) \
                    or obj.get("type") != "commit" \
                    or obj.get("sha") != commit_sha:
                raise ValueError("github_batch_ref_readback")

        pr = post(
            f"repos/{REPOSITORY}/pulls",
            {
                "title": f"Knowledge batch {batch_id[:12]}",
                "body": (
                    "Automated, typed knowledge batch. "
                    "Requires the ordinary repository validation and merge path."
                ),
                "head": branch,
                "base": "master",
                "draft": False,
                "maintainer_can_modify": False,
            },
        )
        number = pr.get("number") if isinstance(pr, dict) else None
        head = pr.get("head") if isinstance(pr, dict) else None
        head_repo = head.get("repo") if isinstance(head, dict) else None
        base_info = pr.get("base") if isinstance(pr, dict) else None
        if type(number) is not int or number <= 0 \
                or pr.get("state") != "open" or pr.get("draft") is not False \
                or not isinstance(head, dict) or head.get("ref") != branch \
                or head.get("sha") != commit_sha \
                or not isinstance(head_repo, dict) \
                or head_repo.get("full_name") != REPOSITORY \
                or not isinstance(base_info, dict) \
                or base_info.get("ref") != "master" \
                or base_info.get("sha") != base:
            raise ValueError("github_batch_pr_readback")
        return {
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": commit_sha,
            "pr_number": number,
            "expected_tree": expected_tree,
            "files": normalized,
        }

    def _git_tree_entries(self, commit_sha):
        self._checked_sha(commit_sha, "github_batch_tree_commit")
        commit = self._request(
            "GET", f"repos/{REPOSITORY}/git/commits/{commit_sha}",
        )
        commit_tree = commit.get("tree") if isinstance(commit, dict) else None
        tree_sha = commit_tree.get("sha") if isinstance(commit_tree, dict) else None
        self._checked_sha(tree_sha, "github_batch_commit_tree")
        response = self._request(
            "GET", f"repos/{REPOSITORY}/git/trees/{tree_sha}?recursive=1",
        )
        entries = response.get("tree") if isinstance(response, dict) else None
        if not isinstance(entries, list) or response.get("truncated") is not False \
                or len(entries) > 100_000:
            raise ValueError("github_batch_tree_incomplete")
        result = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("github_batch_tree_entry")
            path = entry.get("path")
            if not isinstance(path, str) or not path or path.startswith("/") \
                    or "\\" in path or "\x00" in path \
                    or any(part in {"", ".", ".."} for part in path.split("/")):
                raise ValueError("github_batch_tree_path")
            kind, mode = entry.get("type"), entry.get("mode")
            if kind == "tree":
                if mode not in {"040000", "40000"}:
                    raise ValueError("github_batch_tree_mode")
                self._checked_sha(entry.get("sha"), "github_batch_tree_sha")
                continue
            if kind not in {"blob", "commit"} or mode not in {
                "100644", "100755", "120000", "160000",
            } or (mode == "160000") != (kind == "commit"):
                raise ValueError("github_batch_tree_mode")
            sha = self._checked_sha(
                entry.get("sha"), "github_batch_tree_blob_sha",
            )
            if path in result:
                raise ValueError("github_batch_tree_duplicate")
            result[path] = (mode, kind, sha)
        return result

    def _git_blob_bytes(self, blob_sha):
        self._checked_sha(blob_sha, "github_batch_blob_sha")
        blob = self._request(
            "GET", f"repos/{REPOSITORY}/git/blobs/{blob_sha}",
        )
        if not isinstance(blob, dict) or blob.get("sha") != blob_sha \
                or blob.get("encoding") != "base64" \
                or not isinstance(blob.get("content"), str):
            raise ValueError("github_batch_blob")
        try:
            content = base64.b64decode(
                blob["content"].replace("\n", "").replace("\r", ""),
                validate=True,
            )
        except (ValueError, base64.binascii.Error):
            raise ValueError("github_batch_blob_encoding") from None
        if type(blob.get("size")) is not int or blob["size"] != len(content) \
                or len(content) > knowledge_state.MAX_STATE_BYTES:
            raise ValueError("github_batch_blob_size")
        return content

    def _pull_for_batch(self, batch_id):
        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            raise ValueError("github_batch_id")
        branch = f"knowledge-batches/{batch_id}"
        query = urlencode({
            "state": "all",
            "head": "yohi:" + branch,
            "base": "master",
            "per_page": 100,
            "page": 1,
        })
        result = self._request(
            "GET", f"repos/{REPOSITORY}/pulls?{query}",
        )
        if not isinstance(result, list) or len(result) > 100 \
                or any(not isinstance(row, dict) for row in result):
            raise ValueError("github_batch_pull_page")
        if not result:
            return None
        if len(result) != 1:
            raise ValueError("github_batch_pull_ambiguous")
        pull = result[0]
        head = pull.get("head")
        head_repo = head.get("repo") if isinstance(head, dict) else None
        base = pull.get("base")
        base_repo = base.get("repo") if isinstance(base, dict) else None
        if type(pull.get("number")) is not int or pull["number"] <= 0 \
                or pull.get("state") != "open" or pull.get("draft") is not False \
                or not isinstance(head, dict) \
                or head.get("ref") != branch \
                or not isinstance(head_repo, dict) \
                or head_repo.get("full_name") != REPOSITORY \
                or not isinstance(base, dict) or base.get("ref") != "master" \
                or not isinstance(base_repo, dict) \
                or base_repo.get("full_name") != REPOSITORY:
            raise ValueError("github_batch_pull_identity")
        self._checked_sha(head.get("sha"), "github_batch_pull_head")
        self._checked_sha(base.get("sha"), "github_batch_pull_base")
        return pull

    def find_batch(self, batch_id):
        """Return the unique open batch PR if present; never infer from a branch alone."""
        return self.read_batch(batch_id)

    def read_batch(self, batch_id):
        """Reconstruct the exact allowlisted PR diff and validate its embedded receipt."""
        pull = self._pull_for_batch(batch_id)
        if pull is None:
            return None
        branch = f"knowledge-batches/{batch_id}"
        base = pull["base"]["sha"]
        head = pull["head"]["sha"]
        commit = self._request("GET", f"repos/{REPOSITORY}/git/commits/{head}")
        parents = commit.get("parents") if isinstance(commit, dict) else None
        if not isinstance(commit, dict) or commit.get("sha") != head \
                or not isinstance(parents, list) or len(parents) != 1 \
                or not isinstance(parents[0], dict) or parents[0].get("sha") != base:
            raise ValueError("github_batch_parent")
        base_tree = self._git_tree_entries(base)
        head_tree = self._git_tree_entries(head)
        changed_paths = {
            path for path in set(base_tree) | set(head_tree)
            if base_tree.get(path) != head_tree.get(path)
        }
        if not changed_paths or any(path not in head_tree for path in changed_paths):
            raise ValueError("github_batch_tree_deletion")
        files = {}
        total = 0
        for path in sorted(changed_paths):
            mode, kind, blob_sha = head_tree[path]
            if mode != "100644" or kind != "blob":
                raise ValueError("github_batch_file_type")
            body = self._git_blob_bytes(blob_sha)
            total += len(body)
            if total > knowledge_state.MAX_STATE_BYTES:
                raise ValueError("github_batch_size")
            try:
                files[path] = body.decode("utf-8", errors="strict")
            except UnicodeError:
                raise ValueError("github_batch_file_encoding") from None
        normalized = knowledge_batch._checked_files(files)
        if normalized != files:
            raise ValueError("github_batch_file_scope")
        receipt_path = f"adoptions/{batch_id}.json"
        receipt_text = normalized.get(receipt_path)
        if not isinstance(receipt_text, str):
            raise ValueError("github_batch_receipt_missing")
        try:
            receipt = json.loads(
                receipt_text, object_pairs_hook=_strict_object,
            )
        except (json.JSONDecodeError, TypeError, ValueError):
            raise ValueError("github_batch_receipt_json") from None
        if not isinstance(receipt, dict) or receipt.get("base") != base:
            raise ValueError("github_batch_receipt_base")
        file_digests = {
            path: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for path, content in normalized.items()
        }
        expected_tree = hashlib.sha256(canonical({
            "base": base,
            "files": file_digests,
        })).hexdigest()
        plan = {
            "schema_version": 1,
            "batch_id": batch_id,
            "base": base,
            "items": receipt.get("items"),
            "files": normalized,
            "file_digests": file_digests,
            "record_digests": receipt.get("record_digests"),
            "expected_tree": expected_tree,
            "policy_identity": receipt.get("policy_identity"),
            "control_epoch": receipt.get("control_epoch"),
        }
        try:
            checked = knowledge_batch._validate_plan(plan)
        except (TypeError, ValueError, KeyError):
            raise ValueError("github_batch_receipt_invalid") from None
        if receipt_text != canonical(receipt).decode("utf-8") + "\n":
            raise ValueError("github_batch_receipt_canonical")
        if self.current_ref(branch) != head:
            raise ValueError("github_batch_head_changed")
        return {
            "batch_id": batch_id,
            "base": base,
            "branch": branch,
            "head": head,
            "pr_number": pull["number"],
            "expected_tree": checked["expected_tree"],
            "files": checked["files"],
        }

    @staticmethod
    def _pull_run_matches(run, pull, workflow_id, branch, head, *, require_success=True):
        if not isinstance(run, dict) or run.get("workflow_id") != workflow_id \
                or run.get("path") != ".github/workflows/validate.yml" \
                or run.get("event") != "pull_request" \
                or run.get("head_branch") != branch \
                or run.get("head_sha") != head \
                or (require_success and (run.get("status") != "completed"
                                         or run.get("conclusion") != "success")) \
                or not isinstance(run.get("repository"), dict) \
                or run["repository"].get("full_name") != REPOSITORY \
                or not isinstance(run.get("head_repository"), dict) \
                or run["head_repository"].get("full_name") != REPOSITORY:
            return False
        pull_requests = run.get("pull_requests")
        if not isinstance(pull_requests, list) or len(pull_requests) != 1 \
                or not isinstance(pull_requests[0], dict):
            return False
        run_pull = pull_requests[0]
        run_head = run_pull.get("head")
        run_base = run_pull.get("base")
        expected_head = pull.get("head")
        expected_base = pull.get("base")
        return (
            isinstance(run_head, dict)
            and isinstance(run_base, dict)
            and run_head.get("ref") == branch
            and run_head.get("sha") == head
            and run_base.get("ref") == "master"
            and run_base.get("sha") == expected_base.get("sha")
            and expected_head.get("ref") == branch
            and expected_head.get("sha") == head
            and type(pull.get("number")) is int and pull["number"] > 0
            and run_pull.get("number") == pull["number"]
        )

    def validation_authority(self, plan):
        """Bind validation to the exact successful PR workflow run and attempt."""
        self._validation_denial_reason = "CI_EVIDENCE_UNAVAILABLE"
        if not isinstance(plan, dict):
            return None
        batch_id = plan.get("batch_id")
        base = plan.get("base")
        epoch = plan.get("control_epoch")
        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id) \
                or not isinstance(base, str) or not _GIT_SHA.fullmatch(base) \
                or type(epoch) is not int or epoch < 1:
            return None
        try:
            pull = self._pull_for_batch(batch_id)
            if not isinstance(pull, dict):
                return None
            branch = f"knowledge-batches/{batch_id}"
            head = pull.get("head", {}).get("sha")
            base_info = pull.get("base")
            number = pull.get("number")
            if pull.get("state") != "open" or pull.get("draft") is not False \
                    or pull.get("head", {}).get("ref") != branch \
                    or pull.get("head", {}).get("repo", {}).get("full_name") != REPOSITORY \
                    or not isinstance(base_info, dict) \
                    or base_info.get("ref") != "master" \
                    or base_info.get("sha") != base \
                    or base_info.get("repo", {}).get("full_name") != REPOSITORY \
                    or type(number) is not int or number <= 0 \
                    or not isinstance(head, str) or not _GIT_SHA.fullmatch(head):
                return None

            workflow_path = ".github/workflows/validate.yml"
            workflow = self._request(
                "GET",
                f"repos/{REPOSITORY}/actions/workflows/validate.yml",
            )
            workflow_id = workflow.get("id") if isinstance(workflow, dict) else None
            if type(workflow_id) is not int or workflow_id <= 0 \
                    or workflow.get("path") != workflow_path:
                return None
            workflow_blob_sha = self._git_blob(base, workflow_path)
            query = urlencode({
                "event": "pull_request",
                "branch": branch,
                "head_sha": head,
                "per_page": 100,
                "page": 1,
            })
            runs_page = self._request(
                "GET",
                f"repos/{REPOSITORY}/actions/workflows/{workflow_id}/runs?{query}",
            )
            runs = runs_page.get("workflow_runs") \
                if isinstance(runs_page, dict) else None
            if not isinstance(runs, list) \
                    or type(runs_page.get("total_count")) is not int \
                    or runs_page["total_count"] != len(runs):
                return None
            if not runs:
                self._validation_denial_reason = "CI_NOT_OBSERVED"
                return None
            if len(runs) != 1 or not self._pull_run_matches(
                runs[0], pull, workflow_id, branch, head, require_success=False,
            ):
                return None
            run_id = runs[0].get("id")
            run_attempt = runs[0].get("run_attempt")
            if type(run_id) is not int or run_id <= 0 \
                    or type(run_attempt) is not int or run_attempt <= 0:
                return None
            run = self.get_run(run_id)
            if run.get("run_attempt") != run_attempt \
                    or not self._pull_run_matches(
                        run, pull, workflow_id, branch, head, require_success=False,
                    ):
                return None
            # Diagnostics do not authorize CI, approval, rerun or merge.
            if not self._pull_run_matches(run, pull, workflow_id, branch, head):
                status, conclusion = run.get("status"), run.get("conclusion")
                if status == "action_required" or (status == "completed"
                                                     and conclusion == "action_required"):
                    self._validation_denial_reason = "CI_APPROVAL_REQUIRED"
                elif status in {"queued", "in_progress", "waiting", "pending", "requested"}:
                    self._validation_denial_reason = "CI_WAIT"
                elif status == "completed" and conclusion == "failure":
                    self._validation_denial_reason = "CI_FAILURE"
                elif status == "completed" and conclusion in {"cancelled", "timed_out", "stale",
                                                              "skipped", "neutral"}:
                    self._validation_denial_reason = "CI_TERMINAL_NON_SUCCESS"
                return None
            jobs = self.get_attempt_jobs(run_id, run_attempt)
            selected_jobs = [
                job for job in jobs["jobs"] if job.get("name") == "test"
            ]
            if jobs["total_count"] != 1 or len(selected_jobs) != 1 \
                    or selected_jobs[0].get("status") != "completed" \
                    or selected_jobs[0].get("conclusion") != "success":
                return None
            job_id = selected_jobs[0].get("id")
            if type(job_id) is not int or job_id <= 0:
                return None
            if self.current_ref("master") != base \
                    or self.current_ref(branch) != head:
                return None

            configured_receipt = self.receipt_authority()
            if not isinstance(configured_receipt, dict):
                return None
            receipt = deepcopy(configured_receipt)
            runtime = self._runtime_context
            pipeline_blob = (
                runtime.get("workflow_blob_sha")
                if isinstance(runtime, dict)
                and runtime.get("master_sha") == base
                else self._git_blob(
                    base, ".github/workflows/knowledge-pipeline.yml",
                )
            )
            receipt.update({
                "repository": REPOSITORY,
                "master_sha": base,
                "workflow_path": ".github/workflows/knowledge-pipeline.yml",
                "workflow_blob_sha": pipeline_blob,
                "control_epoch": epoch,
            })
            knowledge_state.validate_receipt_authority(receipt)
            authority = {
                "receipt": receipt,
                "validation": {
                    "repository": REPOSITORY,
                    "workflow_path": workflow_path,
                    "workflow_blob_sha": workflow_blob_sha,
                    "run_id": run_id,
                    "run_attempt": run_attempt,
                    "job_id": job_id,
                    "control_epoch": epoch,
                    "master_sha": base,
                },
            }
            self._validation_authorities[batch_id] = deepcopy(authority)
            self._validation_denial_reason = None
            return authority
        except (KeyError, TypeError, ValueError, GitHubAPIError):
            return None

    def _effective_required_checks(self):
        """Read active rules for master using Metadata read, not Administration.

        Normalize status-check rules from every applicable ruleset into the
        existing check evidence contract. Never substitute an observed CI run
        for an enforced requirement.
        """
        required = {}
        seen = set()
        pull_request_required = False
        for page in range(1, 11):
            rows = self._request(
                "GET", f"repos/{REPOSITORY}/rules/branches/master?per_page=100&page={page}",
            )
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError("github_branch_rules_shape")
            for rule in rows:
                if not isinstance(rule, dict) or not isinstance(rule.get("type"), str) \
                        or not rule["type"] \
                        or type(rule.get("ruleset_id")) is not int or rule["ruleset_id"] <= 0 \
                        or rule.get("ruleset_source_type") not in ("Repository", "Organization", "Enterprise") \
                        or not isinstance(rule.get("ruleset_source"), str) \
                        or not rule["ruleset_source"]:
                    raise ValueError("github_branch_rules_shape")
                identity = (rule["ruleset_source_type"], rule["ruleset_source"],
                            rule["ruleset_id"], rule["type"])
                if identity in seen:
                    raise ValueError("github_branch_rules_duplicate")
                seen.add(identity)
                if rule["type"] == "pull_request":
                    pull_request_required = True
                if rule["type"] != "required_status_checks":
                    continue
                parameters = rule.get("parameters")
                checks = parameters.get("required_status_checks") if isinstance(parameters, dict) else None
                if not isinstance(checks, list) or not checks or len(checks) > 100 \
                        or type(parameters.get("strict_required_status_checks_policy")) is not bool:
                    raise ValueError("github_branch_rules_checks")
                for check in checks:
                    if not isinstance(check, dict):
                        raise ValueError("github_branch_rules_checks")
                    name = check.get("context")
                    app_id = check.get("integration_id")
                    if not isinstance(name, str) or not name.strip() or name != name.strip() \
                            or app_id is not None and (type(app_id) is not int or app_id <= 0):
                        raise ValueError("github_branch_rules_checks")
                    if name in required and required[name] != app_id:
                        raise ValueError("github_required_checks_ambiguous")
                    required[name] = app_id
                    if len(required) > 100:
                        raise ValueError("github_branch_rules_checks")
            if len(rows) < 100:
                break
        else:
            raise ValueError("github_branch_rules_incomplete")
        if not pull_request_required:
            raise ValueError("github_branch_rules_pull_request_required")
        if not required:
            raise ValueError("github_required_checks_empty")
        if required.get("test") != _GITHUB_APP_ID:
            raise ValueError("github_branch_rules_trusted_test_required")
        return {"required_status_checks": {
            "contexts": [],
            "checks": [{"context": name, "app_id": app_id}
                       for name, app_id in sorted(required.items())],
        }}

    def _required_check_results(self, head, protection):
        required_status = protection.get("required_status_checks") \
            if isinstance(protection, dict) else None
        contexts = required_status.get("contexts") \
            if isinstance(required_status, dict) else None
        checks = required_status.get("checks") \
            if isinstance(required_status, dict) else None
        if not isinstance(contexts, list) or not isinstance(checks, list) \
                or len(contexts) > 100 or len(checks) > 100:
            raise ValueError("github_required_checks")
        required = {}
        for name in contexts:
            if not isinstance(name, str) or not name:
                raise ValueError("github_required_checks")
            required[name] = None
        for check in checks:
            if not isinstance(check, dict):
                raise ValueError("github_required_checks")
            name = check.get("context")
            app_id = check.get("app_id")
            if not isinstance(name, str) or not name \
                    or app_id is not None and (
                        type(app_id) is not int or app_id <= 0
                    ):
                raise ValueError("github_required_checks")
            if name in required and required[name] not in {None, app_id}:
                raise ValueError("github_required_checks_ambiguous")
            required[name] = app_id
        if not required:
            raise ValueError("github_required_checks_empty")

        check_runs = []
        total_count = None
        for page in range(1, 11):
            result = self._request(
                "GET",
                f"repos/{REPOSITORY}/commits/{head}/check-runs"
                f"?per_page=100&page={page}",
            )
            rows = result.get("check_runs") if isinstance(result, dict) else None
            count = result.get("total_count") if isinstance(result, dict) else None
            if not isinstance(rows, list) or type(count) is not int \
                    or count < 0 or len(rows) > 100:
                raise ValueError("github_check_runs_shape")
            if total_count is None:
                total_count = count
                if total_count > 1000:
                    raise ValueError("github_check_runs_limit")
            elif total_count != count:
                raise ValueError("github_check_runs_changed")
            if any(not isinstance(row, dict) for row in rows):
                raise ValueError("github_check_runs_shape")
            check_runs.extend(rows)
            if len(check_runs) > total_count:
                raise ValueError("github_check_runs_count")
            if len(check_runs) == total_count:
                break
            if not rows:
                raise ValueError("github_check_runs_incomplete")
        else:
            raise ValueError("github_check_runs_incomplete")

        status = self._request(
            "GET", f"repos/{REPOSITORY}/commits/{head}/status",
        )
        statuses = status.get("statuses") if isinstance(status, dict) else None
        if not isinstance(statuses, list) or status.get("sha") != head \
                or type(status.get("total_count")) is not int \
                or status["total_count"] != len(statuses) \
                or any(not isinstance(row, dict) for row in statuses):
            raise ValueError("github_status_shape")

        runs = {}
        for name, app_id in sorted(required.items()):
            matching_runs = []
            if app_id is not None or not any(
                isinstance(row, dict) and row.get("context") == name
                for row in statuses
            ):
                matching_runs = [
                    row for row in check_runs
                    if row.get("name") == name and row.get("head_sha") == head
                    and (
                        app_id is None
                        or isinstance(row.get("app"), dict)
                        and row["app"].get("id") == app_id
                    )
                ]
            if matching_runs:
                if len(matching_runs) != 1:
                    raise ValueError("github_required_check_ambiguous")
                check = matching_runs[0]
                conclusion = check.get("conclusion")
                if check.get("status") != "completed":
                    conclusion = "pending"
                runs[name] = {
                    "head_sha": head,
                    "conclusion": conclusion,
                }
                continue
            matching_statuses = [
                row for row in statuses
                if row.get("context") == name
            ]
            if app_id is not None or len(matching_statuses) != 1:
                raise ValueError("github_required_check_missing")
            runs[name] = {
                "head_sha": head,
                "conclusion": (
                    "success"
                    if matching_statuses[0].get("state") == "success"
                    else "pending"
                ),
            }
        return {
            "head_sha": head,
            "required": sorted(required),
            "runs": runs,
        }

    def validation_snapshot(self, batch_id, base, head, authority):
        """Read and bind current PR checks, trusted context, and exact trees."""
        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            raise ValueError("github_validation_batch")
        self._checked_sha(base, "github_validation_base")
        self._checked_sha(head, "github_validation_head")
        if isinstance(authority, tuple) and len(authority) == 2:
            authority = {"receipt": authority[0], "validation": authority[1]}
        try:
            receipt_authority, validation = knowledge_batch._validation_authority(
                {
                    "schema_version": 1,
                    "batch_id": batch_id,
                    "base": base,
                    "policy_identity": authority["receipt"]["workflow_blob_sha"],
                    "control_epoch": authority["validation"]["control_epoch"],
                    "files": {
                        f"adoptions/{batch_id}.json":
                            canonical({"schema_version": 1}).decode("utf-8") + "\n",
                    },
                    "file_digests": {},
                    "expected_tree": "0" * 64,
                    "items": [],
                    "record_digests": {},
                },
                base,
                authority,
            )
        except (KeyError, TypeError, ValueError):
            # Validate the authority's exact field contract independently of a
            # candidate plan; the batch validator performs full plan binding.
            if not isinstance(authority, dict) \
                    or set(authority) != {"receipt", "validation"}:
                raise ValueError("github_validation_authority") from None
            receipt_authority = authority["receipt"]
            validation = authority["validation"]
            try:
                knowledge_state.validate_receipt_authority(receipt_authority)
            except (KeyError, TypeError, ValueError):
                raise ValueError("github_validation_authority") from None
            required_validation_fields = {
                "repository", "workflow_path", "workflow_blob_sha", "run_id",
                "run_attempt", "job_id", "control_epoch", "master_sha",
            }
            if not isinstance(validation, dict) \
                    or set(validation) != required_validation_fields \
                    or validation.get("repository") != REPOSITORY \
                    or validation.get("workflow_path") \
                    != ".github/workflows/validate.yml" \
                    or validation.get("master_sha") != base \
                    or type(validation.get("control_epoch")) is not int \
                    or any(
                        type(validation.get(name)) is not int
                        or validation[name] <= 0
                        for name in ("run_id", "run_attempt", "job_id")
                    ):
                raise ValueError("github_validation_authority") from None

        if validation["master_sha"] != base \
                or receipt_authority["master_sha"] != base \
                or receipt_authority["control_epoch"] \
                != validation["control_epoch"]:
            raise ValueError("github_validation_authority_mismatch")
        branch = f"knowledge-batches/{batch_id}"
        if self.current_control_epoch() != validation["control_epoch"] \
                or self.current_ref("master") != base \
                or self.current_ref(branch) != head:
            raise ValueError("github_validation_ref_changed")

        prepared = self.read_batch(batch_id)
        if not isinstance(prepared, dict) \
                or prepared.get("batch_id") != batch_id \
                or prepared.get("base") != base \
                or prepared.get("head") != head \
                or prepared.get("branch") != branch \
                or type(prepared.get("pr_number")) is not int \
                or not isinstance(prepared.get("files"), dict):
            raise ValueError("github_validation_batch_changed")
        try:
            pull = self._request(
                "GET", f"repos/{REPOSITORY}/pulls/{prepared['pr_number']}",
            )
        except Exception:
            raise ValueError("github_validation_pull_unavailable") from None
        pull_head = pull.get("head") if isinstance(pull, dict) else None
        pull_base = pull.get("base") if isinstance(pull, dict) else None
        if not isinstance(pull, dict) \
                or pull.get("number") != prepared["pr_number"] \
                or pull.get("state") != "open" or pull.get("draft") is not False \
                or not isinstance(pull_head, dict) \
                or pull_head.get("ref") != branch or pull_head.get("sha") != head \
                or not isinstance(pull_head.get("repo"), dict) \
                or pull_head["repo"].get("full_name") != REPOSITORY \
                or not isinstance(pull_base, dict) \
                or pull_base.get("ref") != "master" or pull_base.get("sha") != base \
                or not isinstance(pull_base.get("repo"), dict) \
                or pull_base["repo"].get("full_name") != REPOSITORY:
            raise ValueError("github_validation_pull_identity")

        workflow_path = validation["workflow_path"]
        workflow = self._request(
            "GET",
            f"repos/{REPOSITORY}/actions/workflows/validate.yml",
        )
        workflow_id = workflow.get("id") if isinstance(workflow, dict) else None
        if type(workflow_id) is not int or workflow_id <= 0 \
                or workflow.get("path") != workflow_path \
                or self._git_blob(base, workflow_path) \
                != validation["workflow_blob_sha"]:
            raise ValueError("github_validation_workflow_identity")
        run = self.get_run(validation["run_id"])
        if run.get("run_attempt") != validation["run_attempt"] \
                or not self._pull_run_matches(
                    run, pull, workflow_id, branch, head,
                ):
            raise ValueError("github_validation_run_identity")
        jobs = self.get_attempt_jobs(
            validation["run_id"], validation["run_attempt"],
        )
        selected_jobs = [
            job for job in jobs["jobs"]
            if job.get("name") == "test" and job.get("id") == validation["job_id"]
        ]
        if jobs["total_count"] != 1 or len(selected_jobs) != 1 \
                or selected_jobs[0].get("status") != "completed" \
                or selected_jobs[0].get("conclusion") != "success":
            raise ValueError("github_validation_job_identity")

        protection = self._effective_required_checks()
        checks = self._required_check_results(head, protection)
        # validation_snapshot is also re-read immediately before merge. A
        # pending/failed required check on that fresh read must deny the write.
        if any(checks["runs"][name]["conclusion"] != "success"
               for name in checks["required"]):
            raise ValueError("github_required_checks_pending")
        tree = knowledge_batch._checked_files(prepared["files"])
        if tree != prepared["files"]:
            raise ValueError("github_validation_tree")
        base_tree = self._git_tree_entries(base)
        head_tree = self._git_tree_entries(head)

        try:
            state_head, state = self.store.load()
            del state_head
        except Exception:
            raise ValueError("github_validation_state") from None
        stored_batch = state.get("batches", {}).get(batch_id) \
            if isinstance(state, dict) else None
        pipeline_context = self._pipeline_context
        if not isinstance(pipeline_context, dict) \
                or not knowledge_batch.shared_context_complete(pipeline_context) \
                or pipeline_context.get("master_sha") != base \
                or pipeline_context.get("control_epoch") \
                != validation["control_epoch"]:
            raise ValueError("github_validation_context")
        if not isinstance(stored_batch, dict) \
                or stored_batch.get("status") not in {"BATCHED", "PREPARED"} \
                or stored_batch.get("base") != base \
                or stored_batch.get("head") != head \
                or stored_batch.get("branch") != branch \
                or stored_batch.get("pr_number") != prepared["pr_number"] \
                or stored_batch.get("expected_tree") != prepared["expected_tree"] \
                or stored_batch.get("policy_identity") \
                != pipeline_context.get("policy_identity"):
            raise ValueError("github_validation_state_identity")
        receipt_path = f"adoptions/{batch_id}.json"
        receipt_text = tree.get(receipt_path)
        try:
            receipt = json.loads(
                receipt_text, object_pairs_hook=_strict_object,
            )
        except (TypeError, json.JSONDecodeError, ValueError):
            raise ValueError("github_validation_receipt") from None
        if not isinstance(receipt, dict) \
                or receipt_text != canonical(receipt).decode("utf-8") + "\n" \
                or receipt.get("kind") != "KNOWLEDGE_BATCH" \
                or receipt.get("batch_id") != batch_id \
                or receipt.get("base") != base \
                or receipt.get("control_epoch") != validation["control_epoch"]:
            raise ValueError("github_validation_receipt_identity")
        items = receipt.get("items")
        state_candidates = state.get("candidates")
        candidate_contexts = pipeline_context.get("candidate_contexts")
        if not isinstance(items, list) or not items \
                or not isinstance(state_candidates, dict) \
                or not isinstance(candidate_contexts, dict):
            raise ValueError("github_validation_contexts")
        contexts = {}
        for item in items:
            if not isinstance(item, dict) \
                    or not isinstance(item.get("candidate_id"), str):
                raise ValueError("github_validation_item")
            candidate_id = item["candidate_id"]
            candidate = item.get("candidate")
            persisted = state_candidates.get(candidate_id)
            binding = candidate_contexts.get(candidate_id)
            if not isinstance(candidate, dict) or not isinstance(persisted, dict) \
                    or persisted.get("state") != "BATCHED" \
                    or revision_digest(persisted) != item.get("revision_digest") \
                    or not isinstance(binding, dict):
                raise ValueError("github_validation_candidate")
            expected_bindings = {
                "evidence_digest": item.get("evidence_digest"),
                "context_digest": item.get("context_digest"),
                "policy_identity": item.get("policy_identity"),
                "master_sha": item.get("receipt_master_sha"),
                "workflow_blob_sha": item.get("receipt_workflow_blob_sha"),
                "control_epoch": validation["control_epoch"],
            }
            if any(binding.get(key) != value
                   for key, value in expected_bindings.items()):
                raise ValueError("github_validation_candidate_binding")
            contexts[candidate_id] = {
                **deepcopy(binding),
                "candidate_state": "BATCHED",
            }
        shared_context = {
            key: deepcopy(pipeline_context[key])
            for key in knowledge_batch._SHARED_CONTEXT_FIELDS
        }
        if not knowledge_batch.shared_context_complete(shared_context) \
                or shared_context.get("policy_identity") \
                != receipt.get("policy_identity") \
                or shared_context.get("master_sha") != base \
                or shared_context.get("control_epoch") \
                != validation["control_epoch"]:
            raise ValueError("github_validation_shared_context")
        if self.current_control_epoch() != validation["control_epoch"] \
                or self.current_ref("master") != base \
                or self.current_ref(branch) != head:
            raise ValueError("github_validation_ref_changed")
        return {
            "master_sha": base,
            "base": base,
            "head": head,
            "branch": branch,
            "protected": True,
            "checks": checks,
            "run": {
                "repository": validation["repository"],
                "workflow_path": workflow_path,
                "workflow_blob_sha": validation["workflow_blob_sha"],
                "run_id": validation["run_id"],
                "run_attempt": validation["run_attempt"],
                "job_id": validation["job_id"],
                "control_epoch": validation["control_epoch"],
                "master_sha": base,
                "event": "pull_request",
                "branch": branch,
                "status": "completed",
                "conclusion": "success",
            },
            "tree": tree,
            "base_tree": base_tree,
            "head_tree": head_tree,
            "shared_context": shared_context,
            "contexts": contexts,
        }

    def merge_batch(self, batch_id, base, head, validated):
        """Merge only the exact prepared head after rechecking trusted CI."""
        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            raise ValueError("github_merge_batch")
        self._checked_sha(base, "github_merge_base")
        self._checked_sha(head, "github_merge_head")
        expected_branch = f"knowledge-batches/{batch_id}"
        validation_fields = {
            "valid", "status", "batch_id", "base", "head", "branch",
            "expected_tree", "record_digests",
        }
        if not isinstance(validated, dict) \
                or set(validated) != validation_fields \
                or validated.get("valid") is not True \
                or validated.get("status") != "VALIDATED" \
                or validated.get("batch_id") != batch_id \
                or validated.get("base") != base \
                or validated.get("head") != head \
                or validated.get("branch") != expected_branch \
                or not isinstance(validated.get("expected_tree"), str) \
                or not knowledge_state.SHA256_RE.fullmatch(
                    validated["expected_tree"],
                ) \
                or not isinstance(validated.get("record_digests"), dict):
            raise ValueError("github_merge_validation")

        try:
            _state_head, state = self.store.load()
        except Exception:
            raise ValueError("github_merge_state") from None
        batches = state.get("batches") if isinstance(state, dict) else None
        row = batches.get(batch_id) if isinstance(batches, dict) else None
        if not isinstance(row, dict) \
                or row.get("status") != "PREPARED" \
                or row.get("base") != base \
                or row.get("branch") != expected_branch \
                or row.get("head") != head \
                or type(row.get("pr_number")) is not int \
                or row["pr_number"] <= 0 \
                or row.get("expected_tree") != validated["expected_tree"] \
                or row.get("record_digests") != validated["record_digests"] \
                or type(row.get("control_epoch")) is not int \
                or row["control_epoch"] < 1:
            raise ValueError("github_merge_state_identity")

        authority = self._validation_authorities.get(batch_id)
        if not isinstance(authority, dict):
            raise ValueError("github_merge_authority")
        try:
            receipt_authority = authority["receipt"]
            validation_authority = authority["validation"]
            knowledge_state.validate_receipt_authority(receipt_authority)
        except (KeyError, TypeError, ValueError):
            raise ValueError("github_merge_authority") from None
        if not isinstance(validation_authority, dict) \
                or validation_authority.get("repository") != REPOSITORY \
                or validation_authority.get("workflow_path") \
                != ".github/workflows/validate.yml" \
                or validation_authority.get("master_sha") != base \
                or validation_authority.get("control_epoch") \
                != row["control_epoch"] \
                or receipt_authority.get("master_sha") != base \
                or receipt_authority.get("control_epoch") \
                != row["control_epoch"]:
            raise ValueError("github_merge_authority_identity")

        if self.current_control_epoch() != row["control_epoch"] \
                or self.current_ref("master") != base \
                or self.current_ref(expected_branch) != head:
            raise ValueError("github_merge_ref_changed")
        pull = self._pull_for_batch(batch_id)
        if not isinstance(pull, dict) \
                or pull.get("number") != row["pr_number"] \
                or pull.get("state") != "open" \
                or pull.get("draft") is not False \
                or pull.get("head", {}).get("ref") != expected_branch \
                or pull.get("head", {}).get("sha") != head \
                or pull.get("base", {}).get("ref") != "master" \
                or pull.get("base", {}).get("sha") != base:
            raise ValueError("github_merge_pull_identity")
        prepared = self.read_batch(batch_id)
        if not isinstance(prepared, dict) \
                or prepared.get("batch_id") != batch_id \
                or prepared.get("base") != base \
                or prepared.get("branch") != expected_branch \
                or prepared.get("head") != head \
                or prepared.get("pr_number") != row["pr_number"] \
                or prepared.get("expected_tree") != row["expected_tree"]:
            raise ValueError("github_merge_batch_changed")
        snapshot = self.validation_snapshot(
            batch_id, base, head, authority,
        )
        if not isinstance(snapshot, dict) \
                or snapshot.get("protected") is not True \
                or snapshot.get("base") != base \
                or snapshot.get("head") != head \
                or snapshot.get("branch") != expected_branch:
            raise ValueError("github_merge_validation_stale")
        if self.current_control_epoch() != row["control_epoch"] \
                or self.current_ref("master") != base \
                or self.current_ref(expected_branch) != head:
            raise ValueError("github_merge_ref_changed")

        result = self._request(
            "PUT",
            f"repos/{REPOSITORY}/pulls/{row['pr_number']}/merge",
            {"sha": head, "merge_method": "merge"},
        )
        merge_sha = result.get("sha") if isinstance(result, dict) else None
        if not isinstance(result, dict) or result.get("merged") is not True \
                or not isinstance(result.get("message"), str) \
                or not result["message"] \
                or not isinstance(merge_sha, str) \
                or not _GIT_SHA.fullmatch(merge_sha):
            raise ValueError("github_merge_response")
        return {"merged": True, "merge_sha": merge_sha}

    def replan_snapshot(self, batch_id, current_base):
        """Read-only current context for stale recovery, never reuse stale receipts."""
        self._checked_sha(current_base, "github_replan_master")
        _, state = self.store.load()
        knowledge_state.validate_state(state)
        batch = state["batches"].get(batch_id)
        if not isinstance(batch, dict) or batch.get("status") != "PREPARED" \
                or batch.get("base") == current_base or self.current_ref("master") != current_base:
            raise ValueError("github_replan_identity")
        # Reuse the current stage's verified snapshot without replacing its
        # observation/receipt context or re-reading the handoff.
        context = self._pipeline_context
        if not knowledge_batch.shared_context_complete(context) \
                or context.get("master_sha") != current_base \
                or self.current_ref("master") != current_base:
            raise ValueError("github_replan_context")
        # Old-base receipts cannot be current adoption evidence. This adapter
        # does not claim a complete current authenticated candidate set.
        return {"base": current_base, "control_epoch": context["control_epoch"],
                "policy_identity": context["policy_identity"], "items": {}}

    def closed_unmerged_batch(self, batch, current_base):
        """Read-only proof for explicitly abandoned PREPARED maintenance batches."""
        batch_id = batch["batch_id"]
        branch = f"knowledge-batches/{batch_id}"
        old_base, head, number = batch["base"], batch["head"], batch["pr_number"]
        self._checked_sha(current_base, "github_retirement_master")
        self._checked_sha(old_base, "github_retirement_base")
        self._checked_sha(head, "github_retirement_head")
        self._positive_id(number, "github_retirement_pr")
        if old_base == current_base or self.current_ref("master") != current_base:
            return None
        if self.canonical_merge(batch_id) != {"status": "NOT_MERGED"}:
            return None
        # No fast-forward, squash adoption receipt, or unrelated ancestry.
        comparison = self._request(
            "GET", f"repos/{REPOSITORY}/compare/{head}...{current_base}",
        )
        if (not isinstance(comparison, dict) or comparison.get("status") != "diverged"
                or not isinstance(comparison.get("merge_base_commit"), dict)
                or comparison["merge_base_commit"].get("sha") != old_base):
            return None
        if f"adoptions/{batch_id}.json" in self._git_tree_entries(current_base):
            return None
        pull = self._request("GET", f"repos/{REPOSITORY}/pulls/{number}")
        if (not isinstance(pull, dict) or pull.get("number") != number
                or pull.get("state") != "closed" or pull.get("merged") is not False
                or "merged_at" not in pull or pull["merged_at"] is not None):
            return None
        for field, ref in (("head", branch), ("base", "master")):
            side = pull.get(field)
            if (not isinstance(side, dict) or side.get("ref") != ref
                    or not isinstance(side.get("repo"), dict)
                    or side["repo"].get("full_name") != REPOSITORY):
                return None
        if (pull["head"].get("sha") != head or self.current_ref(branch) is not None
                or self.current_ref("master") != current_base):
            return None
        return {
            "master_sha": current_base, "pr_number": number, "head": head,
            "reason": "owner_closed_unmerged_branch_deleted",
        }

    def owner_retirement_approval(self, batch, current_base):
        """Read exact Owner approval from the abandoned PR's conversation.

        An execution actor, PR author, closed state, or arbitrary text is
        never approval. Full bounded listing and fresh individual readback
        are required. This is a read-only operation.
        """
        try:
            expected = knowledge_state.retirement_approval_text(batch, current_base)
        except Exception:
            return None
        return self._owner_batch_approval(batch, expected)

    def owner_semantic_recovery_approval(self, batch, current_base):
        """Read an exact Owner approval for semantic-batch recovery."""
        try:
            expected = knowledge_state.semantic_recovery_approval_text(
                batch, current_base,
            )
        except Exception:
            return None
        return self._owner_batch_approval(batch, expected)

    def semantic_recovery_reservations(
        self, batch, state, current_master, control_epoch,
    ):
        """Authenticate only the consumed reservation pinned by each batch item."""
        try:
            runtime = self._runtime_context
            if not isinstance(runtime, dict) \
                    or runtime.get("master_sha") != current_master \
                    or runtime.get("control_epoch") != control_epoch:
                return None
            configured = self.receipt_authority()
            if not isinstance(configured, dict):
                return None
            authority = {
                **configured,
                "master_sha": current_master,
                "workflow_blob_sha": runtime["workflow_blob_sha"],
                "control_epoch": control_epoch,
            }
            knowledge_state.validate_receipt_authority(authority)
            items = batch.get("items") if isinstance(batch, dict) else None
            candidates = state.get("candidates") if isinstance(state, dict) else None
            attempts = state.get("attempts") if isinstance(state, dict) else None
            if not isinstance(items, list) or not items \
                    or not isinstance(candidates, dict) or not isinstance(attempts, dict):
                return None
            result = {}
            seen = set()
            for item in items:
                if not isinstance(item, dict) or item.get("decision_kind") != "CURATOR":
                    return None
                candidate_id = item.get("candidate_id")
                candidate = knowledge_state.validate_candidate(candidates.get(candidate_id))
                pointer = item.get("receipt_pointer")
                if candidate["candidate_id"] != candidate_id \
                        or revision_digest(candidate) != item.get("revision_digest") \
                        or candidate_id in result \
                        or not isinstance(pointer, dict):
                    return None
                receipt = knowledge_state._read_bound_receipt(
                    pointer, self, authority,
                )
                reservation_id = receipt.get("reservation_id")
                if (receipt.get("kind") != "CURATOR"
                        or receipt.get("candidate_id") != candidate_id
                        or receipt.get("revision_digest") != item.get("revision_digest")
                        or receipt.get("evidence_digest") != item.get("evidence_digest")
                        or receipt.get("context_digest") != item.get("context_digest")
                        or receipt.get("policy_identity") != item.get("policy_identity")
                        or receipt.get("master_sha") != item.get("receipt_master_sha")
                        or receipt.get("workflow_blob_sha")
                        != item.get("receipt_workflow_blob_sha")
                        or receipt.get("control_epoch") != batch.get("control_epoch")
                        or not isinstance(reservation_id, str)
                        or not knowledge_state.SHA256_RE.fullmatch(reservation_id)
                        or reservation_id in seen):
                    return None
                attempt = attempts.get(reservation_id)
                if (not isinstance(attempt, dict)
                        or attempt.get("reservation_id") != reservation_id
                        or attempt.get("candidate_id") != candidate_id
                        or attempt.get("kind") != "curator"
                        or attempt.get("status") != "CONSUMED"
                        or attempt.get("provider") != receipt.get("provider")
                        or attempt.get("model") != receipt.get("model")):
                    return None
                context = {
                    "master_sha": current_master,
                    "workflow_blob_sha": runtime["workflow_blob_sha"],
                    "control_epoch": control_epoch,
                    "context_digest": item["context_digest"],
                    "policy_identity": item["policy_identity"],
                    "evidence_digest": item["evidence_digest"],
                    "reservation_id": reservation_id,
                    "verified_evidence": candidate["evidence"],
                }
                authenticated = knowledge_state.recover_receipt_with_pointer(
                    candidate, reservation_id, context, self, authority,
                    reservation=attempt,
                )
                if (not isinstance(authenticated, dict)
                        or authenticated.get("status")
                        not in {"AUTHENTICATED", "STALE_AUTHENTICATED"}
                        or authenticated.get("pointer") != pointer
                        or authenticated.get("receipt") != receipt):
                    return None
                result[candidate_id] = [reservation_id]
                seen.add(reservation_id)
            return result
        except (KeyError, TypeError, ValueError):
            return None

    def _owner_batch_approval(self, batch, expected):
        """Authenticate an exact Owner comment on the batch's PR."""
        try:
            issue = batch["pr_number"]
            repository = self._request("GET", f"repos/{REPOSITORY}")
            owner = repository.get("owner") if isinstance(repository, dict) else None
            if not isinstance(repository, dict) or repository.get("full_name") != REPOSITORY \
                    or not isinstance(owner, dict) or owner.get("login") != "yohi" \
                    or owner.get("type") != "User" or type(owner.get("id")) is not int \
                    or owner["id"] <= 0:
                return None

            def authentic(comment):
                user = comment.get("user") if isinstance(comment, dict) else None
                return (isinstance(comment, dict)
                        and type(comment.get("id")) is int and comment["id"] > 0
                        and comment.get("issue_url") == self._issue_api_url(issue)
                        and comment.get("body") == expected
                        and isinstance(user, dict) and type(user.get("id")) is int
                        and user["id"] == owner["id"] and user.get("login") == owner["login"]
                        and user.get("type") == "User"
                        and comment.get("author_association") == "OWNER"
                        and "performed_via_github_app" in comment
                        and comment["performed_via_github_app"] is None
                        and isinstance(comment.get("created_at"), str)
                        and bool(comment["created_at"])
                        and comment.get("updated_at") == comment["created_at"])

            matches = []
            for page in range(1, 11):
                comments = self._request(
                    "GET", f"repos/{REPOSITORY}/issues/{issue}/comments?per_page=100&page={page}",
                )
                if not isinstance(comments, list) or len(comments) > 100 or any(
                    not isinstance(row, dict) or row.get("issue_url") != self._issue_api_url(issue)
                    for row in comments
                ):
                    return None
                matches.extend(row for row in comments if row.get("body") == expected)
                if len(matches) > 1:
                    return None
                if len(comments) < 100:
                    break
            else:
                return None
            if len(matches) != 1 or not authentic(matches[0]):
                return None
            fresh = self.get_comment(issue, matches[0]["id"])
            if not authentic(fresh) or fresh["id"] != matches[0]["id"] \
                    or fresh["created_at"] != matches[0]["created_at"]:
                return None
            return {"comment_id": fresh["id"],
                    "sha256": hashlib.sha256(expected.encode("utf-8")).hexdigest()}
        except Exception:
            return None

    def canonical_merge(self, batch_id):
        """Prove an exact merge in the current first-parent master history."""
        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            raise ValueError("github_canonical_batch")
        try:
            _state_head, state = self.store.load()
        except Exception:
            raise ValueError("github_canonical_state") from None
        batches = state.get("batches") if isinstance(state, dict) else None
        row = batches.get(batch_id) if isinstance(batches, dict) else None
        if not isinstance(row, dict) \
                or row.get("batch_id") != batch_id \
                or row.get("status") not in {
                    "BATCHED", "PREPARED", "MERGED", "PUBLISHED",
                }:
            raise ValueError("github_canonical_batch_state")
        base = row.get("base")
        head = row.get("head")
        expected_tree = row.get("expected_tree")
        branch = f"knowledge-batches/{batch_id}"
        if not isinstance(base, str) or not _GIT_SHA.fullmatch(base) \
                or not isinstance(head, str) or not _GIT_SHA.fullmatch(head) \
                or row.get("branch") != branch \
                or not isinstance(expected_tree, str) \
                or not knowledge_state.SHA256_RE.fullmatch(expected_tree):
            raise ValueError("github_canonical_batch_identity")
        file_digests = row.get("file_digests")
        record_digests = row.get("record_digests")
        receipt_path = f"adoptions/{batch_id}.json"
        if not isinstance(file_digests, dict) or not file_digests \
                or len(file_digests) > len(knowledge_batch._DATA_PATHS) + 1 \
                or receipt_path not in file_digests \
                or any(
                    not isinstance(path, str)
                    or path not in knowledge_batch._DATA_PATHS
                    and not knowledge_batch._RECEIPT_PATH.fullmatch(path)
                    or not isinstance(digest, str)
                    or not knowledge_state.SHA256_RE.fullmatch(digest)
                    for path, digest in file_digests.items()
                ) \
                or row.get("receipt_path") != receipt_path \
                or not isinstance(record_digests, dict):
            raise ValueError("github_canonical_batch_digests")
        calculated_tree = hashlib.sha256(canonical({
            "base": base,
            "files": file_digests,
        })).hexdigest()
        if calculated_tree != expected_tree:
            raise ValueError("github_canonical_batch_tree_digest")

        master = self.current_ref("master")
        if not isinstance(master, str) or not _GIT_SHA.fullmatch(master):
            raise ValueError("github_canonical_master")
        if master == base:
            return {"status": "NOT_MERGED"}
        commit_sha = master
        found_base = False
        merge_sha = None
        merge_tree_entries = None
        for _ in range(1000):
            commit = self._request(
                "GET", f"repos/{REPOSITORY}/git/commits/{commit_sha}",
            )
            if not isinstance(commit, dict) or commit.get("sha") != commit_sha:
                raise ValueError("github_canonical_commit")
            parents = commit.get("parents")
            tree_info = commit.get("tree")
            if not isinstance(parents, list) or len(parents) > 2 \
                    or not isinstance(tree_info, dict) \
                    or not isinstance(tree_info.get("sha"), str) \
                    or not _GIT_SHA.fullmatch(tree_info["sha"]):
                raise ValueError("github_canonical_commit_shape")
            parent_shas = []
            for parent in parents:
                if not isinstance(parent, dict) \
                        or not isinstance(parent.get("sha"), str) \
                        or not _GIT_SHA.fullmatch(parent["sha"]):
                    raise ValueError("github_canonical_parent")
                parent_shas.append(parent["sha"])
            if commit_sha == base:
                found_base = True
                break
            if head in parent_shas:
                if parent_shas != [base, head]:
                    return {"status": "RACE"}
                merge_sha = commit_sha
                merge_tree_entries = self._git_tree_entries(merge_sha)
                break
            if not parent_shas:
                break
            commit_sha = parent_shas[0]
        else:
            raise ValueError("github_canonical_history_limit")

        if self.current_ref("master") != master:
            return {"status": "RACE"}
        if merge_sha is None:
            return {"status": "NOT_MERGED"} if found_base else {"status": "RACE"}

        base_tree = self._git_tree_entries(base)
        expected_entries = dict(base_tree)
        for path, expected_digest in file_digests.items():
            entry = merge_tree_entries.get(path)
            if not isinstance(entry, (tuple, list)) or len(entry) != 3 \
                    or entry[0:2] != ("100644", "blob"):
                return {"status": "RACE"}
            content = self._git_blob_bytes(entry[2])
            if hashlib.sha256(content).hexdigest() != expected_digest:
                return {"status": "RACE"}
            expected_entries[path] = tuple(entry)
        if expected_entries != merge_tree_entries:
            return {"status": "RACE"}

        receipt_blob = merge_tree_entries[receipt_path][2]
        receipt_bytes = self._git_blob_bytes(receipt_blob)
        receipt_digest = hashlib.sha256(receipt_bytes).hexdigest()
        if receipt_digest != file_digests[receipt_path]:
            return {"status": "RACE"}
        try:
            receipt_text = receipt_bytes.decode("utf-8", errors="strict")
            receipt = json.loads(
                receipt_text, object_pairs_hook=_strict_object,
            )
        except (UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            return {"status": "RACE"}
        receipt_fields = {
            "schema_version", "kind", "batch_id", "base", "policy_identity",
            "control_epoch", "items", "file_digests", "record_digests",
        }
        expected_payload_digests = {
            path: digest for path, digest in file_digests.items()
            if path != receipt_path
        }
        if receipt_text != canonical(receipt).decode("utf-8") + "\n" \
                or not isinstance(receipt, dict) \
                or set(receipt) != receipt_fields \
                or type(receipt.get("schema_version")) is not int \
                or receipt.get("schema_version") != 1 \
                or receipt.get("kind") != "KNOWLEDGE_BATCH" \
                or receipt.get("batch_id") != batch_id \
                or receipt.get("base") != base \
                or receipt.get("file_digests") != expected_payload_digests \
                or receipt.get("record_digests") != record_digests \
                or not isinstance(receipt.get("items"), list) \
                or not isinstance(receipt.get("policy_identity"), str) \
                or not knowledge_state.SHA256_RE.fullmatch(
                    receipt["policy_identity"],
                ) \
                or type(receipt.get("control_epoch")) is not int \
                or receipt["control_epoch"] < 1:
            return {"status": "RACE"}
        identity = {
            "base": base,
            "policy_identity": receipt["policy_identity"],
            "control_epoch": receipt["control_epoch"],
            "items": receipt["items"],
            "file_digests": expected_payload_digests,
            "record_digests": receipt["record_digests"],
        }
        if hashlib.sha256(canonical(identity)).hexdigest() != batch_id \
                or receipt["policy_identity"] != row.get("policy_identity") \
                or receipt["control_epoch"] != row.get("control_epoch"):
            return {"status": "RACE"}
        return {
            "status": "MERGED",
            "ancestor": True,
            "base": base,
            "batch_id": batch_id,
            "tree_digest": expected_tree,
            "receipt_digest": receipt_digest,
            "record_digests": record_digests,
            "merge_sha": merge_sha,
        }

    def _publication_row(self, batch_id, merge_sha):
        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            raise ValueError("github_publication_batch")
        self._checked_sha(merge_sha, "github_publication_merge_sha")
        try:
            _state_head, state = self.store.load()
        except Exception:
            raise ValueError("github_publication_state") from None
        batches = state.get("batches") if isinstance(state, dict) else None
        row = batches.get(batch_id) if isinstance(batches, dict) else None
        if not isinstance(row, dict) \
                or row.get("batch_id") != batch_id \
                or row.get("status") not in {"MERGED", "PUBLISHED"} \
                or row.get("merge_sha") != merge_sha:
            raise ValueError("github_publication_batch_identity")
        proof = self.canonical_merge(batch_id)
        if not isinstance(proof, dict) \
                or set(proof) != {
                    "status", "ancestor", "base", "batch_id", "tree_digest",
                    "receipt_digest", "record_digests", "merge_sha",
                } \
                or proof.get("status") != "MERGED" \
                or proof.get("ancestor") is not True \
                or proof.get("batch_id") != batch_id \
                or proof.get("base") != row.get("base") \
                or proof.get("tree_digest") != row.get("expected_tree") \
                or proof.get("merge_sha") != merge_sha \
                or proof.get("record_digests") != row.get("record_digests") \
                or proof.get("receipt_digest") \
                != row.get("file_digests", {}).get(
                    f"adoptions/{batch_id}.json",
                ):
            raise ValueError("github_publication_merge_identity")
        return row

    def _pages_workflow_info(self, merge_sha):
        self._checked_sha(merge_sha, "github_pages_merge_sha")
        workflow_path = ".github/workflows/pages.yml"
        workflow = self._request(
            "GET", f"repos/{REPOSITORY}/actions/workflows/pages.yml",
        )
        workflow_id = workflow.get("id") if isinstance(workflow, dict) else None
        if type(workflow_id) is not int or workflow_id <= 0 \
                or workflow.get("path") != workflow_path:
            raise ValueError("github_pages_workflow")
        content = self._request(
            "GET",
            f"repos/{REPOSITORY}/contents/{workflow_path}?ref={merge_sha}",
        )
        blob_sha = content.get("sha") if isinstance(content, dict) else None
        if not isinstance(content, dict) or content.get("type") != "file" \
                or content.get("path") != workflow_path \
                or not isinstance(blob_sha, str) \
                or not _GIT_SHA.fullmatch(blob_sha):
            raise ValueError("github_pages_workflow_blob")
        return {"workflow_id": workflow_id, "workflow_blob_sha": blob_sha}

    @staticmethod
    def _parse_pages_created_at(value):
        if not isinstance(value, str):
            raise ValueError("github_pages_run_created_at")
        try:
            created = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("github_pages_run_created_at") from None
        if created.tzinfo is None:
            raise ValueError("github_pages_run_created_at")
        return created.astimezone(timezone.utc).date().isoformat()

    def _pages_workflow_runs(self, workflow_id, merge_sha, *, event=None):
        self._positive_id(workflow_id, "github_pages_workflow_id")
        self._checked_sha(merge_sha, "github_pages_merge_sha")
        if event is not None and event not in {"push", "workflow_dispatch"}:
            raise ValueError("github_pages_run_event")
        runs = []
        total_count = None
        for page in range(1, 11):
            query_values = {
                "branch": "master",
                "head_sha": merge_sha,
                "per_page": 100,
                "page": page,
            }
            if event is not None:
                query_values["event"] = event
            query = urlencode(query_values)
            result = self._request(
                "GET",
                f"repos/{REPOSITORY}/actions/workflows/{workflow_id}/runs?{query}",
            )
            page_runs = (
                result.get("workflow_runs")
                if isinstance(result, dict) else None
            )
            count = (
                result.get("total_count")
                if isinstance(result, dict) else None
            )
            if not isinstance(page_runs, list) or type(count) is not int \
                    or count < 0 or len(page_runs) > 100 \
                    or any(not isinstance(run, dict) for run in page_runs):
                raise ValueError("github_pages_runs_shape")
            if total_count is None:
                total_count = count
                if count > 1000:
                    raise ValueError("github_pages_runs_limit")
            elif count != total_count:
                raise ValueError("github_pages_runs_changed")
            runs.extend(page_runs)
            if len(runs) > total_count:
                raise ValueError("github_pages_runs_count")
            if len(runs) == total_count:
                break
            if not page_runs:
                raise ValueError("github_pages_runs_incomplete")
        else:
            raise ValueError("github_pages_runs_incomplete")

        matching = []
        seen_ids = set()
        accepted_events = (
            {"push", "workflow_dispatch"} if event is None else {event}
        )
        for run in runs:
            if event is not None and run.get("event") != event:
                raise ValueError("github_pages_run_event")
            if run.get("event") not in accepted_events:
                continue
            run_id = run.get("id")
            attempt = run.get("run_attempt")
            repository = run.get("repository")
            head_repository = run.get("head_repository")
            if type(run_id) is not int or run_id <= 0 or run_id in seen_ids \
                    or type(attempt) is not int or attempt <= 0 \
                    or type(run.get("workflow_id")) is not int \
                    or run.get("workflow_id") != workflow_id \
                    or run.get("path") != ".github/workflows/pages.yml" \
                    or run.get("head_branch") != "master" \
                    or run.get("head_sha") != merge_sha \
                    or not isinstance(repository, dict) \
                    or repository.get("full_name") != REPOSITORY \
                    or not isinstance(head_repository, dict) \
                    or head_repository.get("full_name") != REPOSITORY:
                raise ValueError("github_pages_run_identity")
            self._parse_pages_created_at(run.get("created_at"))
            if run.get("status") not in {
                "queued", "waiting", "requested", "pending", "in_progress",
                "completed",
            }:
                raise ValueError("github_pages_run_status")
            seen_ids.add(run_id)
            matching.append(run)
        return sorted(matching, key=lambda run: run["id"])

    def _latest_pages_run(self, merge_sha):
        details = self._pages_workflow_info(merge_sha)
        runs = self._pages_workflow_runs(
            details["workflow_id"], merge_sha,
        )
        return details, (runs[-1] if runs else None)

    @staticmethod
    def _validate_pages_run_identity(
        run, run_id, attempt, workflow_id, merge_sha, expected_event,
        *, error_code, require_success=False,
    ):
        repository = run.get("repository") if isinstance(run, dict) else None
        head_repository = run.get("head_repository") if isinstance(run, dict) else None
        if type(run_id) is not int or run_id <= 0 \
                or type(attempt) is not int or attempt <= 0 \
                or type(workflow_id) is not int or workflow_id <= 0 \
                or not isinstance(run, dict) \
                or type(run.get("id")) is not int \
                or run.get("id") != run_id \
                or type(run.get("workflow_id")) is not int \
                or run.get("workflow_id") != workflow_id \
                or run.get("path") != ".github/workflows/pages.yml" \
                or run.get("head_branch") != "master" \
                or run.get("head_sha") != merge_sha \
                or run.get("event") not in {
                    "push", "workflow_dispatch", "schedule",
                } \
                or expected_event is None and run.get("event") == "schedule" \
                or expected_event is not None \
                and run.get("event") != expected_event \
                or type(run.get("run_attempt")) is not int \
                or run.get("run_attempt") != attempt \
                or run.get("status") not in {
                    "queued", "waiting", "requested", "pending",
                    "in_progress", "completed",
                } \
                or not isinstance(repository, dict) \
                or repository.get("full_name") != REPOSITORY \
                or not isinstance(head_repository, dict) \
                or head_repository.get("full_name") != REPOSITORY \
                or require_success and (
                    run.get("status") != "completed"
                    or run.get("conclusion") != "success"
                ):
            raise ValueError(error_code)

    def _pages_run_status(
        self, merge_sha, run_id=None, expected_attempt=None,
        expected_event=None,
    ):
        if expected_event is not None \
                and expected_event not in {
                    "push", "workflow_dispatch", "schedule",
                }:
            raise ValueError("github_pages_run_event")
        details = self._pages_workflow_info(merge_sha)
        if run_id is None:
            runs = self._pages_workflow_runs(
                details["workflow_id"], merge_sha,
                event=expected_event,
            )
            if not runs:
                return {"status": "NOT_FOUND"}
            selected = runs[-1]
            run_id = selected["id"]
            selected_attempt = selected["run_attempt"]
            if expected_attempt is not None \
                    and expected_attempt != selected_attempt:
                raise ValueError("github_pages_run_changed")
            expected_attempt = selected_attempt
        else:
            self._positive_id(run_id, "github_pages_run_id")
            if expected_attempt is not None:
                self._positive_id(
                    expected_attempt, "github_pages_run_attempt",
                )
        try:
            run = self.get_run(run_id)
        except GitHubAPIError as exc:
            if exc.status == 404 and expected_attempt is None:
                return {"status": "NOT_FOUND", "run_id": run_id}
            raise
        attempt = run.get("run_attempt")
        if expected_attempt is not None and attempt != expected_attempt:
            raise ValueError("github_pages_run_changed")
        self._validate_pages_run_identity(
            run, run_id, attempt, details["workflow_id"], merge_sha,
            expected_event, error_code="github_pages_run_changed",
        )
        self._parse_pages_created_at(run.get("created_at"))
        if run.get("status") not in {
            "queued", "waiting", "requested", "pending", "in_progress",
            "completed",
        }:
            raise ValueError("github_pages_run_status")
        if run.get("status") != "completed":
            return {
                "status": "IN_PROGRESS",
                "run_id": run_id,
                "run_attempt": attempt,
            }
        if run.get("conclusion") != "success":
            return {
                "status": "FAILED",
                "run_id": run_id,
                "run_attempt": attempt,
            }
        jobs = self.get_attempt_jobs(run_id, attempt)
        required_jobs = {}
        for job in jobs["jobs"]:
            name = job.get("name")
            if name in {"build", "deploy"}:
                required_jobs.setdefault(name, []).append(job)
        if any(len(required_jobs.get(name, [])) != 1 for name in ("build", "deploy")):
            return {"status": "FAILED", "run_id": run_id}
        if any(
            required_jobs[name][0].get("status") != "completed"
            or required_jobs[name][0].get("conclusion") != "success"
            for name in ("build", "deploy")
        ):
            return {"status": "FAILED", "run_id": run_id}
        return {
            "status": "SUCCESS",
            "run_id": run_id,
            "run_attempt": attempt,
            "workflow_id": details["workflow_id"],
        }

    def _pages_dispatch_run_status(self, merge_sha, dispatch_attempt):
        """Reconcile only the workflow_dispatch run for this persisted attempt."""
        self._positive_id(
            dispatch_attempt, "github_pages_dispatch_attempt",
        )
        details = self._pages_workflow_info(merge_sha)
        runs = self._pages_workflow_runs(
            details["workflow_id"], merge_sha, event="workflow_dispatch",
        )
        if len(runs) < dispatch_attempt:
            return {"status": "NOT_FOUND"}
        if len(runs) > dispatch_attempt:
            return {"status": "MISMATCH"}
        selected = runs[-1]
        return self._pages_run_status(
            merge_sha,
            run_id=selected["id"],
            expected_attempt=selected["run_attempt"],
            expected_event="workflow_dispatch",
        )

    def _build_publication_manifest(
        self, merge_sha, build_date, model_variables=None,
    ):
        """Build the expected manifest from the exact fetched commit tree."""
        self._checked_sha(merge_sha, "github_publication_merge_sha")
        try:
            datetime.strptime(build_date, "%Y-%m-%d")
        except (TypeError, ValueError):
            raise ValueError("github_publication_build_date") from None
        try:
            history = subprocess.run(
                [
                    "git", "-C", str(self.root), "rev-parse",
                    "--is-shallow-repository",
                ],
                check=True,
                capture_output=True,
                timeout=15,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise ValueError("github_publication_history_unavailable") from None
        if history.stdout.strip() != b"false":
            raise ValueError("github_publication_history_incomplete")
        repo_url = f"https://github.com/{REPOSITORY}.git"
        worktree = None
        try:
            subprocess.run(
                [
                    "git", "-C", str(self.root), "fetch", "--quiet",
                    "--no-tags", repo_url, "refs/heads/master",
                ],
                check=True,
                capture_output=True,
                timeout=120,
                shell=False,
            )
            with tempfile.TemporaryDirectory(
                prefix="agent-compass-publication-",
            ) as temporary:
                worktree = Path(temporary) / "source"
                output = Path(temporary) / "site"
                subprocess.run(
                    [
                        "git", "-C", str(self.root), "worktree", "add",
                        "--quiet", "--detach", str(worktree), merge_sha,
                    ],
                    check=True,
                    capture_output=True,
                    timeout=60,
                    shell=False,
                )
                variables_file = Path(temporary) / "model-variables.json"
                if model_variables is None:
                    script = (
                        "import build_site,sys;"
                        "build_site.build(sys.argv[1],today_utc=sys.argv[2],"
                        "strict_history=True)"
                    )
                    command = [sys.executable, "-c", script, str(output), build_date]
                else:
                    variables_file.write_bytes(canonical(model_variables))
                    script = (
                        "import build_site,json,sys;"
                        "build_site.build(sys.argv[1],today_utc=sys.argv[2],"
                        "strict_history=True,model_variables=json.load(open(sys.argv[3])))"
                    )
                    command = [
                        sys.executable, "-c", script, str(output), build_date,
                        str(variables_file),
                    ]
                subprocess.run(
                    command,
                    cwd=worktree,
                    check=True,
                    capture_output=True,
                    timeout=600,
                    shell=False,
                )
                manifest_bytes = (output / "api/v1/manifest.json").read_bytes()
                data = json.loads((output / "data.json").read_bytes())
                manifest = json.loads(manifest_bytes)
                if data.get("source_commit") != merge_sha \
                        or manifest.get("schema_version") != 1 \
                        or manifest.get("base_url") \
                        != "https://yohi.github.io/agent-compass/" \
                        or manifest.get("registry_sha256") \
                        != data.get("registry_sha256") \
                        or not isinstance(manifest.get("files"), dict):
                    raise ValueError("github_publication_build_identity")
                return manifest_bytes
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            raise ValueError("github_publication_build_failed") from None
        finally:
            if worktree is not None:
                subprocess.run(
                    [
                        "git", "-C", str(self.root), "worktree", "remove",
                        "--force", str(worktree),
                    ],
                    capture_output=True,
                    timeout=60,
                    shell=False,
                )

    def publication_build_date(self, batch_id, merge_sha):
        """Return the persisted date, or the exact/latest Pages run date."""
        row = self._publication_row(batch_id, merge_sha)
        intent = row.get("publication_dispatch")
        if isinstance(intent, dict):
            if intent.get("merge_sha") != merge_sha:
                raise ValueError("github_publication_dispatch_merge")
            build_date = intent.get("build_date")
        elif row.get("status") == "PUBLISHED" and "published_build_date" in row:
            build_date = row["published_build_date"]
        else:
            _details, latest_run = self._latest_pages_run(merge_sha)
            build_date = (
                self._parse_pages_created_at(latest_run.get("created_at"))
                if latest_run is not None
                else datetime.now(timezone.utc).date().isoformat()
            )
        try:
            knowledge_state._valid_day(
                build_date, "github_publication_build_date",
            )
        except ValueError:
            raise ValueError("github_publication_build_date") from None
        return build_date

    def publication_dispatch_attempt(self, batch_id, merge_sha):
        """Return the next ordinal matching Pages workflow_dispatch run."""
        self._publication_row(batch_id, merge_sha)
        details = self._pages_workflow_info(merge_sha)
        runs = self._pages_workflow_runs(
            details["workflow_id"], merge_sha, event="workflow_dispatch",
        )
        return len(runs) + 1

    def next_publication_build_date(self):
        """Use the current UTC day for a new public Pages build."""
        return datetime.now(timezone.utc).date().isoformat()

    def expected_publication_manifest(
        self, batch_id, merge_sha, build_date=None,
    ):
        """Return SHA-256 of the exact deterministic manifest for a merge/date."""
        self._publication_row(batch_id, merge_sha)
        if build_date is None:
            build_date = self.publication_build_date(batch_id, merge_sha)
        try:
            knowledge_state._valid_day(
                build_date, "github_publication_build_date",
            )
        except ValueError:
            raise ValueError("github_publication_build_date") from None
        cache_key = (batch_id, merge_sha)
        cached = self._publication_manifests.get(cache_key)
        if not isinstance(cached, dict) or cached.get("build_date") != build_date:
            builder = self._publication_builder or self._build_publication_manifest
            manifest_bytes = builder(merge_sha, build_date)
            if not isinstance(manifest_bytes, bytes) \
                    or not manifest_bytes or len(manifest_bytes) > 16 * 1024 * 1024:
                raise ValueError("github_publication_manifest_size")
            try:
                manifest = json.loads(
                    manifest_bytes.decode("utf-8", errors="strict"),
                )
            except (UnicodeError, json.JSONDecodeError, TypeError):
                raise ValueError("github_publication_manifest_json") from None
            if not isinstance(manifest, dict) \
                    or type(manifest.get("schema_version")) is not int \
                    or manifest.get("schema_version") != 1 \
                    or manifest.get("base_url") \
                    != "https://yohi.github.io/agent-compass/" \
                    or not isinstance(manifest.get("files"), dict):
                raise ValueError("github_publication_manifest_shape")
            self._publication_manifests[cache_key] = {
                "bytes": manifest_bytes,
                "build_date": build_date,
                "run_id": None,
            }
        return hashlib.sha256(
            self._publication_manifests[cache_key]["bytes"],
        ).hexdigest()

    def verify_publication(self, batch_id, build_date=None):
        """Verify Pages workflow success and exact public manifest/exports."""
        try:
            _state_head, state = self.store.load()
        except Exception:
            raise ValueError("github_publication_state") from None
        batches = state.get("batches") if isinstance(state, dict) else None
        row = batches.get(batch_id) if isinstance(batches, dict) else None
        merge_sha = row.get("merge_sha") if isinstance(row, dict) else None
        if not isinstance(row, dict) or row.get("status") not in {
            "MERGED", "PUBLISHED",
        }:
            raise ValueError("github_publication_batch_state")
        intent = row.get("publication_dispatch")
        if build_date is None:
            build_date = row.get("published_build_date")
            if build_date is None and isinstance(intent, dict):
                build_date = intent.get("build_date")
            if build_date is None:
                build_date = self.publication_build_date(batch_id, merge_sha)
        try:
            knowledge_state._valid_day(
                build_date, "github_publication_build_date",
            )
        except ValueError:
            raise ValueError("github_publication_build_date") from None
        expected_sha = self.expected_publication_manifest(
            batch_id, merge_sha, build_date=build_date,
        )
        if isinstance(intent, dict):
            if intent.get("merge_sha") != merge_sha \
                    or intent.get("manifest_sha256") != expected_sha \
                    or intent.get("build_date") != build_date:
                raise ValueError("github_publication_dispatch_identity")
            run_id = intent.get("run_id")
            pages = (
                self._pages_run_status(
                    merge_sha,
                    run_id=run_id,
                    expected_event="workflow_dispatch",
                )
                if run_id is not None
                else self._pages_dispatch_run_status(
                    merge_sha, intent["attempt"],
                )
            )
        elif "published_run_id" in row or "published_run_attempt" in row:
            self._positive_id(row.get("published_run_id"), "github_pages_run_id")
            self._positive_id(row.get("published_run_attempt"), "github_pages_run_attempt")
            pages = self._pages_run_status(
                merge_sha,
                run_id=row.get("published_run_id"),
                expected_attempt=row.get("published_run_attempt"),
            )
        else:
            pages = self._pages_run_status(merge_sha)
        if pages.get("status") != "SUCCESS":
            return {"status": pages.get("status", "FAILED")}
        cache_key = (batch_id, merge_sha)
        cached = self._publication_manifests.get(cache_key)
        if not isinstance(cached, dict) \
                or cached.get("build_date") != build_date \
                or hashlib.sha256(cached.get("bytes", b"")).hexdigest() \
                != expected_sha:
            return {"status": "IN_PROGRESS"}
        import check_portal
        try:
            if self._portal_verifier is not None:
                verified = self._portal_verifier(cached["bytes"])
                if verified is not True:
                    return {"status": "OUTDATED"}
            else:
                check_portal.verify(expected=cached["bytes"])
        except check_portal.PublishedManifestMismatch:
            return {"status": "OUTDATED"}
        except Exception:
            return {"status": "IN_PROGRESS"}
        result = {"manifest_sha256": expected_sha}
        if type(pages.get("run_id")) is int and type(pages.get("run_attempt")) is int:
            result.update({"run_id": pages["run_id"], "run_attempt": pages["run_attempt"]})
        return result

    def _download_manifest_archive(self, artifact_id):
        """Read a bounded artifact ZIP using a token-stripping HTTPS redirect."""
        self._positive_id(artifact_id, "github_manifest_artifact_id")
        token = self.env.get("GH_TOKEN") or self.env.get("GITHUB_TOKEN")
        if not isinstance(token, str) or not token:
            raise GitHubAPIError()
        request = Request(
            f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": "Bearer " + token,
                "User-Agent": "AgentCompass/0.1",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="GET",
        )
        redirect = _SingleHttpsRedirect(self._observe_api_headers)
        try:
            with build_opener(redirect).open(request, timeout=60) as response:
                redirect.observe_initial_response(response.headers)
                raw = response.read(16 * 1024 * 1024 + 1)
        except HTTPError as exc:
            if redirect.redirect_count:
                raise GitHubAPIError() from None
            raise self._binary_http_error(exc) from None
        except Exception:
            raise GitHubAPIError() from None
        if len(raw) > 16 * 1024 * 1024:
            raise ValueError("github_manifest_archive_size")
        return raw

    def verify_assisted_publication(self, batch_id, merge_sha):
        """Prove the historical push deployment and its exact HTTP verification.

        Do not rebuild using today's model Variables, assume the current live
        site is the old snapshot, or dispatch Pages for an obsolete commit.
        The same trusted Pages/health workflow and verifier must be present at
        the merge and current master. Missing/expired evidence fails closed.
        """
        return self._verify_historical_publication(
            batch_id, merge_sha, expected_event="push",
        )

    def verify_historical_publication(self, batch_id, merge_sha):
        """Authenticate a historical Owner-dispatched Pages publication.

        This is deliberately separate from assisted push recovery: manual
        publication requires the numeric repository-owner identity on both
        the actor and triggering actor, and has its own Pages event fence.
        """
        return self._verify_historical_publication(
            batch_id, merge_sha, expected_event="workflow_dispatch",
        )

    def verify_owner_scheduled_publication(self, row, runtime, control):
        """Rebuild approval and authenticate exact scheduled Pages/Health runs."""
        batch_id = row.get("batch_id") if isinstance(row, dict) else None
        merge_sha = row.get("merge_sha") if isinstance(row, dict) else None
        evidence = self._verify_historical_publication(
            batch_id, merge_sha, expected_event="schedule",
            expected_pages_run_id=runtime.get("pages_run_id"),
            expected_pages_attempt=runtime.get("pages_run_attempt"),
            expected_health_run_id=runtime.get("health_run_id"),
            expected_health_attempt=runtime.get("health_run_attempt"),
        )
        if not isinstance(evidence, dict) or evidence.get("status"):
            raise ValueError("github_publication_evidence_unavailable")
        intent = row.get("publication_dispatch")
        model = evidence.get("model_variables")
        payload = {
            "schema_version": 1,
            "repository": REPOSITORY,
            "operation": "reconcile-publication",
            "batch_id": batch_id,
            "batch_identity_sha256": hashlib.sha256(canonical({
                field: row.get(field)
                for field in (
                    "batch_id", "base", "head", "pr_number", "items",
                    "record_digests", "file_digests", "expected_tree",
                    "policy_identity", "control_epoch", "merge_sha",
                )
            })).hexdigest(),
            "merge_sha": merge_sha,
            "state_head": runtime["state_head"],
            "master_sha": control["master_sha"],
            "control_epoch": control["epoch"],
            "dispatch_attempt": intent["attempt"],
            "expected_manifest_sha256": intent["manifest_sha256"],
            "pages_workflow_id": evidence["pages_workflow_id"],
            "pages_run_id": evidence["run_id"],
            "pages_run_attempt": evidence["run_attempt"],
            "health_workflow_id": evidence["health_workflow_id"],
            "health_run_id": evidence["health_run_id"],
            "health_run_attempt": evidence["health_run_attempt"],
            "artifact_id": evidence["artifact_id"],
            "artifact_archive_sha256": evidence["artifact_sha256"],
            "manifest_sha256": evidence["manifest_sha256"],
            "build_date": evidence["build_date"],
            "model_variables": model,
        }
        return {
            "approval_payload": payload,
            "approval_digest": knowledge_state.publication_approval_digest(payload),
            "publication_evidence": evidence,
        }

    def _verify_historical_publication(
        self, batch_id, merge_sha, *, expected_event,
        expected_pages_run_id=None, expected_pages_attempt=None,
        expected_health_run_id=None, expected_health_attempt=None,
    ):
        self._publication_row(batch_id, merge_sha)
        master = self.current_ref("master")
        self._checked_sha(master, "github_publication_master")
        for path in (".github/workflows/pages.yml",
                     ".github/workflows/portal-health.yml", "check_portal.py"):
            blobs = []
            refs = (merge_sha,) if expected_event == "schedule" \
                else (merge_sha, master)
            for ref in refs:
                value = self._request(
                    "GET", f"repos/{REPOSITORY}/contents/{path}?ref={ref}",
                )
                if not isinstance(value, dict) or value.get("type") != "file" \
                        or value.get("path") != path:
                    raise ValueError("github_publication_verifier_identity")
                blobs.append(self._checked_sha(
                    value.get("sha"), "github_publication_verifier_blob",
                ))
            if len(blobs) == 2 and blobs[0] != blobs[1]:
                raise ValueError("github_publication_verifier_changed")
        pages_workflow = (
            self._pages_workflow_info(merge_sha)
            if expected_event in {"workflow_dispatch", "schedule"}
            else None
        )
        if expected_event == "workflow_dispatch":
            pages_runs = self._pages_workflow_runs(
                pages_workflow["workflow_id"], merge_sha,
                event=expected_event,
            )
            if len(pages_runs) != 1:
                raise ValueError("github_publication_run_ambiguous")
            selected = pages_runs[0]
            pages = self._pages_run_status(
                merge_sha,
                run_id=selected["id"],
                expected_attempt=selected["run_attempt"],
                expected_event=expected_event,
            )
        elif expected_pages_run_id is not None:
            pages = self._pages_run_status(
                merge_sha, run_id=expected_pages_run_id,
                expected_attempt=expected_pages_attempt,
                expected_event=expected_event,
            )
        else:
            pages = self._pages_run_status(
                merge_sha, expected_event=expected_event,
            )
        if pages.get("status") != "SUCCESS":
            return {"status": "PUBLICATION_EVIDENCE_UNAVAILABLE"}
        run_id, attempt = pages["run_id"], pages["run_attempt"]
        self._positive_id(run_id, "github_pages_run_id")
        self._positive_id(attempt, "github_pages_run_attempt")
        run = self.get_run(run_id)
        if not isinstance(run, dict):
            raise ValueError("github_publication_run_changed")
        run_repository = run.get("repository")
        head_repository = run.get("head_repository")
        run_workflow_id = run.get("workflow_id")
        owner_id = None
        repository_id = None
        if expected_event == "workflow_dispatch":
            repository = self._request("GET", f"repos/{REPOSITORY}")
            owner = repository.get("owner") if isinstance(repository, dict) else None
            owner_id = owner.get("id") if isinstance(owner, dict) else None
            repository_id = repository.get("id") if isinstance(repository, dict) else None
            actor = run.get("actor")
            triggering_actor = run.get("triggering_actor")
            if type(owner_id) is not int or owner_id <= 0 \
                    or owner.get("type") != "User" \
                    or type(repository_id) is not int or repository_id <= 0 \
                    or not isinstance(actor, dict) \
                    or type(actor.get("id")) is not int \
                    or actor["id"] != owner_id \
                    or not isinstance(triggering_actor, dict) \
                    or type(triggering_actor.get("id")) is not int \
                    or triggering_actor["id"] != owner_id \
                    or not isinstance(run_repository, dict) \
                    or run_repository.get("id") != repository_id \
                    or not isinstance(head_repository, dict) \
                    or head_repository.get("id") != repository_id:
                raise ValueError("github_publication_owner_identity")
        workflow_id = pages.get("workflow_id")
        if expected_event == "workflow_dispatch" \
                and workflow_id != pages_workflow["workflow_id"]:
            raise ValueError("github_publication_run_changed")
        self._validate_pages_run_identity(
            run, run_id, attempt, workflow_id, merge_sha, expected_event,
            error_code="github_publication_run_changed",
            require_success=True,
        )
        # The public build and deploy both enforce the same UTC day. Do not
        # infer a build date across midnight or from a later manual dispatch.
        build_date = self._parse_pages_created_at(run.get("created_at"))
        if self._parse_pages_created_at(run.get("updated_at")) != build_date:
            raise ValueError("github_publication_run_changed")
        name = f"pages-manifest-{run_id}-{attempt}"
        artifact_page = self._request(
            "GET", f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100",
        )
        artifacts = artifact_page.get("artifacts") if isinstance(artifact_page, dict) else None
        if not isinstance(artifacts, list) or len(artifacts) > 100 \
                or type(artifact_page.get("total_count")) is not int \
                or artifact_page["total_count"] != len(artifacts):
            raise ValueError("github_manifest_artifacts")
        matching = [a for a in artifacts if isinstance(a, dict) and a.get("name") == name]
        if len(matching) != 1:
            raise ValueError("github_manifest_artifact_missing")
        artifact = matching[0]
        artifact_id, size, digest = artifact.get("id"), artifact.get("size_in_bytes"), artifact.get("digest")
        self._positive_id(artifact_id, "github_manifest_artifact_id")
        binding = artifact.get("workflow_run")
        repository_id = run.get("repository", {}).get("id")
        self._positive_id(repository_id, "github_manifest_repository_id")
        if artifact.get("expired") is True:
            raise ValueError("github_publication_evidence_expired")
        expires_at = artifact.get("expires_at")
        try:
            expiration = datetime.fromisoformat(
                expires_at.replace("Z", "+00:00"),
            )
        except (AttributeError, TypeError, ValueError):
            raise ValueError("github_manifest_artifact_identity") from None
        if expiration.tzinfo is None:
            raise ValueError("github_manifest_artifact_identity")
        if expiration.astimezone(timezone.utc) <= datetime.now(timezone.utc):
            raise ValueError("github_publication_evidence_expired")
        if artifact.get("expired") is not False \
                or type(size) is not int or not 0 < size <= 16 * 1024 * 1024 \
                or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) \
                or not isinstance(binding, dict) or binding.get("id") != run_id \
                or binding.get("head_sha") != merge_sha or binding.get("head_branch") != "master" \
                or binding.get("repository_id") != repository_id \
                or binding.get("head_repository_id") != repository_id:
            raise ValueError("github_manifest_artifact_identity")

        archive = self._counted_api(
            "manifest_archive", "GET", lambda: self._download_manifest_archive(artifact_id),
        )
        if not isinstance(archive, bytes) or len(archive) != size \
                or "sha256:" + hashlib.sha256(archive).hexdigest() != digest:
            raise ValueError("github_manifest_archive_digest")
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            entries = zipped.infolist()
            if len(entries) != 1 or entries[0].filename != "manifest.json" \
                    or not 0 < entries[0].file_size <= 16 * 1024 * 1024:
                raise ValueError("github_manifest_archive_entries")
            raw = zipped.read(entries[0])
        manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
        if not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int \
                or manifest["schema_version"] != 1 \
                or manifest.get("base_url") != "https://yohi.github.io/agent-compass/" \
                or not isinstance(manifest.get("files"), dict) \
                or not 0 < len(manifest["files"]) <= 10000 \
                or not isinstance(manifest.get("registry_sha256"), str) \
                or not knowledge_state.SHA256_RE.fullmatch(manifest["registry_sha256"]):
            raise ValueError("github_manifest_archive_shape")
        for export_path, entry in manifest["files"].items():
            parts = (
                PurePosixPath(export_path).parts
                if isinstance(export_path, str) else ()
            )
            if not parts or export_path.startswith("/") or "\\" in export_path \
                    or any(part in {"", ".", ".."} for part in parts) \
                    or not isinstance(entry, dict) \
                    or set(entry) != {"bytes", "sha256"} \
                    or type(entry.get("bytes")) is not int \
                    or not 0 <= entry["bytes"] <= 16 * 1024 * 1024 \
                    or not isinstance(entry.get("sha256"), str) \
                    or not knowledge_state.SHA256_RE.fullmatch(entry["sha256"]):
                raise ValueError("github_manifest_export_digest")
        if expected_event == "schedule":
            expected_manifest_bytes = self._build_publication_manifest(
                merge_sha, build_date,
            )
            if hashlib.sha256(expected_manifest_bytes).hexdigest() \
                    != self._publication_row(batch_id, merge_sha)[
                        "publication_dispatch"
                    ]["manifest_sha256"]:
                raise ValueError("github_publication_expected_manifest")
            expected_manifest = json.loads(
                expected_manifest_bytes.decode("utf-8"),
                object_pairs_hook=_strict_object,
            )
            model_entry = manifest["files"].get(
                "api/v1/model-variables.json",
            )
            if not isinstance(model_entry, dict):
                raise ValueError("github_publication_model_variables")
            variable_names = {
                "GEMINI_ALTERNATE_MODEL", "GEMINI_ANALYZE_MODEL",
                "GEMINI_CLASSIFY_MODEL", "GEMINI_COMPLEX_MODEL",
                "GROQ_MODEL", "NVIDIA_FALLBACK_MODEL",
                "NVIDIA_PRIMARY_MODEL", "OPENROUTER_MODEL",
            }
            jobs_page = self.get_attempt_jobs(run_id, attempt)
            build_jobs = [
                job for job in jobs_page["jobs"]
                if job.get("name") == "build"
            ]
            if len(build_jobs) != 1 \
                    or build_jobs[0].get("status") != "completed" \
                    or build_jobs[0].get("conclusion") != "success":
                raise ValueError("github_publication_model_variables")
            build_steps = build_jobs[0].get("steps")
            if not isinstance(build_steps, list) or len([
                step for step in build_steps
                if isinstance(step, dict) and step.get("name") == "Build site"
                and step.get("status") == "completed"
                and step.get("conclusion") == "success"
            ]) != 1:
                raise ValueError("github_publication_model_variables")
            build_log = self._read_job_log(build_jobs[0]["id"])
            if not isinstance(build_log, str) \
                    or len(build_log.encode("utf-8")) > 1024 * 1024:
                raise ValueError("github_publication_model_variables")
            build_log = "\n".join(
                self._strip_log_timestamp(line)
                for line in build_log.splitlines()
            )
            values = {}
            for variable_name in variable_names:
                matches = re.findall(
                    rf"(?m)^\s+PAGES_MODEL_{re.escape(variable_name)}: ([^\r\n]+)$",
                    build_log,
                )
                if len(matches) != 1:
                    raise ValueError("github_publication_model_variables")
                values[variable_name] = matches[0]
            model_document = {"schema_version": 1, "variables": values}
            model_raw = canonical(model_document) + b"\n"
            if len(model_raw) != model_entry["bytes"] \
                    or hashlib.sha256(model_raw).hexdigest() \
                    != model_entry["sha256"]:
                raise ValueError("github_publication_model_variables")
            if any(not isinstance(value, str) or not value for value in values.values()):
                raise ValueError("github_publication_model_variables")
            differences = sorted(
                path for path in set(expected_manifest["files"]) | set(manifest["files"])
                if expected_manifest["files"].get(path) != manifest["files"].get(path)
            )
            if differences != ["api/v1/model-variables.json"]:
                raise ValueError("github_publication_manifest_difference")
            rebuilt = self._build_publication_manifest(
                merge_sha, build_date, values,
            )
            if rebuilt != raw:
                raise ValueError("github_publication_model_variables")
            model_variables = {
                "expected_sha256": expected_manifest["files"][
                    "api/v1/model-variables.json"
                ]["sha256"],
                "published_sha256": model_entry["sha256"],
                "difference_paths": differences,
                "values_sha256": hashlib.sha256(
                    canonical(values),
                ).hexdigest(),
            }
        else:
            model_variables = None

        # Bind the successful health job to this exact upstream run, attempt
        # and artifact digest, not just to a workflow name or successful run.
        workflow_path = ".github/workflows/portal-health.yml"
        workflow = self._request("GET", f"repos/{REPOSITORY}/actions/workflows/portal-health.yml")
        workflow_id = workflow.get("id") if isinstance(workflow, dict) else None
        self._positive_id(workflow_id, "github_health_workflow_id")
        if workflow.get("path") != workflow_path:
            raise ValueError("github_health_workflow")
        query = urlencode({"branch": "master", "head_sha": merge_sha,
                           "event": "workflow_run", "per_page": 100})
        page = self._request("GET", f"repos/{REPOSITORY}/actions/workflows/{workflow_id}/runs?{query}")
        runs = page.get("workflow_runs") if isinstance(page, dict) else None
        if not isinstance(runs, list) or len(runs) > 100 \
                or type(page.get("total_count")) is not int or page["total_count"] != len(runs):
            raise ValueError("github_health_runs")
        import check_portal
        artifact_line = f"- {name} (ID: {artifact_id}, Size: {size}, Expected Digest: {digest})"
        success_line = (
            f"Published portal manifest and {len(check_portal.ENDPOINTS)} agent endpoints verified: "
            + manifest["registry_sha256"]
        )
        verified_health = []
        for summary in runs:
            if not isinstance(summary, dict) or summary.get("conclusion") != "success":
                continue
            health_id = summary.get("id")
            if expected_health_run_id is not None \
                    and health_id != expected_health_run_id:
                continue
            self._positive_id(health_id, "github_health_run_id")
            summary_attempt = summary.get("run_attempt")
            self._positive_id(summary_attempt, "github_health_attempt")
            if expected_health_attempt is not None \
                    and summary_attempt != expected_health_attempt:
                continue
            health = self.get_run(health_id)
            if not isinstance(health, dict):
                continue
            health_attempt = health.get("run_attempt")
            self._positive_id(health_attempt, "github_health_attempt")
            health_repository = health.get("repository")
            health_head_repository = health.get("head_repository")
            if not isinstance(health_repository, dict) \
                    or not isinstance(health_head_repository, dict):
                continue
            if health.get("workflow_id") != workflow_id or health.get("path") != workflow_path \
                    or health.get("event") != "workflow_run" or health.get("head_branch") != "master" \
                    or health.get("head_sha") != merge_sha or health.get("status") != "completed" \
                    or health.get("conclusion") != "success" \
                    or health_attempt != summary_attempt \
                    or health_repository.get("full_name") != REPOSITORY \
                    or health_head_repository.get("full_name") != REPOSITORY \
                    or expected_event == "workflow_dispatch" \
                    and (
                    health_repository.get("id") != repository_id
                    or health_head_repository.get("id") != repository_id
                ):
                continue
            try:
                health_created = datetime.fromisoformat(
                    health.get("created_at", "").replace("Z", "+00:00"),
                )
                pages_updated = datetime.fromisoformat(
                    run.get("updated_at", "").replace("Z", "+00:00"),
                )
            except (AttributeError, TypeError, ValueError):
                continue
            if health_created.tzinfo is None or pages_updated.tzinfo is None \
                    or health_created.astimezone(timezone.utc) \
                    < pages_updated.astimezone(timezone.utc):
                continue
            jobs = [job for job in self.get_attempt_jobs(health_id, health_attempt)["jobs"]
                    if job.get("name") == "health"]
            if len(jobs) != 1 or jobs[0].get("status") != "completed" \
                    or jobs[0].get("conclusion") != "success":
                continue
            steps = jobs[0].get("steps", [])
            required_steps = (
                "Download manifest from the completed Pages run attempt",
                "Verify published exact snapshot (deployment runs) and endpoint bytes",
            )
            if any(len([step for step in steps if step.get("name") == step_name
                        and step.get("status") == "completed"
                        and step.get("conclusion") == "success"]) != 1
                   for step_name in required_steps):
                continue
            job_id = jobs[0].get("id")
            self._positive_id(job_id, "github_health_job_id")
            log = self._read_job_log(job_id)
            if not isinstance(log, str) or len(log.encode("utf-8")) > 1024 * 1024:
                raise ValueError("github_health_log")
            lines = [self._strip_log_timestamp(line).strip() for line in log.splitlines()]
            expected_lines = (f"name: {name}", f"run-id: {run_id}", artifact_line, success_line)
            if any(lines.count(line) != 1 for line in expected_lines):
                continue
            if self.current_ref("master") != master:
                raise ValueError("github_publication_master_changed")
            verified_health.append((health_id, health_attempt))
        if len(verified_health) != 1:
            return {
                "status": (
                    "PUBLICATION_PENDING"
                    if expected_event == "push"
                    else "PUBLICATION_HEALTH_UNVERIFIED"
                ),
            }
        result = {
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "build_date": build_date,
            "run_id": run_id,
            "run_attempt": attempt,
        }
        if expected_event == "workflow_dispatch":
            health_id, health_attempt = verified_health[0]
            result.update({
                "kind": "OWNER_MANUAL_PAGES",
                "health_run_id": health_id,
                "health_run_attempt": health_attempt,
                "artifact_id": artifact_id,
                "artifact_sha256": hashlib.sha256(archive).hexdigest(),
                "pages_workflow_id": pages_workflow["workflow_id"],
                "health_workflow_id": workflow_id,
            })
        elif expected_event == "schedule":
            health_id, health_attempt = verified_health[0]
            result.update({
                "kind": "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION",
                "expected_manifest_sha256": self._publication_row(
                    batch_id, merge_sha,
                )["publication_dispatch"]["manifest_sha256"],
                "health_run_id": health_id,
                "health_run_attempt": health_attempt,
                "artifact_id": artifact_id,
                "artifact_sha256": hashlib.sha256(archive).hexdigest(),
                "pages_workflow_id": pages_workflow["workflow_id"],
                "health_workflow_id": workflow_id,
                "model_variables": model_variables,
            })
        return result

    def dispatch_pages(self, batch_id):
        """Dispatch the existing Pages workflow only for the current merge."""
        if not isinstance(batch_id, str) \
                or not knowledge_state.SHA256_RE.fullmatch(batch_id):
            raise ValueError("github_pages_batch")
        try:
            _state_head, state = self.store.load()
        except Exception:
            raise ValueError("github_pages_state") from None
        batches = state.get("batches") if isinstance(state, dict) else None
        row = batches.get(batch_id) if isinstance(batches, dict) else None
        if not isinstance(row, dict) or row.get("status") != "MERGED" \
                or row.get("batch_id") != batch_id:
            raise ValueError("github_pages_batch_state")
        merge_sha = row.get("merge_sha")
        self._checked_sha(merge_sha, "github_pages_merge_sha")
        intent = row.get("publication_dispatch")
        if not isinstance(intent, dict) \
                or intent.get("merge_sha") != merge_sha:
            raise ValueError("github_pages_dispatch_intent")
        build_date = intent.get("build_date")
        manifest_sha = intent.get("manifest_sha256")
        try:
            knowledge_state._valid_day(
                build_date, "github_pages_dispatch_date",
            )
        except ValueError:
            raise ValueError("github_pages_dispatch_date") from None
        if not isinstance(manifest_sha, str) \
                or not knowledge_state.SHA256_RE.fullmatch(manifest_sha):
            raise ValueError("github_pages_dispatch_manifest")
        if self.current_control_epoch() != row.get("control_epoch"):
            raise ValueError("github_pages_control_changed")
        if self.current_ref("master") != merge_sha:
            raise ValueError("github_pages_master_changed")
        self._publication_row(batch_id, merge_sha)
        expected_manifest = self.expected_publication_manifest(
            batch_id, merge_sha, build_date=build_date,
        )
        if expected_manifest != manifest_sha:
            raise ValueError("github_pages_dispatch_manifest")
        if intent.get("run_id") is not None:
            # A previously identified run remains authoritative. Its absence
            # is ambiguous, not permission to issue another dispatch.
            pages = self._pages_run_status(
                merge_sha,
                run_id=intent["run_id"],
                expected_event="workflow_dispatch",
            )
            if pages.get("status") == "NOT_FOUND":
                return False
            if pages.get("status") in {"IN_PROGRESS", "SUCCESS"}:
                return True
            return False
        pages = self._pages_dispatch_run_status(
            merge_sha, intent["attempt"],
        )
        if pages.get("status") == "IN_PROGRESS":
            return True
        if pages.get("status") == "SUCCESS":
            verified = self.verify_publication(
                batch_id, build_date=build_date,
            )
            if verified.get("manifest_sha256") == hashlib.sha256(
                self._publication_manifests[(batch_id, merge_sha)]["bytes"],
            ).hexdigest():
                return True
            return False
        if pages.get("status") != "NOT_FOUND":
            return False
        details = self._pages_workflow_info(merge_sha)
        if self.current_control_epoch() != row["control_epoch"] \
                or self.current_ref("master") != merge_sha:
            raise ValueError("github_pages_master_changed")
        result = self._request(
            "POST",
            f"repos/{REPOSITORY}/actions/workflows/"
            f"{details['workflow_id']}/dispatches",
            {
                "ref": "master",
                "inputs": {"build_date": build_date},
            },
        )
        if result is None:
            return True
        if isinstance(result, dict) \
                and set(result) == {
                    "workflow_run_id", "run_url", "html_url",
                } \
                and type(result["workflow_run_id"]) is int \
                and result["workflow_run_id"] > 0 \
                and result.get("run_url") == (
                    f"https://api.github.com/repos/{REPOSITORY}/actions/runs/"
                    f"{result['workflow_run_id']}"
                ) \
                and result.get("html_url") == (
                    f"https://github.com/{REPOSITORY}/actions/runs/"
                    f"{result['workflow_run_id']}"
                ):
            return {"workflow_run_id": result["workflow_run_id"]}
        else:
            raise ValueError("github_pages_dispatch_response")

    def get_ref(self, ref):
        branch = self._branch_path(ref)
        try:
            result = self._request(
                "GET", f"repos/{REPOSITORY}/git/ref/heads/{branch}",
            )
        except GitHubAPIError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(result, dict) or result.get("ref") != ref \
                or not isinstance(result.get("object"), dict) \
                or result["object"].get("type") != "commit":
            raise ValueError("github_ref_shape")
        return self._checked_sha(result["object"].get("sha"), "github_ref_sha")

    def current_ref(self, ref):
        if ref == "master":
            full_ref = knowledge_pipeline.MASTER_REF
        elif isinstance(ref, str) and ref.startswith("knowledge-batches/"):
            full_ref = "refs/heads/" + ref
        elif isinstance(ref, str) and ref.startswith("refs/heads/"):
            full_ref = ref
        else:
            raise ValueError("github_ref")
        return self.get_ref(full_ref)

    def get_tree(self, commit):
        self._checked_sha(commit, "github_tree_commit")
        cached = self._state_tree_cache.get(commit)
        if cached is not None:
            return dict(cached[1])
        commit_data = self._request(
            "GET", f"repos/{REPOSITORY}/git/commits/{commit}",
        )
        tree = commit_data.get("tree") if isinstance(commit_data, dict) else None
        tree_sha = tree.get("sha") if isinstance(tree, dict) else None
        self._checked_sha(tree_sha, "github_tree_sha")
        result = self._request(
            "GET", f"repos/{REPOSITORY}/git/trees/{tree_sha}?recursive=1",
        )
        entries = result.get("tree") if isinstance(result, dict) else None
        if not isinstance(entries, list) or result.get("truncated") is not False:
            raise ValueError("github_state_tree_incomplete")
        if len(entries) > knowledge_state.MAX_STATE_ITEMS * 4 + 6:
            raise ValueError("github_state_tree_items")
        files = {}
        next_cache = {}
        total = 0
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("github_state_tree_entry")
            path = entry.get("path")
            if entry.get("type") == "tree":
                if path not in _STATE_DIRECTORIES \
                        or entry.get("mode") not in {"040000", "40000"}:
                    raise ValueError("github_state_tree_path")
                self._checked_sha(entry.get("sha"), "github_state_directory_sha")
                continue
            if not isinstance(path, str) or not _STATE_PATH.fullmatch(path) \
                    or entry.get("type") != "blob" \
                    or entry.get("mode") != "100644":
                raise ValueError("github_state_tree_path")
            blob_sha = self._checked_sha(entry.get("sha"), "github_state_blob_sha")
            content = next_cache.get(blob_sha)
            if content is None:
                content = self._state_blob_cache.get(blob_sha)
            if content is None:
                # The checkout already holds most state objects. Accept one
                # only when its bytes hash to the SHA the live tree names.
                local = self._local_blob_reader(blob_sha)
                if local is not None and hashlib.sha1(
                    f"blob {len(local)}\0".encode("ascii") + local,
                    usedforsecurity=False,
                ).hexdigest() == blob_sha:
                    content = local
            if content is None:
                blob = self._request(
                    "GET", f"repos/{REPOSITORY}/git/blobs/{blob_sha}",
                )
                if not isinstance(blob, dict) or blob.get("sha") != blob_sha \
                        or blob.get("encoding") != "base64" \
                        or not isinstance(blob.get("content"), str):
                    raise ValueError("github_state_blob")
                try:
                    content = base64.b64decode(
                        blob["content"].replace("\n", "").replace("\r", ""),
                        validate=True,
                    )
                except (ValueError, base64.binascii.Error):
                    raise ValueError("github_state_blob_encoding") from None
                if type(blob.get("size")) is not int or blob["size"] != len(content):
                    raise ValueError("github_state_blob_size")
                header = f"blob {len(content)}\0".encode("ascii")
                if hashlib.sha1(header + content, usedforsecurity=False).hexdigest() != blob_sha:
                    raise ValueError("github_state_blob_digest")
            if "size" in entry and (
                type(entry["size"]) is not int or entry["size"] != len(content)
            ):
                raise ValueError("github_state_blob_size")
            total += len(content)
            if total > knowledge_state.MAX_STATE_BYTES:
                raise ValueError("github_state_tree_size")
            if path in files:
                raise ValueError("github_state_tree_duplicate")
            files[path] = content
            next_cache[blob_sha] = content
        # Replace rather than accumulate historical blobs. Failed reads never
        # populate the cache, and each tree still enforces all size/path limits.
        self._state_blob_cache = next_cache
        while len(self._state_tree_cache) >= 2:
            self._state_tree_cache.pop(next(iter(self._state_tree_cache)))
        self._state_tree_cache[commit] = (tree_sha, dict(files))
        return files

    def create_commit(self, parent, files):
        self._checked_sha(parent, "github_state_parent")
        if not isinstance(files, dict) or not files \
                or any(
                    not isinstance(path, str) or not _STATE_PATH.fullmatch(path)
                    or not isinstance(content, bytes)
                    for path, content in files.items()
                ):
            raise ValueError("github_state_files")
        cached = self._state_tree_cache.get(parent)
        if cached is not None:
            base_tree = cached[0]
        else:
            parent_data = self._request(
                "GET", f"repos/{REPOSITORY}/git/commits/{parent}",
            )
            parent_tree = parent_data.get("tree") \
                if isinstance(parent_data, dict) else None
            base_tree = parent_tree.get("sha") \
                if isinstance(parent_tree, dict) else None
        self._checked_sha(base_tree, "github_state_parent_tree")
        entries = []
        for path, content in sorted(files.items()):
            try:
                text = content.decode("utf-8", errors="strict")
            except UnicodeError:
                raise ValueError("github_state_file_encoding") from None
            entries.append({
                "path": path,
                "mode": "100644",
                "type": "blob",
                "content": text,
            })
        tree = self._request(
            "POST",
            f"repos/{REPOSITORY}/git/trees",
            {"base_tree": base_tree, "tree": entries},
        )
        tree_sha = tree.get("sha") if isinstance(tree, dict) else None
        self._checked_sha(tree_sha, "github_state_new_tree")
        commit = self._request(
            "POST",
            f"repos/{REPOSITORY}/git/commits",
            {
                "message": "Update knowledge pipeline state",
                "tree": tree_sha,
                "parents": [parent],
            },
        )
        sha = commit.get("sha") if isinstance(commit, dict) else None
        self._checked_sha(sha, "github_state_new_commit")
        parents = commit.get("parents")
        if not isinstance(commit.get("tree"), dict) \
                or commit["tree"].get("sha") != tree_sha \
                or not isinstance(parents, list) or len(parents) != 1 \
                or not isinstance(parents[0], dict) \
                or parents[0].get("sha") != parent:
            raise ValueError("github_state_commit_readback")
        return sha

    @staticmethod
    def _positive_id(value, code):
        if type(value) is not int or value <= 0:
            raise ValueError(code)
        return value

    @staticmethod
    def _issue_api_url(issue_number):
        return f"https://api.github.com/repos/{REPOSITORY}/issues/{issue_number}"

    @staticmethod
    def _repository_from_api_url(value):
        expected = f"https://api.github.com/repos/{REPOSITORY}"
        if value != expected:
            raise ValueError("github_issue_repository")
        return REPOSITORY

    def get_issue(self, issue_number):
        self._positive_id(issue_number, "github_issue_number")
        issue = self._request("GET", f"repos/{REPOSITORY}/issues/{issue_number}")
        if not isinstance(issue, dict) or issue.get("number") != issue_number:
            raise ValueError("github_issue_shape")
        repository = self._repository_from_api_url(issue.get("repository_url"))
        if issue.get("url") != self._issue_api_url(issue_number):
            raise ValueError("github_issue_url")
        return {
            "number": issue_number,
            "repository": repository,
            "url": issue["url"],
        }

    def create_comment(self, issue_number, body):
        self._positive_id(issue_number, "github_issue_number")
        if not isinstance(body, str) or not body or len(body.encode("utf-8")) > 65536:
            raise ValueError("github_comment_body")
        result = self._request(
            "POST",
            f"repos/{REPOSITORY}/issues/{issue_number}/comments",
            {"body": body},
        )
        if not isinstance(result, dict):
            raise ValueError("github_comment_shape")
        self._positive_id(result.get("id"), "github_comment_id")
        if result.get("issue_url") != self._issue_api_url(issue_number):
            raise ValueError("github_comment_issue")
        return result

    def get_comment(self, issue_number, comment_id):
        self._positive_id(issue_number, "github_issue_number")
        self._positive_id(comment_id, "github_comment_id")
        result = self._request(
            "GET", f"repos/{REPOSITORY}/issues/comments/{comment_id}",
        )
        if not isinstance(result, dict) \
                or result.get("issue_url") != self._issue_api_url(issue_number):
            raise ValueError("github_comment_issue")
        return result

    def find_comments(self, issue_number, marker, per_page, page):
        self._positive_id(issue_number, "github_issue_number")
        if marker != _RECEIPT_MARKER or type(per_page) is not int \
                or not 1 <= per_page <= knowledge_state.MAX_RECEIPT_LOOKUP \
                or type(page) is not int \
                or not 1 <= page <= knowledge_state.MAX_RECEIPT_LOOKUP_PAGES:
            raise ValueError("github_comment_query")
        result = self._request(
            "GET",
            f"repos/{REPOSITORY}/issues/{issue_number}/comments"
            f"?per_page={per_page}&page={page}",
        )
        if not isinstance(result, list) or len(result) > per_page \
                or any(
                    not isinstance(comment, dict)
                    or comment.get("issue_url") != self._issue_api_url(issue_number)
                    for comment in result
                ):
            raise ValueError("github_comment_page")
        return result

    def attest_receipt(self, receipt, pointer):
        if not isinstance(receipt, dict) or receipt.get("kind") not in {
            "CURATOR", "MAINTENANCE",
        } or not isinstance(pointer, dict) or set(pointer) != {
            "issue_number", "comment_id", "receipt_sha256",
        }:
            raise ValueError("github_attestation_input")
        issue_number = _positive_env_int(
            self.env, "KNOWLEDGE_RECEIPT_ISSUE_NUMBER",
        )
        if type(pointer.get("issue_number")) is not int \
                or pointer["issue_number"] != issue_number:
            raise ValueError("github_attestation_issue")
        self._positive_id(pointer.get("comment_id"), "github_attestation_comment")
        digest = hashlib.sha256(knowledge_state._canonical_bytes(receipt)).hexdigest()
        if pointer.get("receipt_sha256") != digest:
            raise ValueError("github_attestation_digest")
        expected_step = (
            knowledge_state.DECISION_STEP if receipt["kind"] == "CURATOR"
            else knowledge_state.MAINTENANCE_STEP
        )
        if self.env.get("KNOWLEDGE_ATTESTATION_STEP") != expected_step:
            raise ValueError("github_attestation_step")
        try:
            line = knowledge_state._expected_attestation(
                receipt, pointer["comment_id"],
            )
        except (KeyError, TypeError, ValueError):
            raise ValueError("github_attestation_receipt") from None
        print(line, file=self.stdout, flush=True)

    def update_ref(self, ref, expected_sha, new_sha, *, force=False):
        if force is not False:
            raise ValueError("github_state_force_update_denied")
        branch = self._branch_path(ref)
        self._checked_sha(expected_sha, "github_state_expected_head")
        self._checked_sha(new_sha, "github_state_new_head")
        if self.get_ref(ref) != expected_sha:
            return False
        result = self._request(
            "PATCH",
            f"repos/{REPOSITORY}/git/refs/heads/{branch}",
            {"sha": new_sha, "force": False},
        )
        obj = result.get("object") if isinstance(result, dict) else None
        if not isinstance(obj, dict) or obj.get("sha") != new_sha:
            raise ValueError("github_state_ref_update_unconfirmed")
        return True

    def receipt_authority(self):
        issue_number = _positive_env_int(
            self.env, "KNOWLEDGE_RECEIPT_ISSUE_NUMBER",
        )
        workflow_id = _positive_env_int(
            self.env, "KNOWLEDGE_PIPELINE_WORKFLOW_ID",
        )
        if issue_number is None or workflow_id is None:
            return None
        if self._receipt_authority_cache is not None:
            return dict(self._receipt_authority_cache)
        try:
            workflow = self._request(
                "GET",
                f"repos/{REPOSITORY}/actions/workflows/{workflow_id}",
            )
        except Exception:
            return None
        if not isinstance(workflow, dict) \
                or workflow.get("id") != workflow_id \
                or workflow.get("path") != ".github/workflows/knowledge-pipeline.yml":
            return None
        try:
            issue = self.get_issue(issue_number)
        except Exception:
            return None
        if issue.get("number") != issue_number:
            return None
        self._receipt_authority_cache = {
            "repository": REPOSITORY,
            "issue_number": issue_number,
            "workflow_id": workflow_id,
            "workflow_path": ".github/workflows/knowledge-pipeline.yml",
            "job_name": "curate",
            "owner_login": "yohi",
            "bot_login": _BOT_LOGIN,
            "bot_id": _BOT_ID,
            "github_app_id": _GITHUB_APP_ID,
            "github_app_slug": _GITHUB_APP_SLUG,
        }
        return dict(self._receipt_authority_cache)


def _report_rate_limit_hold(endpoint, result):
    """Keep a completed pipeline result distinct from the stage exit status."""
    metrics = endpoint.api_metrics()
    if not isinstance(metrics, dict) or metrics.get("rate_limit") is None:
        return False
    print(json.dumps({
        **result, "pipeline_status": result.get("status"),
        "status": "GITHUB_API_RATE_LIMIT_HOLD",
    }, ensure_ascii=False, sort_keys=True))
    return True


def _semantic_recovery_identity(environment):
    """Parse the exact six dispatch inputs; malformed identity is denied."""
    names = {
        "batch_id": "KNOWLEDGE_RECOVERY_BATCH_ID",
        "base": "KNOWLEDGE_RECOVERY_BASE_SHA",
        "head": "KNOWLEDGE_RECOVERY_HEAD_SHA",
        "pr_number": "KNOWLEDGE_RECOVERY_PR_NUMBER",
        "control_epoch": "KNOWLEDGE_RECOVERY_CONTROL_EPOCH",
        "master_sha": "KNOWLEDGE_RECOVERY_MASTER_SHA",
    }
    batch_id = environment.get(names["batch_id"])
    if not isinstance(batch_id, str) or not knowledge_state.SHA256_RE.fullmatch(batch_id):
        return None
    result = {"batch_id": batch_id}
    for field in ("base", "head", "master_sha"):
        value = environment.get(names[field])
        if not isinstance(value, str) or not _GIT_SHA.fullmatch(value):
            return None
        result[field] = value
    for field in ("pr_number", "control_epoch"):
        value = environment.get(names[field])
        if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
            return None
        result[field] = int(value)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage",
        choices=(
            "maintenance", "curate", "reconcile-operational",
            "recover-semantic", "reconcile-publication",
            "preview-publication-approval",
        ),
        required=True,
    )
    args = parser.parse_args(argv)
    if args.stage == "reconcile-operational":
        endpoint = GitHubPipelineEndpoint(env=dict(os.environ))
        result = knowledge_pipeline.reconcile_operational_reservation(
            endpoint, knowledge_state.GitStateBackend(endpoint),
            endpoint.env.get("KNOWLEDGE_OPERATIONAL_RESERVATION_ID"),
        )
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in {"RECONCILED", "ALREADY_RECONCILED"} else 1
    if args.stage == "reconcile-publication":
        endpoint = GitHubPipelineEndpoint(env=dict(os.environ))
        endpoint.stage = args.stage
        store = knowledge_state.GitStateBackend(endpoint)
        endpoint.store = store
        result = knowledge_pipeline.reconcile_publication(
            endpoint, store,
            endpoint.env.get("KNOWLEDGE_PUBLICATION_APPROVAL_SHA256"),
        )
        print(json.dumps(result, sort_keys=True))
        return 0 if result.get("status") == "PUBLISHED" else 1
    if args.stage == "preview-publication-approval":
        endpoint = GitHubPipelineEndpoint(env=dict(os.environ))
        store = knowledge_state.GitStateBackend(endpoint)
        endpoint.store = store
        batch_id = endpoint.env.get("KNOWLEDGE_PUBLICATION_BATCH_ID")
        state_head, state = store.load()
        row = state.get("batches", {}).get(batch_id)
        if not isinstance(row, dict) or row.get("status") != "MERGED":
            print(json.dumps({"status": "DENIED"}, sort_keys=True))
            return 1
        try:
            control = knowledge_pipeline.load_live_control(endpoint)
            ids = {}
            for field, name in (
                ("pages_run_id", "KNOWLEDGE_PUBLICATION_PAGES_RUN_ID"),
                ("pages_run_attempt", "KNOWLEDGE_PUBLICATION_PAGES_RUN_ATTEMPT"),
                ("health_run_id", "KNOWLEDGE_PUBLICATION_HEALTH_RUN_ID"),
                ("health_run_attempt", "KNOWLEDGE_PUBLICATION_HEALTH_RUN_ATTEMPT"),
            ):
                value = endpoint.env.get(name)
                if not isinstance(value, str) or not re.fullmatch(
                    r"[1-9][0-9]*", value,
                ):
                    raise ValueError("publication_run_input")
                ids[field] = int(value)
            runtime = {"state_head": state_head, **ids}
            proof = endpoint.verify_owner_scheduled_publication(
                row, runtime, control,
            )
            print(json.dumps({
                "status": "PREVIEW",
                "approval_payload": proof["approval_payload"],
                "approval_digest": proof["approval_digest"],
                "publication_evidence": proof["publication_evidence"],
            }, sort_keys=True))
            return 0
        except Exception:
            print(json.dumps({"status": "DENIED"}, sort_keys=True))
            return 1
    mode = os.environ.get("KNOWLEDGE_PIPELINE_MODE", "manual")
    if mode not in {"assisted", "autonomous"}:
        print(json.dumps({"status": "DISABLED"}, sort_keys=True))
        return 0
    environment = dict(os.environ)
    endpoint = GitHubPipelineEndpoint(env=environment)
    operation = "initialize"
    result = None
    diagnostic = None
    try:
        endpoint.stage = args.stage
        if args.stage == "recover-semantic":
            operation = "runtime"
            runtime = endpoint.runtime_context(job_name="semantic-recovery")
            identity = _semantic_recovery_identity(environment)
            if not isinstance(runtime, dict) or not runtime or identity is None:
                print(json.dumps({"status": "DENIED"}, sort_keys=True))
                return 1
            operation = "state_backend"
            store = knowledge_state.GitStateBackend(endpoint)
            endpoint.store = store
            operation = "semantic_recovery"
            result = knowledge_pipeline.recover_stale_semantic_batch(
                identity, store, endpoint, runtime,
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0 if result.get("status") in {
                "RETIRED", "ALREADY_RETIRED",
            } else 1
        operation = "handoff_path"
        endpoint.candidate_handoff_path = _candidate_handoff_path(
            environment, endpoint.root,
        )
        operation = "runtime"
        runtime = endpoint.runtime_context(scheduler_stage=args.stage)
        if not isinstance(runtime, dict) or not runtime:
            diagnostic = {"status": "DENIED"}
            reason = getattr(endpoint, "_runtime_denial_reason", None)
            if isinstance(reason, str) and reason in {
                "RUNTIME_ENVIRONMENT", "RUNTIME_CHECKOUT", "RUNTIME_CONTROL",
                "RUNTIME_RUN_IDENTITY", "RUNTIME_JOB_IDENTITY", "RUNTIME_ACTOR_IDENTITY",
                "RUNTIME_SCHEDULER_SLOT",
            }:
                diagnostic["reason"] = reason
            print(json.dumps(diagnostic, sort_keys=True))
            return 1
        if args.stage == "maintenance":
            endpoint.persist_scheduler_slot_admission(runtime)
        operation = "state_backend"
        store = knowledge_state.GitStateBackend(endpoint)
        endpoint.store = store
        operation = "curator_quota"
        daily_limit, monthly_limit = knowledge_state.curator_quota_from_environment(environment)
        print("KNOWLEDGE_CURATOR_QUOTA " + json.dumps({
            "stage": args.stage, "daily_limit": daily_limit, "monthly_limit": monthly_limit,
        }, sort_keys=True), file=sys.stderr, flush=True)
        operation = "providers"
        providers = build_providers(endpoint, env=environment)
        operation = "runtime_budget"
        deadline = environment.get("KNOWLEDGE_PIPELINE_DEADLINE_MONOTONIC")
        if deadline is None:
            if environment.get("GITHUB_ACTIONS") == "true":
                raise ValueError("runtime_budget_unavailable")
            runtime_budget = None
        else:
            try:
                runtime_budget = knowledge_runtime_budget.RuntimeBudget(
                    float(deadline),
                )
            except (TypeError, ValueError, OverflowError):
                raise ValueError("runtime_budget_unavailable") from None
        endpoint.runtime_budget = runtime_budget
        operation = "pipeline_run"
        result = knowledge_pipeline.run(
            mode,
            store,
            providers,
            endpoint,
            lambda: datetime.now(timezone.utc),
            stage=args.stage,
        )
        if not isinstance(result, dict):
            raise ValueError("pipeline_result")
        if _report_rate_limit_hold(endpoint, result):
            return 1
        if result.get("status") in {
            "DENIED", "RECEIPT_AUTHORITY_UNAVAILABLE",
            "STATE_UNAVAILABLE", "SNAPSHOT_UNAVAILABLE", "CONTEXT_STALE",
            "ASSISTED_RECONCILIATION_HOLD", "AUTONOMOUS_RECONCILIATION_HOLD",
        }:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 1
        if args.stage == "maintenance":
            operation = "maintenance_state_load"
            _, state = store.load()
            if _report_rate_limit_hold(endpoint, result):
                return 1
            operation = "maintenance_context"
            context = endpoint._pipeline_context
            if not isinstance(context, dict):
                raise ValueError("pipeline_context_unavailable")
            candidate_contexts = context.get("candidate_contexts", {})
            candidates = state.get("candidates") if isinstance(state, dict) else None
            if not isinstance(candidate_contexts, dict) \
                    or not isinstance(candidates, dict):
                raise ValueError("pipeline_handoff_context")
            operation = "maintenance_candidate_context"
            selected_contexts = {}
            expansion_contexts = {}
            invalid_contexts = []
            for candidate_id, candidate in candidates.items():
                binding = candidate_contexts.get(candidate_id)
                if not isinstance(candidate, dict) \
                        or candidate.get("candidate_id") != candidate_id \
                        or candidate.get("operation_kind") != "SEMANTIC" \
                        or not isinstance(binding, dict) \
                        or (binding.get("candidate_revision_digest") != revision_digest(candidate)
                            and binding.get("candidate_reobservation_digest")
                            != knowledge_pipeline._reobservation_digest(candidate)) \
                        or binding.get("verified_evidence") != candidate.get("evidence") \
                        or binding.get("evidence_digest") != hashlib.sha256(
                            canonical(candidate["evidence"]),
                        ).hexdigest() \
                        or not isinstance(binding.get("source_context"), list):
                    continue
                try:
                    scoped = _scope_handoff_binding(candidate, binding)
                    _validate_handoff_binding(candidate_id, scoped, context)
                except (KeyError, TypeError, ValueError, UnicodeError) as exc:
                    invalid_contexts.append({
                        "candidate_id": candidate_id,
                        "reason": _handoff_binding_error(exc),
                    })
                    continue
                selected_contexts[candidate_id] = scoped
                try:
                    expansion_contexts[candidate_id] = _expansion_snapshots(
                        candidate, binding, context.get("source_snapshots", {}),
                    )
                except (KeyError, TypeError, ValueError, UnicodeError):
                    # A malformed optional observation cannot evict mandatory evidence.
                    expansion_contexts[candidate_id] = {}
            payload = {
                "schema_version": 1,
                "repository": REPOSITORY,
                "run_id": runtime["run_id"],
                "run_attempt": runtime["run_attempt"],
                "master_sha": context["master_sha"],
                "workflow_blob_sha": context["workflow_blob_sha"],
                "control_epoch": context["control_epoch"],
                "context_digest": context["context_digest"],
                "policy_identity": context["policy_identity"],
                "candidate_contexts": selected_contexts,
            }
            handoff_groups = []
            selected_candidate_ids = set(selected_contexts)
            semantic_by_id = {}
            for candidate_id, candidate in candidates.items():
                try:
                    checked = validate_candidate(candidate)
                except (KeyError, TypeError, ValueError):
                    continue
                if checked.get("candidate_id") == candidate_id \
                        and checked.get("operation_kind") == "SEMANTIC":
                    semantic_by_id[candidate_id] = checked
            invalid_component_ids = (
                selected_candidate_ids - set(semantic_by_id)
            )
            relevant_ids = set(selected_candidate_ids)
            relevant_keys = set()
            dependency_eligible_states = {
                "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE",
                "CURATED", "READY",
            }
            changed = True
            while changed:
                changed = False
                for candidate_id in tuple(relevant_ids):
                    candidate = semantic_by_id.get(candidate_id)
                    if not isinstance(candidate, dict):
                        continue
                    dependencies = candidate.get("dependencies")
                    if isinstance(dependencies, list):
                        for dependency in dependencies:
                            if dependency in semantic_by_id \
                                    and dependency not in relevant_ids:
                                relevant_ids.add(dependency)
                                changed = True
                    try:
                        record_key = knowledge_domains._record_key(candidate)
                    except (KeyError, TypeError):
                        record_key = None
                    if record_key is not None and record_key not in relevant_keys:
                        relevant_keys.add(record_key)
                        changed = True
                if relevant_keys:
                    for candidate_id, candidate in semantic_by_id.items():
                        try:
                            record_key = knowledge_domains._record_key(candidate)
                        except (KeyError, TypeError):
                            continue
                        if record_key in relevant_keys \
                                and candidate.get("state") in dependency_eligible_states \
                                and candidate_id not in relevant_ids:
                            relevant_ids.add(candidate_id)
                            changed = True
            semantic_candidates = [
                semantic_by_id[candidate_id]
                for candidate_id in sorted(relevant_ids)
                if candidate_id in semantic_by_id
            ]
            try:
                components = knowledge_domains.dependency_groups(
                    semantic_candidates,
                    state.get("migration", {}).get("canonical_records", {}),
                )
            except (KeyError, TypeError, ValueError):
                # An uncertain dependency graph cannot be decomposed safely;
                # do not turn its candidates into independent singletons.
                components = []
                invalid_component_ids.update(selected_candidate_ids)
            for component in components:
                component_ids = {
                    candidate["candidate_id"] for candidate in component
                    if isinstance(candidate, dict)
                    and isinstance(candidate.get("candidate_id"), str)
                }
                if not component_ids & selected_candidate_ids:
                    continue
                try:
                    ordered = knowledge_domains._ordered_group(component)
                except (KeyError, TypeError, ValueError):
                    invalid_component_ids.update(component_ids & selected_candidate_ids)
                    continue
                group_ids = tuple(
                    candidate["candidate_id"] for candidate in ordered
                    if isinstance(candidate, dict)
                    and isinstance(candidate.get("candidate_id"), str)
                )
                if group_ids:
                    if not set(group_ids) <= selected_candidate_ids:
                        invalid_component_ids.update(
                            set(group_ids) & selected_candidate_ids,
                        )
                        continue
                    handoff_groups.append(group_ids)
            selected_group_order = {
                group: position
                for position, group in enumerate(
                    getattr(endpoint, "_discovery_group_order", ()),
                )
            }
            handoff_groups.sort(key=lambda group: (
                selected_group_order.get(tuple(sorted(group)), len(selected_group_order)),
                tuple(sorted(group)),
            ))
            operation = "maintenance_handoff_fit"
            payload = _fit_handoff_payload(
                payload, expansion_contexts,
                candidate_groups=handoff_groups,
            )
            # Reuse strict binding validation on the final fitted map before write.
            for candidate_id, binding in payload["candidate_contexts"].items():
                _validate_handoff_binding(candidate_id, binding, context)
            omitted = sorted(set(selected_contexts) - set(payload["candidate_contexts"]))
            if invalid_contexts or omitted:
                result["handoff_held_candidate_ids"] = sorted(
                    set(omitted) | {row["candidate_id"] for row in invalid_contexts}
                )
                result["handoff_holds"] = sorted(
                    invalid_contexts + [
                        {
                            "candidate_id": ident,
                            "reason": (
                                "handoff_dependency_invalid"
                                if ident in invalid_component_ids
                                else "handoff_capacity"
                            ),
                        }
                        for ident in omitted
                    ],
                    key=lambda row: row["candidate_id"],
                )
            operation = "maintenance_handoff_write"
            _write_candidate_handoff(
                endpoint.candidate_handoff_path, payload,
            )
            operation = "maintenance_handoff_read"
            _read_candidate_handoff(
                endpoint.candidate_handoff_path, context, runtime,
            )
        operation = "result"
        if _report_rate_limit_hold(endpoint, result):
            return 1
        if args.stage == "curate" and mode == "autonomous":
            if runtime_budget is None \
                    or runtime_budget.can_start_finalization(300):
                result["operational_advice"] = knowledge_pipeline.operational_advisory(
                    result, endpoint.api_metrics(), endpoint, store,
                    {**runtime, "mode": mode}, environment, lambda: datetime.now(timezone.utc),
                )
            else:
                result["operational_advice"] = {
                    "status": "TIME_BUDGET_DEFERRED",
                    "owner_required": False,
                    "effect_authorized": False,
                }
                result["time_budget_deferred_count"] = (
                    result.get("time_budget_deferred_count", 0) + 1
                )
            if _report_rate_limit_hold(endpoint, result):
                return 1
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        if args.stage == "curate":
            try:
                endpoint.candidate_handoff_path.unlink(missing_ok=True)
            except OSError:
                pass
        return 0
    except Exception as exc:
        diagnostic = {
            "status": "ADAPTER_UNAVAILABLE",
            "stage": args.stage,
            "operation": operation,
            "error_code": _adapter_error_code(exc),
            "exception_type": type(exc).__name__,
        }
        if isinstance(exc, GitHubAPIError):
            diagnostic.update(exc.diagnostic())
        run_id = _positive_env_int(environment, "GITHUB_RUN_ID")
        run_attempt = _positive_env_int(environment, "GITHUB_RUN_ATTEMPT")
        if run_id is not None and run_attempt is not None:
            diagnostic["run_id"] = run_id
            diagnostic["run_attempt"] = run_attempt
        # A late failed/deferred State read can also observe a limit.
        # Preserve the completed pipeline result and the bounded diagnostic.
        if isinstance(result, dict) and _report_rate_limit_hold(
            endpoint, {**result, "adapter_diagnostic": diagnostic},
        ):
            return 1
        print(json.dumps(diagnostic, sort_keys=True))
        return 1
    finally:
        metrics = endpoint.api_metrics()
        observation = knowledge_pipeline.operation_status(
            diagnostic if isinstance(diagnostic, dict) else result,
            metrics, mode=mode,
        )
        advice = result.get("operational_advice", {}) if isinstance(result, dict) else {}
        owner_requested = observation["owner_required"] or advice.get("owner_required") is True
        print("KNOWLEDGE_OPERATION_STATUS " + json.dumps(
            {"stage": args.stage, **observation, "owner_intervention_requested": owner_requested},
            sort_keys=True,
        ), file=sys.stderr, flush=True)
        if owner_requested:
            print("::warning::Knowledge pipeline requires Owner attention", file=sys.stderr, flush=True)
        if isinstance(metrics, dict):
            print("KNOWLEDGE_GITHUB_API_METRICS " + json.dumps(
                {"stage": args.stage, **metrics}, sort_keys=True,
            ), file=sys.stderr, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
