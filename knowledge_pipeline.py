"""Fenced orchestration for offline, assisted, and autonomous knowledge work.

Network clients and provider implementations are injected. The command-line
entrypoint is intentionally offline-only; enabling a live adapter is a separate
Owner-authorized operation.
"""
import base64
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta, timezone
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping

import compass
import knowledge_batch
import knowledge_domains
import knowledge_runtime_budget
import knowledge_state
from knowledge_types import canonical, revision_digest, validate_candidate


REPOSITORY = "yohi/agent-compass"
MASTER_REF = "refs/heads/master"
SCHEDULER_BOT = "agent-compass-scheduler[bot]"
CONTROL_PATH = "registry/knowledge-control.json"
WRITER_GROUP = "agent-compass-knowledge-writer"
WRITER_GROUPS = (
    "agent-compass-knowledge-maintenance",
    "agent-compass-advisory",
    "agent-compass-adoption",
    WRITER_GROUP,
)
MAX_CONTROL_BYTES = 4096
MAX_DRAIN_OBLIGATIONS = knowledge_state.MAX_DRAIN_OBLIGATIONS
GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
MAX_TIME_BUDGET_DEFERRED_IDENTITIES = 100
CONTROL_FIELDS = {
    "schema_version", "epoch", "writer_authority", "pipeline_mode",
}
CONTROL_PAIRS = {
    ("legacy", "manual"),
    ("pipeline", "assisted"),
    ("pipeline", "autonomous"),
    ("stopped", "manual"),
}
WRITER_OPERATIONS = {
    "legacy_maintenance",
    "legacy_advisory",
    "legacy_auto_adoption",
    "legacy_registration_adoption",
    "pipeline",
    "reservation",
    "inference",
    "state_write",
    "receipt_write",
    "comment_write",
    "batch_prepare",
    "merge",
    "pages_dispatch",
    "rollback",
    "operational_reconciliation",
}
LEGACY_OPERATIONS = {
    "legacy_maintenance",
    "legacy_advisory",
    "legacy_auto_adoption",
    "legacy_registration_adoption",
}
_LEGACY_CONTROL_EPOCHS = {}
# Process-local registry of canonically verified master transitions, one per
# legacy operation. A transition may only be recorded after an exact merge
# verification (parents, tree and live master ref), and is consulted solely to
# rebase the runtime identity of later fenced writes within the same process.
_LEGACY_VERIFIED_TRANSITIONS = {}
ENDPOINT_WRITE_OPERATIONS = {
    "create_comment": "receipt_write",
    "create_batch": "batch_prepare",
    "merge_batch": "merge",
    "dispatch_pages": "pages_dispatch",
    "create_commit": "state_write",
    "update_ref": "state_write",
    "create_pull_request": "batch_prepare",
    "update_pull_request": "batch_prepare",
    "dispatch_validation": "batch_prepare",
}


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("control_duplicate_key")
        result[key] = value
    return result


def validate_control(value):
    """Validate the exact live control schema and its permitted mode pairs."""
    if not isinstance(value, dict) or set(value) != CONTROL_FIELDS:
        raise ValueError("control_shape")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("control_schema")
    if type(value["epoch"]) is not int or value["epoch"] < 1:
        raise ValueError("control_epoch")
    if (value["writer_authority"], value["pipeline_mode"]) not in CONTROL_PAIRS:
        raise ValueError("control_mode")
    return deepcopy(value)


def _control_values(value):
    if not isinstance(value, dict):
        raise ValueError("control_shape")
    return validate_control({
        key: value[key] for key in CONTROL_FIELDS if key in value
    })


def _git_blob_sha(raw):
    """Return a verified SHA-1 Git blob ID without writing an object."""
    cwd = os.path.dirname(os.path.abspath(__file__))
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    try:
        object_format = subprocess.run(
            ["git", "rev-parse", "--show-object-format=storage"],
            cwd=cwd,
            env=env,
            capture_output=True,
            check=True,
            timeout=10,
            shell=False,
        )
        if object_format.stdout != b"sha1\n":
            raise ValueError("control_blob_verification")
        result = subprocess.run(
            ["git", "hash-object", "-t", "blob", "--stdin", "--no-filters"],
            input=raw,
            cwd=cwd,
            env=env,
            capture_output=True,
            check=True,
            timeout=10,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("control_blob_verification") from None
    if not isinstance(result.stdout, bytes) \
            or re.fullmatch(rb"[0-9a-f]{40}\n", result.stdout) is None:
        raise ValueError("control_blob_verification")
    return result.stdout[:-1].decode("ascii")


def load_live_control(endpoint):
    """Read and authenticate the exact control blob from the live master ref.

    The injected API adapter returns the ref, commit SHA, path, blob SHA, and
    raw blob bytes. The function never falls back to the local checkout.
    """
    reader = getattr(endpoint, "read_master_control", None)
    if not callable(reader):
        raise ValueError("control_endpoint")
    try:
        snapshot = reader()
    except Exception:
        raise ValueError("control_unavailable") from None
    required = {"ref", "commit_sha", "path", "blob_sha", "content"}
    if not isinstance(snapshot, dict) or set(snapshot) != required:
        raise ValueError("control_snapshot_shape")
    if snapshot["ref"] != MASTER_REF or snapshot["path"] != CONTROL_PATH:
        raise ValueError("control_not_from_master")
    if not isinstance(snapshot["commit_sha"], str) \
            or not GIT_SHA.fullmatch(snapshot["commit_sha"]):
        raise ValueError("control_commit_sha")
    if not isinstance(snapshot["blob_sha"], str) \
            or not GIT_SHA.fullmatch(snapshot["blob_sha"]):
        raise ValueError("control_blob_sha")
    body = snapshot["content"]
    if not isinstance(body, (bytes, bytearray)) or not 0 < len(body) <= MAX_CONTROL_BYTES:
        raise ValueError("control_blob_size")
    raw = bytes(body)
    git_blob = _git_blob_sha(raw)
    if git_blob != snapshot["blob_sha"]:
        raise ValueError("control_blob_mismatch")
    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_strict_object,
        )
    except (UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise ValueError("control_json") from None
    checked = validate_control(value)
    return {
        **checked,
        "master_sha": snapshot["commit_sha"],
        "control_blob_sha": snapshot["blob_sha"],
        "ref": snapshot["ref"],
    }


class GitHubControlEndpoint:
    """Read the live master ref and its exact control blob through ``gh api``."""

    def __init__(self, gh=None):
        self._gh = gh

    def _request(self):
        if self._gh is not None:
            return self._gh
        import compass
        return compass.gh

    def read_master_control(self):
        gh = self._request()
        reference = gh(f"repos/{REPOSITORY}/git/ref/heads/master")
        if not isinstance(reference, dict) \
                or reference.get("ref") != MASTER_REF \
                or not isinstance(reference.get("object"), dict) \
                or reference["object"].get("type") != "commit":
            raise ValueError("control_ref")
        commit_sha = reference["object"].get("sha")
        if not isinstance(commit_sha, str) or not GIT_SHA.fullmatch(commit_sha):
            raise ValueError("control_ref_sha")
        entry = gh(
            f"repos/{REPOSITORY}/contents/{CONTROL_PATH}?ref={commit_sha}",
        )
        if not isinstance(entry, dict) or entry.get("type") != "file" \
                or entry.get("path") != CONTROL_PATH \
                or entry.get("encoding") != "base64" \
                or not isinstance(entry.get("sha"), str) \
                or not GIT_SHA.fullmatch(entry["sha"]):
            raise ValueError("control_contents")
        encoded = entry.get("content")
        if not isinstance(encoded, str) or len(encoded) > 5500:
            raise ValueError("control_contents_size")
        compact = encoded.replace("\r", "").replace("\n", "")
        if re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", compact, flags=re.ASCII) is None:
            raise ValueError("control_contents_encoding")
        try:
            content = base64.b64decode(compact, validate=True)
        except (ValueError, base64.binascii.Error):
            raise ValueError("control_contents_encoding") from None
        if not 0 < len(content) <= MAX_CONTROL_BYTES:
            raise ValueError("control_blob_size")
        return {
            "ref": MASTER_REF,
            "commit_sha": commit_sha,
            "path": CONTROL_PATH,
            "blob_sha": entry["sha"],
            "content": content,
        }


def record_legacy_transition(operation, base_sha, merge_sha):
    """Record one canonically verified master transition for this process.

    The transition registry exists only so that a later fenced write in the
    same operation may be rebased from the exact verified merge base to the
    exact verified merge commit. Recording requires both SHAs to be valid and
    distinct; the fence of every later write still applies unchanged.
    """
    if operation not in LEGACY_OPERATIONS:
        raise ValueError("legacy_transition_operation")
    for value in (base_sha, merge_sha):
        if not isinstance(value, str) or not GIT_SHA.fullmatch(value):
            raise ValueError("legacy_transition_sha")
    if base_sha == merge_sha:
        raise ValueError("legacy_transition_sha")
    _LEGACY_VERIFIED_TRANSITIONS[operation] = {
        "base_sha": base_sha, "merge_sha": merge_sha,
    }
    return _LEGACY_VERIFIED_TRANSITIONS[operation]


def _rebased_legacy_runtime(runtime, transition):
    if not isinstance(transition, dict):
        return False
    base_sha = transition.get("base_sha")
    merge_sha = transition.get("merge_sha")
    if not isinstance(base_sha, str) or not isinstance(merge_sha, str) \
            or not GIT_SHA.fullmatch(base_sha) or not GIT_SHA.fullmatch(merge_sha) \
            or base_sha == merge_sha:
        return False
    if runtime.get("master_sha") != base_sha:
        return False
    runtime["master_sha"] = merge_sha
    return True


def _legacy_runtime_from_environment(operation=None):
    runtime = {
        "repository": os.environ.get("GITHUB_REPOSITORY"),
        "ref": os.environ.get("GITHUB_REF"),
        "master_sha": os.environ.get("GITHUB_SHA"),
        "event": os.environ.get("GITHUB_EVENT_NAME"),
        "actor": os.environ.get("GITHUB_ACTOR"),
        "triggering_actor": os.environ.get("KNOWLEDGE_CONTROL_TRIGGERING_ACTOR"),
        "mode": os.environ.get("KNOWLEDGE_CONTROL_MODE"),
        "legacy_enabled": os.environ.get("KNOWLEDGE_CONTROL_ENABLED") == "true",
        "evidence_reviewed": (
            os.environ.get("KNOWLEDGE_CONTROL_EVIDENCE_REVIEWED") == "true"
        ),
        "upstream_workflow": os.environ.get("KNOWLEDGE_CONTROL_UPSTREAM_WORKFLOW"),
        "upstream_conclusion": os.environ.get("KNOWLEDGE_CONTROL_UPSTREAM_CONCLUSION"),
        "upstream_head_branch": os.environ.get("KNOWLEDGE_CONTROL_UPSTREAM_BRANCH"),
        "upstream_repository": os.environ.get("KNOWLEDGE_CONTROL_UPSTREAM_REPOSITORY"),
        "upstream_verified": (
            os.environ.get("KNOWLEDGE_CONTROL_UPSTREAM_VERIFIED") == "true"
        ),
    }
    if operation is not None:
        # A runtime identity is only rebased to the merge commit of the exact
        # verified transition of this very operation, and only while the
        # ambient SHA still equals the recorded verified base.
        _rebased_legacy_runtime(
            runtime, _LEGACY_VERIFIED_TRANSITIONS.get(operation),
        )
    return runtime


def guard_legacy_effect(operation, effect, endpoint=None, runtime=None,
                        *, merge_transition=None):
    """Fence one legacy GitHub write or inference with live pre/post control reads.

    ``merge_transition`` marks an effect that legitimately advances the master
    ref: the post-effect master change is only accepted when every other
    control field is unchanged and the caller's canonical verification of the
    exact merge commit passes. Without verification the reconciled master
    transition is refused and reported as reconcile_required.
    """
    if operation not in LEGACY_OPERATIONS or not callable(effect):
        raise ValueError("legacy_control_denied")
    if os.environ.get("KNOWLEDGE_CONTROL_OPERATION") != operation:
        raise ValueError("legacy_control_denied")
    endpoint = endpoint or GitHubControlEndpoint()
    runtime = _legacy_runtime_from_environment(operation) if runtime is None \
        else runtime
    if not isinstance(runtime, dict):
        raise ValueError("legacy_control_denied")
    try:
        snapshot = load_live_control(endpoint)
    except (TypeError, ValueError):
        raise ValueError("legacy_control_unavailable") from None
    expected_epoch = _LEGACY_CONTROL_EPOCHS.setdefault(
        operation, snapshot["epoch"],
    )
    if snapshot["master_sha"] != runtime.get("master_sha") \
            or not authorize_mutation(
                snapshot, expected_epoch, operation, runtime,
            ):
        raise ValueError("legacy_control_denied")

    effect_errors = []

    def run_effect():
        try:
            return effect()
        except Exception as exc:
            effect_errors.append(exc)
            return None

    result = execute_fenced_effect(
        endpoint,
        expected_epoch=expected_epoch,
        operation=operation,
        runtime=runtime,
        effect=run_effect,
        master_transition=merge_transition,
    )
    if result["status"] == "DENIED":
        raise ValueError("legacy_control_denied")
    if result["status"] != "COMPLETED":
        raise ValueError("legacy_control_reconcile_required")
    if effect_errors:
        raise effect_errors[0]
    if isinstance(result.get("merge_sha"), str):
        # The exact effect run advanced the master ref and passed canonical
        # merge verification. Remember the transition so later fenced writes
        # of this operation may rebase onto the verified merge commit.
        record_legacy_transition(
            operation, runtime.get("master_sha"), result["merge_sha"],
        )
    return result.get("value")


def guard_monitor_effect(effect, endpoint=None, runtime=None):
    """Fence independent monitor issue metadata without gating committed reads."""
    if os.environ.get("KNOWLEDGE_CONTROL_OPERATION") != "monitor" \
            or not callable(effect):
        raise ValueError("monitor_control_denied")
    endpoint = endpoint or GitHubControlEndpoint()
    runtime = _legacy_runtime_from_environment() if runtime is None else runtime
    if not isinstance(runtime, dict):
        raise ValueError("monitor_control_denied")
    try:
        snapshot = load_live_control(endpoint)
    except (TypeError, ValueError):
        raise ValueError("monitor_control_unavailable") from None
    if snapshot["master_sha"] != runtime.get("master_sha") \
            or not authorize_mutation(
                snapshot, snapshot["epoch"], "monitor", runtime,
            ):
        raise ValueError("monitor_control_denied")

    effect_errors = []

    def run_effect():
        try:
            return effect()
        except Exception as exc:
            effect_errors.append(exc)
            return None

    result = execute_fenced_effect(
        endpoint,
        expected_epoch=snapshot["epoch"],
        operation="monitor",
        runtime=runtime,
        effect=run_effect,
    )
    if result["status"] == "DENIED":
        raise ValueError("monitor_control_denied")
    if result["status"] != "COMPLETED":
        raise ValueError("monitor_control_reconcile_required")
    if effect_errors:
        raise effect_errors[0]
    return result.get("value")


def _owner_runtime(runtime):
    return (
        runtime.get("actor") == "yohi"
        and runtime.get("triggering_actor") == "yohi"
    )


def _trusted_runtime(runtime):
    return (
        isinstance(runtime, dict)
        and runtime.get("repository") == REPOSITORY
        and runtime.get("ref") == MASTER_REF
    )


def scheduler_source_allowed(env, event):
    """Fail closed on an unknown scheduler and bind each source to its event."""
    if not isinstance(env, Mapping):
        return False
    source = env.get("KNOWLEDGE_PIPELINE_SCHEDULER")
    if source in {None, ""}:
        source = "github"
    if event == "workflow_dispatch":
        # Owner dispatch remains available independently of unattended source.
        return True
    if source == "github":
        return event == "schedule"
    if source == "circleci":
        return False
    return False


def scheduler_slot_is_current(slot, created_at, now):
    """Validate dispatch time and bound first admission before the next slot."""
    if not isinstance(slot, str) or re.fullmatch(r"circleci-[0-9]{8}-1847z", slot) is None:
        return False
    if not isinstance(created_at, str) \
            or not isinstance(now, datetime) \
            or now.tzinfo is None \
            or now.utcoffset() != timedelta(0):
        return False
    try:
        day = datetime.strptime(slot[9:17], "%Y%m%d").date()
        scheduled = datetime.combine(
            day, datetime.min.time(), tzinfo=UTC,
        ).replace(hour=18, minute=47)
        created = datetime.fromisoformat(
            created_at[:-1] + "+00:00" if created_at.endswith("Z") else created_at,
        )
    except (OverflowError, TypeError, ValueError):
        return False
    if created.tzinfo is None or created.utcoffset() != timedelta(0):
        return False
    created = created.astimezone(UTC)
    current = now.astimezone(UTC)
    return (
        scheduled <= created < scheduled + timedelta(minutes=30)
        and created <= current < scheduled + timedelta(days=1)
    )


def scheduler_slot_has_prior_run(runs, slot, current_run_id):
    if not isinstance(runs, list) or type(current_run_id) is not int or current_run_id <= 0:
        raise ValueError("scheduler_history")
    expected = f"Knowledge pipeline [{slot}]"
    current_run_found = False
    prior_run_found = False
    for run in runs:
        if not isinstance(run, dict) or type(run.get("id")) is not int \
                or not isinstance(run.get("display_title"), str):
            raise ValueError("scheduler_history")
        if run["id"] == current_run_id:
            if run["display_title"] != expected:
                raise ValueError("scheduler_history")
            current_run_found = True
        elif run["display_title"] == expected:
            prior_run_found = True
    if not current_run_found:
        raise ValueError("scheduler_history")
    return prior_run_found


def _circleci_scheduler_runtime(runtime):
    return (
        runtime.get("scheduler_source") == "circleci"
        and runtime.get("actor") == SCHEDULER_BOT
        and runtime.get("triggering_actor") == SCHEDULER_BOT
        and runtime.get("mode") == "autonomous"
        and runtime.get("scheduler_slot_valid") is True
        and isinstance(runtime.get("scheduler_slot"), str)
        and re.fullmatch(
            r"circleci-[0-9]{8}-1847z", runtime["scheduler_slot"],
        ) is not None
    )


def _pipeline_mode_allowed(control, runtime):
    mode = runtime.get("mode")
    if mode == "offline":
        return True
    return (
        mode in {"assisted", "autonomous"}
        and runtime.get("pipeline_mode") == mode
        and (control["writer_authority"], control["pipeline_mode"])
        == ("pipeline", mode)
        and (
            runtime.get("event") == "schedule"
            and runtime.get("scheduler_source", "github") == "github"
            or runtime.get("event") == "workflow_dispatch"
            and (_owner_runtime(runtime) or _circleci_scheduler_runtime(runtime))
        )
    )


def authorize_mutation(control, expected_epoch, operation, runtime):
    """Return whether an operation is allowed by the live control and runtime."""
    try:
        current = _control_values(control)
    except (TypeError, ValueError, KeyError):
        return False
    if type(expected_epoch) is not int or current["epoch"] != expected_epoch:
        return False
    if not _trusted_runtime(runtime):
        return False
    if operation in {"monitor", "pages_publish"}:
        return True
    if operation == "operational_reconciliation":
        return (
            (current["writer_authority"], current["pipeline_mode"]) == ("stopped", "manual")
            and runtime.get("mode") == "operational_reconciliation"
            and runtime.get("event") == "workflow_dispatch"
            and runtime.get("workflow_path") == ".github/workflows/knowledge-pipeline.yml"
            and _owner_runtime(runtime)
            and runtime.get("owner_verified") is True
            and isinstance(runtime.get("approval_digest"), str)
            and SHA256.fullmatch(runtime["approval_digest"]) is not None
        )
    if operation == "publication_reconciliation":
        return (
            current["writer_authority"] == "pipeline"
            and current["pipeline_mode"] == "autonomous"
            and runtime.get("mode") == "publication_reconciliation"
            and runtime.get("event") == "workflow_dispatch"
            and runtime.get("workflow_path")
            == ".github/workflows/knowledge-pipeline.yml"
            and _owner_runtime(runtime)
            and runtime.get("owner_verified") is True
            and isinstance(runtime.get("approval_digest"), str)
            and SHA256.fullmatch(runtime["approval_digest"]) is not None
        )
    if operation == "rollback":
        return (
            (current["writer_authority"], current["pipeline_mode"])
            == ("stopped", "manual")
            and runtime.get("mode") == "rollback"
            and _owner_runtime(runtime)
            and runtime.get("rollback_owner_approved") is True
            and runtime.get("reservations_reconciled") is True
            and runtime.get("writer_runs_drained") is True
        )
    if operation in {
        "legacy_maintenance", "legacy_advisory", "legacy_auto_adoption",
    }:
        trigger_allowed = (
            runtime.get("event") == "schedule"
            or runtime.get("event") == "workflow_dispatch" and _owner_runtime(runtime)
            or operation == "legacy_auto_adoption"
            and runtime.get("event") == "workflow_run"
            and runtime.get("upstream_workflow") == "Independent adoption advisory"
            and runtime.get("upstream_conclusion") == "success"
            and runtime.get("upstream_head_branch") == "master"
            and runtime.get("upstream_repository") == REPOSITORY
            and runtime.get("upstream_verified") is True
        )
        return (
            (current["writer_authority"], current["pipeline_mode"])
            == ("legacy", "manual")
            and runtime.get("legacy_enabled") is True
            and runtime.get("mode") in {"legacy", "offline"}
            and trigger_allowed
        )
    if operation == "legacy_registration_adoption":
        return (
            (current["writer_authority"], current["pipeline_mode"])
            == ("legacy", "manual")
            and runtime.get("legacy_enabled") is True
            and runtime.get("mode") in {"legacy", "offline"}
            and runtime.get("event") == "workflow_dispatch"
            and _owner_runtime(runtime)
            and runtime.get("evidence_reviewed") is True
        )
    if operation == "pipeline":
        return _pipeline_mode_allowed(current, runtime)
    if operation in {
        "reservation", "inference", "state_write", "receipt_write",
        "comment_write", "batch_prepare",
    }:
        return _pipeline_mode_allowed(current, runtime) \
            and runtime.get("mode") in {"assisted", "autonomous"}
    if operation in {"merge", "pages_dispatch"}:
        return _pipeline_mode_allowed(current, runtime) \
            and runtime.get("mode") == "autonomous"
    return False


def execute_fenced_effect(endpoint, *, expected_epoch, operation, runtime, effect,
                          master_transition=None):
    """Gate one external effect with fresh pre- and post-effect control reads."""
    try:
        before = load_live_control(endpoint)
    except (TypeError, ValueError):
        return {"status": "DENIED"}
    if not isinstance(runtime, dict) \
            or before["master_sha"] != runtime.get("master_sha"):
        return {"status": "DENIED"}
    if not authorize_mutation(before, expected_epoch, operation, runtime):
        return {"status": "DENIED"}
    try:
        value = effect()
    except Exception:
        try:
            after = load_live_control(endpoint)
        except (TypeError, ValueError):
            after = None
        control_unchanged = after is not None and all(
            after.get(field) == before.get(field)
            for field in (
                "epoch", "writer_authority", "pipeline_mode", "control_blob_sha",
                "master_sha",
            )
        ) and authorize_mutation(after, expected_epoch, operation, runtime)
        reconciler = getattr(endpoint, "reconcile_effect", None)
        if callable(reconciler):
            try:
                reconciled = reconciler(operation)
            except Exception:
                reconciled = None
            if control_unchanged and isinstance(reconciled, dict) \
                    and reconciled.get("status") == "RECONCILED":
                return {"status": "RECONCILED"}
        return {"status": "RECONCILE_REQUIRED"}
    try:
        after = load_live_control(endpoint)
    except (TypeError, ValueError):
        after = None
    control_unchanged = after is not None and all(
        after.get(field) == before.get(field)
        for field in (
            "epoch", "writer_authority", "pipeline_mode", "control_blob_sha",
        )
    )
    if control_unchanged and after.get("master_sha") != before.get("master_sha") \
            and callable(master_transition):
        # The effect itself moved the master ref. Accept the transition only
        # when the caller has canonically verified the exact merge commit
        # against the recorded base; everything else stays reconcile_required.
        try:
            verified = master_transition(after)
        except Exception:
            verified = None
        if isinstance(verified, str) and GIT_SHA.fullmatch(verified) \
                and verified == after["master_sha"] \
                and authorize_mutation(
                    after, expected_epoch, operation, runtime,
                ):
            return {"status": "COMPLETED", "value": value, "merge_sha": verified}
    reconciler = getattr(endpoint, "reconcile_effect", None)
    if after is None or any(
        after.get(field) != before.get(field)
        for field in (
            "epoch", "writer_authority", "pipeline_mode", "control_blob_sha",
            "master_sha",
        )
    ):
        if callable(reconciler):
            try:
                reconciled = reconciler(operation)
            except Exception:
                reconciled = None
            if isinstance(reconciled, dict) and reconciled.get("status") == "RECONCILED":
                return {"status": "RECONCILED", "value": value}
        return {"status": "RECONCILE_REQUIRED"}
    if not authorize_mutation(after, expected_epoch, operation, runtime):
        return {"status": "RECONCILE_REQUIRED"}
    return {"status": "COMPLETED", "value": value}


class _FencedStore:
    def __init__(
        self, store, endpoint, expected_epoch, runtime, operation="state_write",
        require_control_confirmation=False,
    ):
        self._store = store
        self._endpoint = endpoint
        self._expected_epoch = expected_epoch
        self._runtime = runtime
        self._operation = operation
        self._require_control_confirmation = require_control_confirmation

    def load(self):
        return self._store.load()

    def commit(self, expected_head, state):
        try:
            previous = self._store.load()[1]
        except Exception:
            previous = {}
        old_attempts = previous.get("attempts", {}) if isinstance(previous, dict) else {}
        new_attempts = state.get("attempts", {}) if isinstance(state, dict) else {}
        operation = (
            "reservation"
            if isinstance(old_attempts, dict) and isinstance(new_attempts, dict)
            and set(new_attempts) - set(old_attempts)
            else self._operation
        )
        if isinstance(self._store, knowledge_state.GitStateBackend):
            endpoint = _FencedEndpoint(
                self._store.endpoint,
                self._expected_epoch,
                self._runtime,
                control_endpoint=self._endpoint,
                state_write_operation=operation,
                require_control_confirmation=self._require_control_confirmation,
            )
            backend = knowledge_state.GitStateBackend(
                endpoint,
                ref=self._store.ref,
            )
            return backend.commit(expected_head, state)
        result = execute_fenced_effect(
            self._endpoint,
            expected_epoch=self._expected_epoch,
            operation=operation,
            runtime=self._runtime,
            effect=lambda: self._store.commit(expected_head, state),
        )
        accepted = {"COMPLETED"} if self._require_control_confirmation \
            else {"COMPLETED", "RECONCILED"}
        if result["status"] not in accepted:
            raise ValueError("live_control_changed_before_state_write")
        return result.get("value")


class _FencedProvider:
    def __init__(self, provider, endpoint, expected_epoch, runtime, runtime_budget=None):
        self._provider = provider
        self._endpoint = endpoint
        self._expected_epoch = expected_epoch
        self._runtime = runtime
        self.runtime_budget = runtime_budget
        self._fenced_endpoint = _FencedEndpoint(endpoint, expected_epoch, runtime)

    @property
    def endpoint(self):
        source = getattr(self._provider, "endpoint", self._provider)
        if source is self._endpoint:
            return self._fenced_endpoint
        return _FencedEndpoint(source, self._expected_epoch, self._runtime)

    def __getattr__(self, name):
        value = getattr(self._provider, name)
        if name != "answer_items" or not callable(value):
            return value

        def guarded(*args, **kwargs):
            from knowledge_curator import CuratorProvider, InferenceEffectUnresolved

            # The real transport is inaccessible through its public unguarded
            # method. Preserve injected offline provider behavior.
            send = self._provider._answer_items_transport \
                if isinstance(self._provider, CuratorProvider) else value
            errors = []

            def effect():
                try:
                    return send(*args, **kwargs)
                except Exception as exc:
                    # Retain the exception only in memory; the fence still
                    # performs its mandatory post-effect control read.
                    errors.append(exc)
                    return None

            result = execute_fenced_effect(
                self._endpoint,
                expected_epoch=self._expected_epoch,
                operation="inference",
                runtime=self._runtime,
                effect=effect,
            )
            if result["status"] != "COMPLETED":
                raise InferenceEffectUnresolved(result["status"])
            if errors:
                raise errors[0]
            return result.get("value")

        return guarded


class _FencedEndpoint:
    def __init__(
        self,
        endpoint,
        expected_epoch,
        runtime,
        *,
        control_endpoint=None,
        state_write_operation="state_write",
        require_control_confirmation=False,
    ):
        self._endpoint = endpoint
        self._control_endpoint = control_endpoint or endpoint
        self._expected_epoch = expected_epoch
        self._runtime = runtime
        self._state_write_operation = state_write_operation
        self._require_control_confirmation = require_control_confirmation

    def __getattr__(self, name):
        value = getattr(self._endpoint, name)
        operation = ENDPOINT_WRITE_OPERATIONS.get(name)
        if name in {"create_commit", "update_ref"}:
            operation = self._state_write_operation
        if operation is None or not callable(value):
            return value

        granular = getattr(self._endpoint, "create_batch_fenced", None) \
            if name == "create_batch" else None
        if callable(granular):
            def guarded_batch(*args, **kwargs):
                def guard(effect):
                    result = execute_fenced_effect(
                        self._control_endpoint,
                        expected_epoch=self._expected_epoch,
                        operation="batch_prepare",
                        runtime=self._runtime,
                        effect=effect,
                    )
                    if result["status"] != "COMPLETED":
                        raise ValueError("live_control_changed_before_batch_prepare")
                    return result.get("value")
                return granular(*args, effect_guard=guard, **kwargs)
            return guarded_batch

        def guarded(*args, **kwargs):
            result = execute_fenced_effect(
                self._control_endpoint,
                expected_epoch=self._expected_epoch,
                operation=operation,
                runtime=self._runtime,
                effect=lambda: value(*args, **kwargs),
            )
            accepted = {"COMPLETED"} if self._require_control_confirmation \
                else {"COMPLETED", "RECONCILED"}
            if result["status"] not in accepted:
                raise ValueError("live_control_changed_before_" + operation)
            return result.get("value")

        return guarded


def attestation_identity_matches(actual, expected):
    """Require exact run-attempt, job, workflow, commit, and step identity."""
    fields = {
        "repository", "master_sha", "workflow_path", "workflow_blob_sha",
        "run_id", "run_attempt", "job_id", "step_name", "step_conclusion",
    }
    if not isinstance(actual, dict) or not isinstance(expected, dict) \
            or not fields <= set(expected):
        return False
    if not fields <= set(actual):
        return False
    for field in ("run_id", "run_attempt", "job_id"):
        if type(actual[field]) is not int or actual[field] <= 0 \
                or type(expected[field]) is not int or expected[field] <= 0:
            return False
    for field in ("master_sha", "workflow_blob_sha"):
        if not isinstance(actual[field], str) or not GIT_SHA.fullmatch(actual[field]) \
                or actual[field] != expected[field]:
            return False
    return all(actual[field] == expected[field] for field in fields)


def _validated_drain_obligations(obligations):
    """Return a normalized obligation map, or None when the input is untrusted."""
    if obligations is None:
        return {}
    if not isinstance(obligations, dict) or len(obligations) > MAX_DRAIN_OBLIGATIONS:
        return None
    result = {}
    for key, value in obligations.items():
        if not isinstance(key, str) or not isinstance(value, dict) \
                or set(value) != {"run_id", "workflow_id"}:
            return None
        run_id = value.get("run_id")
        workflow_id = value.get("workflow_id")
        if type(run_id) is not int or run_id <= 0 \
                or type(workflow_id) is not int or workflow_id <= 0 \
                or key != str(run_id) or key != str(int(key)):
            return None
        result[key] = {"run_id": run_id, "workflow_id": workflow_id}
    return result


def drain_writer_runs(
    endpoint, *, owner, actor, triggering_actor, obligations=None, store=None,
):
    """Cancel and reconcile active/queued shared and pre-cutover writers.

    Canceled-but-unreconciled runs stay obligations until their effects are
    proven reconciled, even after they disappear from writer-group listings;
    a durable state store is mandatory before cancellation can begin.
    """
    if owner != "yohi" or actor != owner or triggering_actor != owner:
        return {"status": "DENIED", "runs": [], "obligations": {}}
    if store is None:
        return {"status": "DRAIN_REQUIRED", "runs": [], "obligations": {}}
    state_head = None
    state = None
    try:
        state_head, state = store.load()
        persisted = state.get("drain_obligations", {})
    except Exception:
        return {"status": "DRAIN_REQUIRED", "runs": [], "obligations": {}}
    if obligations is not None and obligations != persisted:
        return {"status": "DRAIN_REQUIRED", "runs": [], "obligations": persisted}
    obligations = persisted

    def save_obligations(value):
        nonlocal state_head, state
        try:
            state_head, state = store.load()
            state["drain_obligations"] = deepcopy(value)
            state_head = store.commit(state_head, state)
            return True
        except Exception:
            return False

    carried = _validated_drain_obligations(obligations)
    if carried is None:
        return {"status": "DRAIN_REQUIRED", "runs": [], "obligations": {}}
    active_statuses = {"queued", "pending", "in_progress", "requested", "waiting"}
    pending = dict(carried)
    active_ids = set()
    for group in WRITER_GROUPS:
        try:
            rows = endpoint.list_writer_runs(group)
        except Exception:
            return {
                "status": "DRAIN_REQUIRED",
                "runs": sorted(active_ids), "obligations": pending,
            }
        if not isinstance(rows, list):
            return {
                "status": "DRAIN_REQUIRED",
                "runs": sorted(active_ids), "obligations": pending,
            }
        for row in rows:
            if not (isinstance(row, dict) and row.get("status") in active_statuses):
                continue
            # Every active row must identify its owning workflow so the
            # obligation can survive the run leaving the listing.
            if type(row.get("id")) is not int or row["id"] <= 0 \
                    or type(row.get("workflow_id")) is not int \
                    or row["workflow_id"] <= 0:
                return {
                    "status": "DRAIN_REQUIRED",
                    "runs": sorted(active_ids), "obligations": pending,
                }
            active_ids.add(row["id"])
            pending[str(row["id"])] = {
                "run_id": row["id"], "workflow_id": row["workflow_id"],
            }
    active = sorted(active_ids)
    if not save_obligations(pending):
        return {
            "status": "DRAIN_REQUIRED", "runs": active, "obligations": pending,
        }
    try:
        for run_id in active:
            endpoint.cancel_run(run_id)
    except Exception:
        return {"status": "DRAIN_REQUIRED", "runs": active, "obligations": pending}
    for group in WRITER_GROUPS:
        try:
            after = endpoint.list_writer_runs(group)
        except Exception:
            return {"status": "DRAIN_REQUIRED", "runs": active, "obligations": pending}
        if not isinstance(after, list):
            return {"status": "DRAIN_REQUIRED", "runs": active, "obligations": pending}
        remaining = [
            row for row in after
            if isinstance(row, dict) and row.get("status") in active_statuses
        ]
        if remaining:
            remaining_ids = {
                row["id"] for row in remaining
                if type(row.get("id")) is int and row["id"] > 0
            }
            for row in remaining:
                if type(row.get("id")) is not int or row["id"] <= 0 \
                        or type(row.get("workflow_id")) is not int \
                        or row["workflow_id"] <= 0:
                    return {
                        "status": "DRAIN_REQUIRED",
                        "runs": sorted(set(active) | remaining_ids),
                        "obligations": pending,
                    }
                pending[str(row["id"])] = {
                    "run_id": row["id"], "workflow_id": row["workflow_id"],
                }
            if not save_obligations(pending):
                return {
                    "status": "DRAIN_REQUIRED",
                    "runs": sorted(set(active) | remaining_ids),
                    "obligations": pending,
                }
            return {
                "status": "DRAIN_REQUIRED",
                "runs": sorted(set(active) | remaining_ids),
                "obligations": pending,
            }
    reconciled = []
    for key in sorted(pending, key=lambda item: (len(item), item)):
        try:
            result = endpoint.reconcile_run_effects(pending[key]["run_id"])
        except Exception:
            return {
                "status": "RECONCILIATION_REQUIRED",
                "runs": sorted(value["run_id"] for value in pending.values()),
                "obligations": pending,
            }
        if not isinstance(result, dict) or result.get("status") != "RECONCILED":
            return {
                "status": "RECONCILIATION_REQUIRED",
                "runs": sorted(value["run_id"] for value in pending.values()),
                "obligations": pending,
            }
        reconciled.append(pending[key]["run_id"])
        pending.pop(key)
        if not save_obligations(pending):
            return {
                "status": "RECONCILIATION_REQUIRED",
                "runs": sorted(value["run_id"] for value in pending.values()),
                "obligations": pending,
            }
    try:
        _, final_state = store.load()
        knowledge_state.validate_state(final_state)
        if final_state.get("operational_budget", {}).get("status") == "RESERVED":
            return {"status": "RECONCILIATION_REQUIRED", "runs": reconciled,
                    "obligations": pending}
    except Exception:
        return {"status": "RECONCILIATION_REQUIRED", "runs": reconciled,
                "obligations": pending}
    return {"status": "DRAINED", "runs": reconciled, "obligations": pending}


def _now_utc(clock):
    value = clock() if callable(clock) else clock.now()
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("pipeline_clock")
    return value.astimezone(timezone.utc)


def _runtime(endpoint, providers, mode):
    getter = getattr(endpoint, "runtime_context", None)
    value = getter() if callable(getter) else providers.get("runtime", {})
    if not isinstance(value, dict):
        return {}
    result = deepcopy(value)
    result["mode"] = mode
    return result


def _context_matches_control(context, control, runtime):
    if not isinstance(context, dict) or not isinstance(runtime, dict):
        return False
    return (
        context.get("master_sha") == control.get("master_sha")
        and runtime.get("master_sha") == control.get("master_sha")
        and context.get("control_epoch") == control.get("epoch")
        and runtime.get("control_epoch") == control.get("epoch")
        and context.get("workflow_blob_sha") == runtime.get("workflow_blob_sha")
        and runtime.get("workflow_path") == ".github/workflows/knowledge-pipeline.yml"
        and isinstance(context.get("context_digest"), str)
        and SHA256.fullmatch(context["context_digest"]) is not None
        and isinstance(context.get("policy_identity"), str)
        and SHA256.fullmatch(context["policy_identity"]) is not None
        and isinstance(context.get("registry_sha256"), str)
        and SHA256.fullmatch(context["registry_sha256"]) is not None
        and knowledge_batch.shared_context_complete(context)
    )


def _summary(status, **fields):
    return {
        "schema_version": 1,
        "status": status,
        "discovered": 0,
        "due_count": 0,
        "due_source_ids": [],
        "due_carry": [],
        "fetches": 0,
        "suppressed": 0,
        "refreshed": 0,
        "quota_holds": 0,
        "curator_holds": [],
        "quota_reconciliation_required": False,
        "ready_candidate_ids": [],
        "held_candidate_ids": [],
        "receipts": [],
        "publication": "NOT_ATTEMPTED",
        "exceptions": [],
        **fields,
    }


def _record_time_budget_deferral(result, candidate_ids):
    identities = result.get("_time_budget_deferred_candidate_id_set")
    if not isinstance(identities, set):
        identities = {
            ident for ident in result.get(
                "time_budget_deferred_candidate_ids", [],
            )
            if isinstance(ident, str)
        }
        result["_time_budget_deferred_candidate_id_set"] = identities
    identities.update(
        ident for ident in candidate_ids if isinstance(ident, str)
    )
    result["time_budget_deferred_count"] = len(identities)
    result["time_budget_deferred_candidate_ids"] = sorted(identities)[
        :MAX_TIME_BUDGET_DEFERRED_IDENTITIES
    ]


def _finalize_time_budget_deferral_summary(result):
    result.pop("_time_budget_deferred_candidate_id_set", None)
    return result


def _unprocessed_candidate_ids(work, start_index):
    return [
        row["candidate_id"] for row in work[start_index:]
        if isinstance(row, dict) and isinstance(row.get("candidate_id"), str)
    ]


def _record_time_budget_source_deferral(result, due, start_index, identities):
    identities.update(
        row["source_id"] for row in due[start_index:]
        if isinstance(row, dict) and isinstance(row.get("source_id"), str)
    )
    ordered = sorted(identities)
    result["time_budget_deferred_source_count"] = len(ordered)
    result["time_budget_deferred_source_ids"] = ordered[
        :MAX_TIME_BUDGET_DEFERRED_IDENTITIES
    ]


def _persist_deferred_candidates(store, candidates):
    head, state = store.load()
    pending = {}
    for candidate in candidates:
        checked = validate_candidate(candidate)
        ident = checked["candidate_id"]
        existing = pending.get(ident, state["candidates"].get(ident))
        if existing is not None:
            if revision_digest(existing) != revision_digest(checked):
                raise ValueError("deferred_candidate_revision_conflict")
            continue
        available = {**state["candidates"], **pending}
        if not _persisted_dependency_closure_available(checked, available):
            raise ValueError("deferred_candidate_dependency_unavailable")
        pending[ident] = checked
    if pending:
        state["candidates"].update(pending)
        store.commit(head, state)


def _persist_deferred_maintenance_candidates(store, items, start_index):
    _persist_deferred_candidates(
        store,
        [
            item["candidate"] for item in items[start_index:]
            if isinstance(item, dict) and isinstance(item.get("candidate"), dict)
        ],
    )


def _quota_unknown_after_extraction(saved_state, known_quota_unknown, *,
                                    extractor_invoked):
    if isinstance(saved_state, dict):
        return (
            saved_state["budgets"]["curator"]["reconciliation_required"]
            or saved_state["budgets"]["extractor"]["reconciliation_required"]
        )
    return True if extractor_invoked else known_quota_unknown


def operation_status(summary, metrics=None, *, mode="assisted"):
    """Deterministic operational decision, never an effect authorization.

    No free-form messages, paths, prompts, provider output or exception text
    enter the envelope. A later LLM advisory must not bypass these choices.
    Normal cadence is the only retry scheduler; no immediate workflow replay.
    """
    summary = summary if isinstance(summary, dict) else {}
    metrics = metrics if isinstance(metrics, dict) else {}
    deferred_count = summary.get("time_budget_deferred_count", 0)
    if type(deferred_count) is not int or deferred_count < 0:
        deferred_count = 0
    deferred_count = min(deferred_count, 1000)
    deferred_source_count = summary.get("time_budget_deferred_source_count", 0)
    if type(deferred_source_count) is not int or deferred_source_count < 0:
        deferred_source_count = 0
    deferred_source_count = min(deferred_source_count, 1000)
    status = summary.get("status")
    validation = summary.get("validation_reason")
    limit = metrics.get("rate_limit")
    classification, action = "UNKNOWN", "HOLD"
    if isinstance(limit, dict) and limit.get("kind") in {
        "PRIMARY", "SECONDARY", "RATE_LIMIT_UNKNOWN",
    }:
        classification, action = "API_RATE_LIMIT", "WAIT_NEXT_SCHEDULE"
    elif status == "GITHUB_API_RATE_LIMIT_HOLD":
        classification, action = "API_RATE_LIMIT", "WAIT_NEXT_SCHEDULE"
    elif status in {"DENIED", "RECEIPT_AUTHORITY_UNAVAILABLE", "CONTEXT_STALE"}:
        classification, action = "AUTHORITY_UNPROVEN", "OWNER_REQUIRED"
    elif status in {"STATE_UNAVAILABLE", "QUOTA_RECONCILIATION_REQUIRED",
                    "ASSISTED_RECONCILIATION_HOLD", "MANIFEST_MISMATCH",
                    "MERGE_RECONCILIATION_REQUIRED", "ALERT"}:
        classification, action = "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"
    elif status == "AUTONOMOUS_RECONCILIATION_HOLD":
        rows = summary.get("publication_reconciliations")
        last = rows[-1] if isinstance(rows, list) and rows and isinstance(rows[-1], dict) else {}
        if last.get("status") == "PUBLICATION_PENDING":
            classification, action = "PUBLICATION_PENDING", "WAIT_NEXT_SCHEDULE"
        else:
            classification, action = "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"
    elif status in {"WAIT_QUOTA"}:
        classification, action = "PROVIDER_QUOTA", "WAIT_NEXT_SCHEDULE"
    elif status == "TIME_BUDGET_DEFERRED":
        classification, action = "TIME_BUDGET_DEFERRED", "WAIT_NEXT_SCHEDULE"
    elif status == "VALIDATION_HELD":
        if validation in {"CI_NOT_OBSERVED", "CI_WAIT"}:
            classification, action = "CI_PENDING_OR_NOT_OBSERVED", "WAIT_NEXT_SCHEDULE"
        elif validation == "CI_APPROVAL_REQUIRED":
            classification, action = "CI_APPROVAL_REQUIRED", "OWNER_REQUIRED"
        elif validation in {"CI_FAILURE", "CI_TERMINAL_NON_SUCCESS"}:
            classification, action = "CI_NON_SUCCESS", "OWNER_REQUIRED"
        else:
            classification, action = "CI_EVIDENCE_UNPROVEN", "HOLD"
    elif status == "STALE_BATCH_HOLD":
        classification, action = "STALE_BATCH", "OWNER_REQUIRED"
    elif status in {"ACTIVE_BATCH_HELD", "BATCH_PREPARATION_HELD", "MERGE_HELD", "BATCH_HELD"}:
        classification, action = "BATCH_UNSETTLED", "HOLD"
    elif status in {"PUBLICATION_PENDING", "PENDING"}:
        classification, action = "PUBLICATION_PENDING" if status == "PUBLICATION_PENDING" else "BATCH_PENDING", "WAIT_NEXT_SCHEDULE"
    elif status == "ADAPTER_UNAVAILABLE" and summary.get("http_status") in {502, 503, 504}:
        # Ambiguous write failures still require canonical readback, not replay.
        classification, action = "TRANSIENT_API_EVIDENCE", "HOLD"
    elif status == "BATCH_PREPARED":
        classification, action = "BATCH_PREPARED", "OWNER_REQUIRED" if mode == "assisted" else "WAIT_NEXT_SCHEDULE"
    elif status in {"MAINTENANCE_COMPLETE", "MAINTENANCE_STAGED", "HELD"} \
            and summary.get("quota_reconciliation_required") is True:
        classification, action = "RECONCILIATION_REQUIRED", "OWNER_REQUIRED"
    elif status in {"PUBLISHED", "MAINTENANCE_COMPLETE", "NO_ELIGIBLE_CANDIDATES",
                    "NO_ELIGIBLE_COMPONENTS", "OFFLINE", "DISABLED"}:
        classification, action = "NORMAL", "NO_ACTION"
    elif status == "MAINTENANCE_STAGED":
        classification, action = "ATTESTATION_PENDING", "WAIT_NEXT_SCHEDULE"
    elif status in {"HELD", "READY"}:
        classification, action = "CANDIDATE_HELD", "HOLD"
    return {
        "schema_version": 1, "classification": classification, "action": action,
        "allowed_actions": [action] if action == "NO_ACTION" else sorted({action, "HOLD"}),
        "owner_required": action == "OWNER_REQUIRED",
        "effect_authorized": False,
        "time_budget_deferred_count": deferred_count,
        "time_budget_deferred_source_count": deferred_source_count,
    }


def validate_operation_advice(observation, proposal):
    """Accept only an exact typed advisory compatible with the fixed decision.

    This is an offline interface, not a provider route, reservation or
    executor. The caller cannot grant new permissions via a model response.
    """
    if not isinstance(observation, dict) or not isinstance(proposal, dict) \
            or set(proposal) != {"schema_version", "classification", "action"} \
            or type(proposal.get("schema_version")) is not int or proposal["schema_version"] != 1 \
            or proposal.get("classification") != observation.get("classification") \
            or not isinstance(proposal.get("action"), str) \
            or proposal["action"] not in observation.get("allowed_actions", []) \
            or proposal["action"] not in {"NO_ACTION", "WAIT_NEXT_SCHEDULE", "HOLD", "OWNER_REQUIRED"} \
            or observation.get("effect_authorized") is not False:
        raise ValueError("operation_advice_invalid")
    # The original Owner requirement remains visible even if advice is HOLD.
    return {**proposal, "owner_required": observation.get("owner_required") is True
            or proposal["action"] == "OWNER_REQUIRED", "effect_authorized": False}


def reconcile_operational_reservation(endpoint, store, approval_digest):
    """Settle only the exact charged unknown request under stopped Owner authority.

    No inference, refund, cancellation, other State edits or mode changes.
    The production adapter authenticates the current Owner dispatch and the
    terminal historical run; uncertain evidence leaves the reservation held.
    """
    held = {"status": "HOLD"}
    if not isinstance(approval_digest, str) or not SHA256.fullmatch(approval_digest):
        return held
    try:
        runtime = endpoint.operational_reconciliation_runtime()
        control = load_live_control(endpoint)
        if not isinstance(runtime, dict) or runtime.get("approval_digest") != approval_digest \
                or runtime.get("master_sha") != control["master_sha"] \
                or runtime.get("control_epoch") != control["epoch"] \
                or not authorize_mutation(control, control["epoch"], "operational_reconciliation", runtime):
            return held
        head, state = store.load()
        knowledge_state.validate_state(state)
        history = state.get("operational_reconciliations", {})
        if approval_digest in history:
            return {"status": "ALREADY_RECONCILED", "reservation_id": approval_digest}
        row = state.get("operational_budget")
        if not isinstance(row, dict) or row.get("status") != "RESERVED" \
                or knowledge_state.operational_reservation_id(row) != approval_digest \
                or control["epoch"] <= row["epoch"] or runtime["run_id"] == row["run_id"]:
            return held
        proof = endpoint.operational_reconciliation_evidence(deepcopy(row), runtime)
        if not isinstance(proof, dict) or set(proof) != {"target_run_attempt", "target_conclusion"}:
            return held
        updated = deepcopy(state)
        updated["operational_budget"]["status"] = "CHARGED_UNKNOWN"
        updated.setdefault("operational_reconciliations", {})[approval_digest] = {
            "reservation": deepcopy(row), "outcome": "CHARGED_UNKNOWN",
            "approval_run_id": runtime["run_id"],
            "approval_run_attempt": runtime["run_attempt"], "owner_id": runtime["owner_id"],
            "stop_master_sha": control["master_sha"], "stop_epoch": control["epoch"], **proof,
        }
        knowledge_state.validate_state(updated)
        # Recheck authority and writer evidence just before the normal State CAS.
        if load_live_control(endpoint) != control \
                or endpoint.operational_reconciliation_evidence(deepcopy(row), runtime) != proof:
            return held
        new_head = _FencedStore(
            store, endpoint, control["epoch"], runtime, operation="operational_reconciliation",
        ).commit(head, updated)
        read_head, read_state = store.load()
        if read_head != new_head or read_state != updated or load_live_control(endpoint) != control:
            return held
        return {"status": "RECONCILED", "reservation_id": approval_digest,
                "outcome": "CHARGED_UNKNOWN"}
    except Exception:
        # A lost write response is not a success; re-read using the same approval.
        return held


def reconcile_publication(endpoint, store, approval_digest):
    """Settle one Owner-approved scheduled publication without dispatching it."""
    held = {"status": "HOLD"}
    if not isinstance(approval_digest, str) or not SHA256.fullmatch(
        approval_digest,
    ):
        return held
    try:
        runtime = endpoint.publication_reconciliation_runtime()
        control = load_live_control(endpoint)
        if not isinstance(runtime, dict) or runtime.get("owner_verified") is not True \
                or runtime.get("event") != "workflow_dispatch" \
                or runtime.get("master_sha") != control["master_sha"] \
                or runtime.get("control_epoch") != control["epoch"] \
                or not authorize_mutation(
                    control, control["epoch"], "publication_reconciliation",
                    runtime,
                ):
            return held
        head, state = store.load()
        knowledge_state.validate_state(state)
        batch_id = runtime.get("batch_id")
        row = state.get("batches", {}).get(batch_id)
        if not isinstance(row, dict) or row.get("batch_id") != batch_id:
            return held
        if row.get("status") == "PUBLISHED":
            evidence = row.get("publication_evidence")
            approval = evidence.get("approval") if isinstance(evidence, dict) else None
            submitted_evidence_matches = isinstance(evidence, dict) and all(
                type(runtime.get(runtime_field)) is int
                and runtime.get(runtime_field) == evidence.get(evidence_field)
                for runtime_field, evidence_field in (
                    ("pages_run_id", "run_id"),
                    ("pages_run_attempt", "run_attempt"),
                    ("health_run_id", "health_run_id"),
                    ("health_run_attempt", "health_run_attempt"),
                )
            )
            if isinstance(approval, dict) \
                    and approval.get("digest") == approval_digest \
                    and evidence.get("kind") \
                    == "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION" \
                    and submitted_evidence_matches:
                return {
                    "status": "PUBLISHED", "batch_id": batch_id,
                    "manifest_sha256": evidence["manifest_sha256"],
                    "idempotent": True,
                }
            return held
        if row.get("status") != "MERGED":
            return held
        intent = row.get("publication_dispatch")
        if not isinstance(intent, dict) or intent.get("run_id") is not None \
                or row.get("merge_sha") != runtime.get("merge_sha") \
                or runtime.get("state_head") != head \
                or intent.get("attempt") != runtime.get(
                    "expected_dispatch_attempt",
                ):
            return held
        recorded_manifest = row.get("publication_manifest_sha256")
        if recorded_manifest not in {None, intent.get("manifest_sha256")}:
            return held
        for item in row.get("items", []):
            candidate = state.get("candidates", {}).get(item.get("candidate_id"))
            if not isinstance(candidate, dict) \
                    or revision_digest(candidate) != item.get("revision_digest") \
                    or candidate.get("state") not in {"BATCHED", "MERGED"}:
                return held

        verifier = getattr(endpoint, "verify_owner_scheduled_publication", None)
        if not callable(verifier):
            return held
        proof = verifier(deepcopy(row), deepcopy(runtime), deepcopy(control))
        if not isinstance(proof, dict) or set(proof) != {
            "approval_payload", "approval_digest", "publication_evidence",
        }:
            return held
        payload = proof["approval_payload"]
        calculated = knowledge_state.publication_approval_digest(payload)
        if calculated != approval_digest or proof["approval_digest"] != calculated:
            return held
        batch_identity = hashlib.sha256(canonical({
            field: row.get(field)
            for field in (
                "batch_id", "base", "head", "pr_number", "items",
                "record_digests", "file_digests", "expected_tree",
                "policy_identity", "control_epoch", "merge_sha",
            )
        })).hexdigest()
        expected = {
            "repository": "yohi/agent-compass",
            "operation": "reconcile-publication",
            "batch_id": batch_id,
            "batch_identity_sha256": batch_identity,
            "merge_sha": row["merge_sha"],
            "state_head": head,
            "master_sha": control["master_sha"],
            "control_epoch": control["epoch"],
            "dispatch_attempt": intent["attempt"],
            "expected_manifest_sha256": intent["manifest_sha256"],
        }
        if any(payload.get(key) != value for key, value in expected.items()):
            return held
        evidence = proof["publication_evidence"]
        evidence_fields = {
            "kind", "manifest_sha256", "expected_manifest_sha256",
            "build_date", "run_id", "run_attempt", "health_run_id",
            "health_run_attempt", "artifact_id", "artifact_sha256",
            "pages_workflow_id", "health_workflow_id", "model_variables",
        }
        if (
            not isinstance(evidence, dict)
            or set(evidence) != evidence_fields
            or evidence.get("kind") != "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION"
            or evidence.get("expected_manifest_sha256")
            != intent["manifest_sha256"]
            or evidence.get("build_date") != intent["build_date"]
            or evidence.get("run_id") != runtime.get("pages_run_id")
            or evidence.get("run_attempt") != runtime.get("pages_run_attempt")
            or evidence.get("health_run_id") != runtime.get("health_run_id")
            or evidence.get("health_run_attempt")
            != runtime.get("health_run_attempt")
            or not isinstance(evidence.get("manifest_sha256"), str)
            or not SHA256.fullmatch(evidence["manifest_sha256"])
            or not isinstance(evidence.get("artifact_sha256"), str)
            or not SHA256.fullmatch(evidence["artifact_sha256"])
        ):
            return held
        knowledge_state._valid_day(evidence.get("build_date"), "publication_date")
        for field in (
            "run_id", "run_attempt", "health_run_id", "health_run_attempt",
            "artifact_id", "pages_workflow_id", "health_workflow_id",
        ):
            if type(evidence.get(field)) is not int or evidence[field] <= 0:
                return held
        variables = evidence.get("model_variables")
        if not isinstance(variables, dict) or set(variables) != {
            "expected_sha256", "published_sha256", "difference_paths",
            "values_sha256",
        } or variables.get("difference_paths") != [
            "api/v1/model-variables.json",
        ]:
            return held
        for key in ("expected_sha256", "published_sha256", "values_sha256"):
            if not isinstance(variables.get(key), str) \
                    or not SHA256.fullmatch(variables[key]):
                return held
        evidence_bindings = {
            "manifest_sha256": evidence["manifest_sha256"],
            "build_date": evidence["build_date"],
            "pages_workflow_id": evidence["pages_workflow_id"],
            "pages_run_id": evidence["run_id"],
            "pages_run_attempt": evidence["run_attempt"],
            "health_workflow_id": evidence["health_workflow_id"],
            "health_run_id": evidence["health_run_id"],
            "health_run_attempt": evidence["health_run_attempt"],
            "artifact_id": evidence["artifact_id"],
            "artifact_archive_sha256": evidence["artifact_sha256"],
            "model_variables": variables,
        }
        if any(payload.get(key) != value for key, value in evidence_bindings.items()):
            return held
        if endpoint.publication_reconciliation_runtime() != runtime \
                or load_live_control(endpoint) != control \
                or store.load()[0] != head \
                or not endpoint.publication_writers_absent(runtime):
            return held

        updated = deepcopy(state)
        settled = updated["batches"][batch_id]
        settled["publication_dispatch_history"] = deepcopy(
            settled.pop("publication_dispatch"),
        )
        settled.update({
            "status": "PUBLISHED",
            "publication_manifest_sha256": intent["manifest_sha256"],
            "published_build_date": evidence["build_date"],
            "published_run_id": evidence["run_id"],
            "published_run_attempt": evidence["run_attempt"],
            "published_manifest_sha256": evidence["manifest_sha256"],
            "publication_evidence": {
                **deepcopy(evidence),
                "approval": {
                    "digest": calculated,
                    "payload": deepcopy(payload),
                    "owner_id": runtime["owner_id"],
                    "run_id": runtime["run_id"],
                    "run_attempt": runtime["run_attempt"],
                    "workflow_id": runtime["workflow_id"],
                },
            },
        })
        for item in settled.get("items", []):
            updated["candidates"][item["candidate_id"]]["state"] = "MERGED"
        knowledge_state.validate_state(updated)
        if load_live_control(endpoint) != control \
                or endpoint.publication_reconciliation_runtime() != runtime \
                or not endpoint.publication_writers_absent(runtime):
            return held
        new_head = _FencedStore(
            store, endpoint, control["epoch"], runtime,
            operation="publication_reconciliation",
        ).commit(head, updated)
        read_head, readback = store.load()
        if read_head != new_head or readback != updated \
                or load_live_control(endpoint) != control:
            return held
        return {
            "status": "PUBLISHED", "batch_id": batch_id,
            "manifest_sha256": evidence["manifest_sha256"],
        }
    except Exception:
        return held


def operational_advisory(summary, metrics, endpoint, store, runtime, env, clock):
    """One bounded free-only request for ambiguous HOLD, never effect authority.

    Persist the reservation before sending and retain it on any uncertain
    outcome. The regular pipeline owns all effects and its normal cadence.
    """
    import advisory

    def outcome(status, owner=False):
        return {"status": status, "owner_required": owner, "effect_authorized": False}

    if runtime.get("mode") != "autonomous":
        return outcome("DISABLED")
    try:
        head, state = store.load()
        knowledge_state.validate_state(state)
        if state.get("operational_budget", {}).get("status") == "RESERVED":
            return outcome("RECONCILIATION_REQUIRED", True)
    except Exception:
        return outcome("STATE_UNAVAILABLE", True)
    if env.get("KNOWLEDGE_OPERATION_ADVICE_ENABLED") != "true":
        return outcome("DISABLED")
    observation = operation_status(summary, metrics, mode="autonomous")
    if observation["action"] != "HOLD" or observation["classification"] not in {
        "UNKNOWN", "BATCH_UNSETTLED", "CI_EVIDENCE_UNPROVEN", "TRANSIENT_API_EVIDENCE",
    }:
        return outcome("NOT_NEEDED")
    if state["budgets"]["curator"]["reconciliation_required"] \
            or state["budgets"]["extractor"]["reconciliation_required"]:
        return outcome("QUOTA_RECONCILIATION_REQUIRED", True)
    key = env.get("KNOWLEDGE_OPERATION_OPENROUTER_KEY")
    model = env.get("KNOWLEDGE_OPERATION_OPENROUTER_MODEL")
    if env.get("KNOWLEDGE_OPERATION_FREE_TIER_CONFIRMED") != "true" \
            or not isinstance(key, str) or not key \
            or key == env.get("OPENROUTER_API_KEY") \
            or not advisory.valid_model("openrouter", model):
        return outcome("FREE_ROUTE_UNAVAILABLE", True)
    try:
        control = load_live_control(endpoint)
        if control["master_sha"] != runtime.get("master_sha") \
                or not authorize_mutation(control, runtime.get("control_epoch"), "inference", runtime):
            return outcome("AUTHORITY_UNPROVEN", True)
        # Catalog read cannot invoke inference; exact free variant, zero prices.
        if not advisory.openrouter_free(model, key):
            return outcome("FREE_ROUTE_UNAVAILABLE", True)
        reservation = knowledge_state.reserve_operational_advice(state, runtime, _now_utc(clock))
        if reservation != "RESERVED":
            return outcome(reservation, reservation == "RECONCILIATION_REQUIRED")
        reserved = deepcopy(state["operational_budget"])
        fenced = _FencedStore(store, endpoint, control["epoch"], runtime, operation="reservation")
        fenced.commit(head, state)
        _, persisted = store.load()
        if persisted.get("operational_budget") != reserved:
            return outcome("RECONCILIATION_REQUIRED", True)
        # The only additional decision is whether an ambiguous hold needs
        # Owner escalation. No log text, candidate text, tools or commands.
        observation["allowed_actions"] = ["HOLD", "OWNER_REQUIRED"]
        prompt = json.dumps(observation, sort_keys=True)
        payload = {
            "model": model, "stream": False, "max_tokens": 256,
            "messages": [
                {"role": "system", "content": "Choose HOLD or OWNER_REQUIRED for the fixed operational observation. Return only JSON with schema_version=1, the unchanged classification and action. No tools or commands."},
                {"role": "user", "content": prompt},
            ],
            "provider": {"allow_fallbacks": False,
                         "max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0}},
        }
        exchange = advisory._prepare_http_json(
            advisory.ENDPOINTS["openrouter"] + "/chat/completions", key, payload, limit=16384,
        )
        response = execute_fenced_effect(
            endpoint, expected_epoch=control["epoch"], operation="inference",
            runtime=runtime, effect=exchange,
        )
        if response.get("status") != "COMPLETED":
            return outcome("RECONCILIATION_REQUIRED", True)
        # Only a complete response on the requested route settles the charge.
        data = response.get("value")
        if not isinstance(data, dict) or data.get("model") != model:
            return outcome("RECONCILIATION_REQUIRED", True)
        head, updated = store.load()
        if updated.get("operational_budget") != reserved:
            return outcome("RECONCILIATION_REQUIRED", True)
        updated["operational_budget"]["status"] = "FINISHED"
        _FencedStore(store, endpoint, control["epoch"], runtime).commit(head, updated)
        if store.load()[1].get("operational_budget") != updated["operational_budget"]:
            return outcome("RECONCILIATION_REQUIRED", True)
        try:
            choices = data["choices"]
            choice = choices[0]
            if len(choices) != 1 or choice["finish_reason"] != "stop" \
                    or choice["message"].get("tool_calls"):
                raise ValueError("operation_response")
            proposal = advisory.parse_provider_content(choice["message"]["content"], limit=4096)
            advice = validate_operation_advice(observation, proposal)
        except (KeyError, TypeError, ValueError, IndexError):
            return outcome("INVALID_ADVICE", True)
        return {"status": "ADVISED", **advice}
    except Exception:
        # Never replay a provider request or remove a potentially durable reservation.
        return outcome("RECONCILIATION_REQUIRED", True)


# Curator outcomes are diagnostics, never evidence or authorization. Only
# fixed codes may leave the provider boundary; arbitrary exception text may
# contain source material, credentials or other untrusted data.
_CURATOR_HOLD_REASONS = frozenset({
    "WAIT_QUOTA", "no_free_curator_route", "prompt_unavailable",
    "candidate_attempt_limit", "technical_recovery_exhausted",
    "receipt_attestation_pending", "attestation_pending", "curator_inputs",
    "context_invalid", "context_authority_mismatch", "candidate_context_unavailable",
    "candidate_not_validated", "candidate_state_mismatch",
    "pending_operation_reservation_missing",
    "noncuration_candidate_has_reserved_attempt", "receipt_conflict",
    "receipt_lookup_unavailable", "multiple_authenticated_receipts",
    "pending_operation_receipt_unavailable", "pending_operation_receipt_mismatch",
    "noncuration_candidate_receipt_contradiction", "pending_operation_type_mismatch",
    "revision_limit", "revision_evidence_unavailable", "confirmation_requires_evidence",
    "evidence_expansion_limit", "evidence_expansion_unavailable",
    "terminal_candidate", "authenticated_receipt_unavailable",
    "attestation_recovery_exhausted", "live_control_changed_before_inference",
    "inference_reconcile_required", "inference_reconciled_without_result",
    "inference_reservation_unresolved", "historical_receipt_settled",
    "historical_receipt_owner_required", "receipt_authority_unavailable",
    "curator_route_unavailable", "curator_routes_unavailable",
})
_CURATOR_WAIT_REASONS = frozenset({
    "reconciliation_required", "curator_provider_blocked",
    "curator_daily_limit", "curator_monthly_limit", "curator_minimum_interval",
    "quota_unavailable",
})


def _curator_hold(result, candidate_id, curated):
    outcome = curated if isinstance(curated, dict) else {}
    state = outcome.get("state")
    reason = outcome.get("reason")
    # The current curator persists RECOVERABLE and returns WAIT_QUOTA as a
    # reason, not a candidate state. Retain the historical adapter shape
    # for diagnostics only; neither shape can authorize publication.
    quota_wait = state == "WAIT_QUOTA" or (
        state == "RECOVERABLE" and reason == "WAIT_QUOTA"
    )
    if quota_wait:
        result["quota_holds"] += 1
        wait_reason = outcome.get("wait_reason")
        reason = "WAIT_QUOTA"
        detail = (wait_reason if isinstance(wait_reason, str)
                  and wait_reason in _CURATOR_WAIT_REASONS else "quota_unavailable")
        row = {"candidate_id": candidate_id, "reason": reason, "wait_reason": detail}
    else:
        safe_reason = (reason if isinstance(reason, str) and reason in _CURATOR_HOLD_REASONS
                       and reason != "WAIT_QUOTA" else "curation_not_eligible")
        row = {"candidate_id": candidate_id, "reason": safe_reason}
    result["curator_holds"].append(row)
    result["held_candidate_ids"].append(candidate_id)


def _receipt_summary(candidate_id, result):
    if not isinstance(result, dict):
        return None
    pointer = result.get("pointer")
    decision = result.get("decision")
    if not isinstance(pointer, dict) or not isinstance(decision, dict) \
            or type(pointer.get("issue_number")) is not int \
            or type(pointer.get("comment_id")) is not int \
            or not isinstance(pointer.get("receipt_sha256"), str) \
            or SHA256.fullmatch(pointer["receipt_sha256"]) is None \
            or decision.get("kind") not in {"CURATOR", "MAINTENANCE"}:
        return None
    return {
        "candidate_id": candidate_id,
        "kind": decision["kind"],
        "issue_number": pointer["issue_number"],
        "comment_id": pointer["comment_id"],
        "receipt_sha256": pointer["receipt_sha256"],
    }


def _maintenance_candidate_context(
    context, candidate, observation, source, fetched, today,
):
    candidate_contexts = context.get("candidate_contexts", {})
    bindings = candidate_contexts.get(candidate["candidate_id"]) \
        if isinstance(candidate_contexts, dict) else None
    result = deepcopy(bindings) if isinstance(bindings, dict) else {}
    result.update({
        "verified_evidence": deepcopy(candidate["evidence"]),
        "evidence_digest": hashlib.sha256(canonical(candidate["evidence"])).hexdigest(),
        "context_digest": context.get("context_digest"),
        "policy_identity": context.get("policy_identity"),
        "master_sha": context.get("master_sha"),
        "workflow_blob_sha": context.get("workflow_blob_sha"),
        "control_epoch": context.get("control_epoch"),
        "verified_prior_decision_pointer": deepcopy(
            observation.get("prior_decision_pointer"),
        ),
        "observation_id": observation.get("observation_id"),
        "operation_kind": observation.get("operation_kind"),
        "source_sha256": observation.get("source_sha256"),
        "locator_digest": observation.get("locator_digest"),
        "today_utc": today,
    })
    if isinstance(source, dict):
        sources = result.get("sources")
        sources = deepcopy(sources) if isinstance(sources, dict) else {}
        sources[source["id"]] = deepcopy(source)
        result["sources"] = sources
    if isinstance(fetched, dict) and isinstance(fetched.get("normalized_content"), str):
        snapshots = result.get("source_snapshots")
        snapshots = deepcopy(snapshots) if isinstance(snapshots, dict) else {}
        snapshots[candidate["source_id"]] = {
            "final_url": fetched.get("final_url"),
            "normalized_content": fetched["normalized_content"],
            "complete": fetched.get("complete") is True,
            "sha256": fetched.get("sha256"),
        }
        result["source_snapshots"] = snapshots
    for field in ("targets", "selection_registry", "conflicts"):
        if field not in result and field in context:
            result[field] = deepcopy(context[field])
    return result


def _observed_candidate_context(candidate, context, source, fetched, today):
    """Bind a newly observed semantic candidate to its exact current excerpts."""
    try:
        value = validate_candidate(candidate)
        content = fetched.get("normalized_content") if isinstance(fetched, dict) else None
        source_hash = fetched.get("sha256") if isinstance(fetched, dict) else None
        if not isinstance(content, str) or fetched.get("complete") is not True \
                or fetched.get("final_url") != source.get("url") \
                or not isinstance(source_hash, str) \
                or hashlib.sha256(content.encode("utf-8")).hexdigest() != source_hash:
            return None
        snapshots = context.setdefault("source_snapshots", {})
        snapshots[source["id"]] = {
            "final_url": source["url"],
            "normalized_content": content,
            "complete": True,
            "sha256": source_hash,
        }
        source_context = []
        for evidence in value["evidence"]:
            evidence_source_id = evidence["source_id"]
            snapshot = snapshots.get(evidence_source_id)
            if not isinstance(snapshot, dict) \
                    or snapshot.get("complete") is not True \
                    or snapshot.get("sha256") != evidence["source_sha256"]:
                return None
            evidence_content = snapshot.get("normalized_content")
            locator = evidence["locator"]
            start, end = locator["start"], locator["end"]
            if not isinstance(evidence_content, str) or locator.get("unit") != "unicode-codepoint" \
                    or start < 0 or end <= start \
                    or end > len(evidence_content) \
                    or hashlib.sha256(evidence_content.encode("utf-8")).hexdigest() \
                    != evidence["source_sha256"]:
                return None
            excerpt = evidence_content[start:end]
            if hashlib.sha256(excerpt.encode("utf-8")).hexdigest() \
                    != locator["excerpt_sha256"]:
                return None
            source_row = context.get("sources", {}).get(evidence_source_id)
            if not isinstance(source_row, dict):
                source_row = source if evidence_source_id == source["id"] else None
            if not isinstance(source_row, dict) \
                    or snapshot.get("final_url") != source_row.get("url"):
                return None
            if compass.source_suspended(source_row):
                return None
            source_context.append({
                "source_id": evidence_source_id,
                "url": source_row["url"],
                "publisher": source_row.get("publisher"),
                "source_sha256": evidence["source_sha256"],
                "complete": True,
                "excerpt": excerpt[:2000],
                "preceding_context": evidence_content[max(0, start - 240):start],
                "following_context": evidence_content[end:min(len(evidence_content), end + 240)],
                "excerpt_truncated": len(excerpt) > 2000,
            })
        if not source_context or len(canonical(source_context)) > 10_000:
            return None
        targets = context.get("targets", {})
        practices = context.get("practices", {})
        return {
            "candidate_revision_digest": revision_digest(value),
            "candidate_reobservation_digest": _reobservation_digest(value),
            "verified_evidence": deepcopy(value["evidence"]),
            "evidence_digest": hashlib.sha256(
                canonical(value["evidence"]),
            ).hexdigest(),
            "context_digest": context.get("context_digest"),
            "policy_identity": context.get("policy_identity"),
            "master_sha": context.get("master_sha"),
            "workflow_blob_sha": context.get("workflow_blob_sha"),
            "control_epoch": context.get("control_epoch"),
            "today_utc": today,
            "source_context": source_context,
            "current_records": {
                "target": deepcopy(targets.get(value["target"]))
                if isinstance(targets, dict) else None,
                "practices": [
                    deepcopy(row) for row in practices.values()
                    if isinstance(row, dict) and row.get("target") == value["target"]
                ][:25] if isinstance(practices, dict) else [],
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
            "source_snapshots": deepcopy(snapshots),
            "sources": deepcopy(context.get("sources", {})),
            "targets": deepcopy(targets),
            "practices": deepcopy(practices),
        }
    except (KeyError, TypeError, ValueError, UnicodeError):
        return None


def _reobservation_digest(candidate):
    """Bind all immutable candidate content except the observation timestamp."""
    normalized = deepcopy(candidate)
    normalized["provenance"]["checked_at"] = "2000-01-01T00:00:00Z"
    return revision_digest(normalized)


def _staged_evidence_matches(candidate, binding, context):
    """Verify a revision-bound, complete evidence snapshot before promotion."""
    try:
        if not isinstance(binding, dict) \
                or (binding.get("candidate_revision_digest") != revision_digest(candidate)
                    and binding.get("candidate_reobservation_digest") != _reobservation_digest(candidate)) \
                or binding.get("verified_evidence") != candidate["evidence"] \
                or not candidate["evidence"] \
                or binding.get("evidence_digest") != hashlib.sha256(
                    canonical(candidate["evidence"]),
                ).hexdigest():
            return False
        for field in ("context_digest", "policy_identity", "master_sha",
                      "workflow_blob_sha", "control_epoch"):
            if binding.get(field) != context.get(field):
                return False
        rows = binding.get("source_context")
        snapshots = binding.get("source_snapshots")
        if not isinstance(rows, list) or len(rows) != len(candidate["evidence"]) \
                or not isinstance(snapshots, dict):
            return False
        for evidence, row in zip(candidate["evidence"], rows):
            snapshot = snapshots[evidence["source_id"]]
            content = snapshot["normalized_content"]
            locator = evidence["locator"]
            start, end = locator["start"], locator["end"]
            if not isinstance(content, str) or snapshot.get("complete") is not True \
                    or hashlib.sha256(content.encode("utf-8")).hexdigest() != evidence["source_sha256"] \
                    or snapshot.get("sha256") != evidence["source_sha256"] \
                    or locator.get("unit") != "unicode-codepoint" \
                    or type(start) is not int or type(end) is not int \
                    or start < 0 or end <= start or end > len(content) \
                    or hashlib.sha256(content[start:end].encode("utf-8")).hexdigest() \
                    != locator["excerpt_sha256"] \
                    or not isinstance(row, dict) \
                    or row.get("source_id") != evidence["source_id"] \
                    or row.get("source_sha256") != evidence["source_sha256"] \
                    or row.get("complete") is not True \
                    or row.get("url") != snapshot.get("final_url") \
                    or row.get("excerpt") != content[start:end][:2000]:
                return False
        return True
    except (KeyError, TypeError, ValueError, UnicodeError):
        return False


def _candidate_result(candidate, result, context, runtime, endpoint, authority):
    try:
        value = validate_candidate(candidate)
    except (TypeError, ValueError, KeyError):
        return False
    if not isinstance(result, dict) or result.get("authenticated") is not True:
        return False
    resolved = result.get("candidate")
    decision = result.get("decision")
    pointer = result.get("pointer")
    if not isinstance(resolved, dict) or not isinstance(decision, dict) \
            or not isinstance(pointer, dict):
        return False
    try:
        resolved = validate_candidate(resolved)
    except (TypeError, ValueError, KeyError):
        return False
    evidence_digest = hashlib.sha256(canonical(value["evidence"])).hexdigest()
    structurally_valid = (
        resolved["candidate_id"] == value["candidate_id"]
        and revision_digest(resolved) == revision_digest(value)
        and result.get("state") == "CURATED"
        and resolved["state"] == "CURATED"
        and decision.get("kind") == "CURATOR"
        and decision.get("verdict") == "ADOPT"
        and decision.get("semantic_risk") in {"LOW", "MODERATE"}
        and decision.get("candidate_id") == value["candidate_id"]
        and decision.get("revision_digest") == revision_digest(value)
        and decision.get("evidence_digest") == evidence_digest
        and decision.get("evidence_digest") == context.get("evidence_digest")
        and decision.get("context_digest") == context.get("context_digest")
        and decision.get("policy_identity") == context.get("policy_identity")
        and decision.get("workflow_path") == ".github/workflows/knowledge-pipeline.yml"
        and decision.get("workflow_blob_sha") == context.get("workflow_blob_sha")
        and decision.get("control_epoch") == context.get("control_epoch")
        and decision.get("repository") == REPOSITORY
        and set(pointer) == {"issue_number", "comment_id", "receipt_sha256"}
        and type(pointer.get("issue_number")) is int and pointer["issue_number"] > 0
        and type(pointer.get("comment_id")) is int and pointer["comment_id"] > 0
        and isinstance(pointer.get("receipt_sha256"), str)
        and SHA256.fullmatch(pointer["receipt_sha256"]) is not None
        and pointer["receipt_sha256"] == hashlib.sha256(canonical(decision)).hexdigest()
    )
    if not structurally_valid or not isinstance(authority, dict):
        return False
    issuer = {
        field: decision.get(field)
        for field in ("run_id", "run_attempt", "job_id")
    }
    if any(type(value) is not int or value <= 0 for value in issuer.values()):
        return False
    receipt_authority = deepcopy(authority)
    receipt_authority.update(issuer)
    try:
        receipt_context, receipt_authority = knowledge_state.compatible_curator_receipt_context(
            decision.get("master_sha"), decision.get("workflow_blob_sha"),
            context, endpoint, receipt_authority,
        )
        receipt_context["reservation_id"] = decision.get("reservation_id")
        authenticated = knowledge_state.authenticate_receipt(
            pointer, value, receipt_context, endpoint, receipt_authority,
        )
    except Exception:
        return False
    return authenticated == decision


def _maintenance_receipt(candidate, result, observation, context, endpoint, authority):
    if not isinstance(result, dict):
        return None
    try:
        checked_candidate = validate_candidate(candidate)
        returned_candidate = validate_candidate(result.get("candidate"))
        pointer = result.get("pointer")
        if revision_digest(returned_candidate) != revision_digest(checked_candidate) \
                or returned_candidate["candidate_id"] != checked_candidate["candidate_id"] \
                or not isinstance(pointer, dict) \
                or set(pointer) != {"issue_number", "comment_id", "receipt_sha256"} \
                or type(pointer.get("issue_number")) is not int or pointer["issue_number"] <= 0 \
                or type(pointer.get("comment_id")) is not int or pointer["comment_id"] <= 0 \
                or not isinstance(pointer.get("receipt_sha256"), str) \
                or not SHA256.fullmatch(pointer["receipt_sha256"]):
            return None
        receipt = knowledge_state.authenticate_receipt(
            pointer, checked_candidate, context, endpoint, authority,
        )
    except Exception:
        return None
    if not isinstance(receipt, dict) \
            or receipt.get("kind") != "MAINTENANCE" \
            or receipt.get("candidate_id") != checked_candidate["candidate_id"] \
            or receipt.get("revision_digest") != revision_digest(checked_candidate) \
            or receipt.get("operation_kind") != observation.get("operation_kind") \
            or receipt.get("observation_id") != observation.get("observation_id") \
            or receipt.get("source_sha256") != checked_candidate["source_sha256"] \
            or receipt.get("context_digest") != context.get("context_digest") \
            or receipt.get("policy_identity") != context.get("policy_identity") \
            or receipt.get("master_sha") != context.get("master_sha") \
            or receipt.get("workflow_blob_sha") != context.get("workflow_blob_sha") \
            or receipt.get("control_epoch") != context.get("control_epoch") \
            or pointer["receipt_sha256"] != hashlib.sha256(canonical(receipt)).hexdigest():
        return None
    return receipt


def _recover_ready_maintenance(
    candidate, context, source_index, today, endpoint, authority,
):
    """Recover one READY candidate only from its current authenticated receipt."""
    candidate_contexts = context.get("candidate_contexts", {})
    candidate_bindings = candidate_contexts.get(candidate["candidate_id"]) \
        if isinstance(candidate_contexts, dict) else None
    receipt_context = deepcopy(context)
    if isinstance(candidate_bindings, dict):
        receipt_context.update(deepcopy(candidate_bindings))
    # Snapshot-level policy and authority identities are current and therefore
    # take precedence over any candidate-scoped cached binding.
    for field in (
        "context_digest", "policy_identity", "master_sha",
        "workflow_blob_sha", "control_epoch",
    ):
        receipt_context[field] = context.get(field)
    try:
        recovered = knowledge_state.recover_maintenance_receipt_for_candidate(
            candidate, receipt_context, endpoint, authority,
        )
    except Exception:
        return None
    if not isinstance(recovered, dict) or recovered.get("status") != "AUTHENTICATED":
        return None
    receipt = recovered.get("receipt")
    pointer = recovered.get("pointer")
    observation = recovered.get("observation")
    if not isinstance(receipt, dict) or not isinstance(pointer, dict) \
            or not isinstance(observation, dict):
        return None

    source = source_index.get(candidate["source_id"])
    if source is None:
        sources = context.get("sources")
        if isinstance(sources, dict):
            source = sources.get(candidate["source_id"])
        elif isinstance(sources, list):
            source = next(
                (row for row in sources
                 if isinstance(row, dict)
                 and row.get("id") == candidate["source_id"]),
                None,
            )
    if not isinstance(source, dict):
        return None
    maintenance_context = _maintenance_candidate_context(
        context, candidate, observation, source, None, today,
    )
    verified = _maintenance_receipt(
        candidate,
        {"candidate": candidate, "pointer": pointer},
        observation,
        maintenance_context,
        endpoint,
        authority,
    )
    if verified != receipt:
        return None
    result = {
        "candidate": deepcopy(candidate),
        "pointer": deepcopy(pointer),
        "authenticated": True,
        "decision": deepcopy(verified),
    }
    return result, observation, maintenance_context


def _receipt_authority(providers, endpoint, control, runtime):
    getter = getattr(endpoint, "receipt_authority", None)
    try:
        configured = getter() if callable(getter) else providers.get("receipt_authority")
    except Exception:
        return None
    if not isinstance(configured, dict):
        return None
    authority = deepcopy(configured)
    authority.update({
        "repository": REPOSITORY,
        "master_sha": control["master_sha"],
        "workflow_path": ".github/workflows/knowledge-pipeline.yml",
        "workflow_blob_sha": runtime.get("workflow_blob_sha"),
        "run_id": runtime.get("run_id"),
        "run_attempt": runtime.get("run_attempt"),
        "job_id": runtime.get("job_id"),
        "control_epoch": control["epoch"],
    })
    return authority


def _receipt_authority_ready(providers, endpoint, control, runtime):
    authority = _receipt_authority(providers, endpoint, control, runtime)
    if not isinstance(authority, dict):
        return False
    try:
        knowledge_state.validate_receipt_authority(authority)
    except (KeyError, TypeError, ValueError):
        return False
    return all(
        type(authority.get(field)) is int and authority[field] > 0
        for field in ("run_id", "run_attempt", "job_id")
    )


def _batch_context(context, curated_results):
    result = deepcopy(context)
    receipts = result.get("receipts", {})
    candidate_contexts = result.get("candidate_contexts", {})
    if not isinstance(receipts, dict) or not isinstance(candidate_contexts, dict):
        return None
    receipts.update(deepcopy(curated_results))
    for candidate_id in curated_results:
        candidate_contexts.setdefault(candidate_id, deepcopy(context))
    result["receipts"] = receipts
    result["candidate_contexts"] = candidate_contexts
    return result


def _prepare_and_publish(ready, curated_results, context, store, endpoint,
                         control, runtime, mode, result, *, expected_batch_id=None,
                         runtime_budget=None):
    if runtime_budget is not None \
            and not runtime_budget.can_start_finalization(
                knowledge_runtime_budget.FINALIZATION_RESERVE_SECONDS,
            ):
        deferred = sorted({
            candidate["candidate_id"] for candidate in ready
            if isinstance(candidate, dict)
            and isinstance(candidate.get("candidate_id"), str)
        })
        _record_time_budget_deferral(result, deferred)
        result["status"] = "TIME_BUDGET_DEFERRED"
        return
    batch_context = _batch_context(context, curated_results)
    if batch_context is None:
        return
    try:
        plan = knowledge_batch.plan_batch(ready, batch_context)
    except Exception:
        result["status"] = "BATCH_HELD"
        result["exceptions"].append({"reason": "batch_planning_failed"})
        result["held_candidate_ids"] = sorted(set(
            result["held_candidate_ids"] + result["ready_candidate_ids"]
        ))
        result["ready_candidate_ids"] = []
        return
    if plan.get("omission_reasons"):
        result["batch_omissions"] = deepcopy(plan["omission_reasons"])
    if plan.get("status") == "NO_ELIGIBLE_COMPONENTS":
        result["status"] = "NO_ELIGIBLE_COMPONENTS"
        result["held_candidate_ids"] = sorted(set(
            result["held_candidate_ids"] + result["ready_candidate_ids"]
        ))
        result["ready_candidate_ids"] = []
        return
    if expected_batch_id is not None and plan["batch_id"] != expected_batch_id:
        result["status"] = "ACTIVE_BATCH_HELD"
        result["batch_id"] = expected_batch_id
        return
    result["batch_id"] = plan["batch_id"]
    result["batch_status"] = "PLANNED"
    fenced_store = _FencedStore(store, endpoint, control["epoch"], runtime)
    fenced_endpoint = _FencedEndpoint(endpoint, control["epoch"], runtime)
    try:
        prepared = knowledge_batch.prepare_batch(plan, fenced_endpoint, fenced_store)
    except Exception:
        result["status"] = "BATCH_PREPARATION_HELD"
        result["batch_status"] = "RECONCILE_REQUIRED"
        result["exceptions"].append({"reason": "batch_preparation_unavailable"})
        return
    result["batch_status"] = prepared.get("status", "PREPARED")
    if mode == "assisted":
        result["status"] = "BATCH_PREPARED"
        return

    authority_getter = getattr(endpoint, "validation_authority", None)
    try:
        authority = authority_getter(plan) if callable(authority_getter) else None
        if not isinstance(authority, dict):
            raise ValueError("validation_authority_unavailable")
        validated = knowledge_batch.validate_batch(
            plan, plan["base"], prepared["head"], endpoint, authority,
        )
    except Exception:
        result["status"] = "VALIDATION_HELD"
        result["batch_status"] = "PREPARED"
        result["exceptions"].append({"reason": "trusted_validation_unavailable"})
        reason = getattr(endpoint, "_validation_denial_reason", None)
        if isinstance(reason, str) and reason in {
            "CI_EVIDENCE_UNAVAILABLE", "CI_NOT_OBSERVED", "CI_WAIT",
            "CI_APPROVAL_REQUIRED", "CI_FAILURE", "CI_TERMINAL_NON_SUCCESS",
        }:
            result["validation_reason"] = reason
        return
    if not isinstance(validated, dict) or validated.get("valid") is not True \
            or validated.get("head") != prepared.get("head") \
            or validated.get("base") != plan.get("base"):
        result["status"] = "VALIDATION_HELD"
        result["batch_status"] = "PREPARED"
        result["exceptions"].append({"reason": "trusted_validation_rejected"})
        return

    merge = getattr(fenced_endpoint, "merge_batch", None)
    if not callable(merge):
        result["status"] = "MERGE_HELD"
        result["batch_status"] = "PREPARED"
        return
    try:
        merge(plan["batch_id"], plan["base"], prepared["head"], validated)
    except Exception:
        # The merge response can be lost after GitHub applied it. Resume always
        # proves canonical ancestry before recording or dispatching publication.
        pass
    _, state = store.load()
    persisted = state["batches"].get(plan["batch_id"])
    if not isinstance(persisted, dict):
        result["status"] = "MERGE_RECONCILIATION_REQUIRED"
        result["batch_status"] = "RECONCILE_REQUIRED"
        return
    # The merge-to-resume hop is already authorized: propagate the checked
    # runtime instead of re-deriving identity from ambient variables, while
    # resume still re-reads live control before every fenced effect.
    publication = resume(persisted, endpoint, store, runtime=runtime)
    result["batch_status"] = publication.get("status", "RECONCILE_REQUIRED")
    result["publication"] = publication.get("status", "NOT_ATTEMPTED")
    if publication.get("manifest_sha256") is not None:
        result["manifest_sha256"] = publication["manifest_sha256"]
    if publication.get("source_commit") is not None:
        result["publication_source_commit"] = publication["source_commit"]
    result["status"] = publication.get("status", "PUBLICATION_PENDING")


def _due_carry(sources, evidence, observations, today, selected):
    selected_ids = {row["source_id"] for row in selected}
    remaining = []
    for row in sources:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        if row["id"] in selected_ids:
            continue
        if knowledge_domains.select_revalidation(
            [row], evidence, observations, today, limit=1,
        ):
            remaining.append(row["id"])
    return sorted(remaining)


def _active_revalidation_sources(sources, registry_sources):
    if not isinstance(registry_sources, dict):
        return list(sources)
    return [
        row for row in sources
        if not compass.source_suspended(registry_sources.get(row.get("id"), {}))
    ]


def _dependency_closed_discoveries(discovered, state):
    """Admit new discoveries only with an eligible, complete dependency closure."""
    if not isinstance(discovered, list) or not isinstance(state, dict):
        return [], []
    existing = state.get("candidates")
    if not isinstance(existing, dict):
        return [], []
    eligible_states = {
        "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE", "CURATED", "READY",
    }
    available = {
        ident: candidate for ident, candidate in existing.items()
        if isinstance(candidate, dict)
        and candidate.get("state") in eligible_states
    }
    new = {}
    rejected = set()
    for candidate in discovered:
        if not isinstance(candidate, dict):
            continue
        try:
            checked = validate_candidate(candidate)
        except (TypeError, ValueError, KeyError):
            continue
        ident = checked["candidate_id"]
        if ident in existing:
            continue
        prior = new.get(ident)
        if prior is not None and revision_digest(prior) != revision_digest(checked):
            rejected.add(ident)
            new.pop(ident, None)
            continue
        if ident not in rejected:
            new[ident] = checked
    if not new:
        return [], sorted(rejected)
    combined = list(available.values()) + list(new.values())
    try:
        groups = knowledge_domains.dependency_groups(
            combined, state.get("migration", {}).get("canonical_records", {}),
        )
    except (TypeError, ValueError):
        groups = [[candidate] for candidate in new.values()]
    admitted = []
    for group in groups:
        try:
            ordered = knowledge_domains._ordered_group(group)
        except (TypeError, ValueError):
            rejected.update(
                item["candidate_id"] for item in group
                if item["candidate_id"] in new
            )
            continue
        admitted.extend(
            item for item in ordered if item["candidate_id"] in new
        )
    admitted_ids = {item["candidate_id"] for item in admitted}
    rejected.update(set(new) - admitted_ids)
    return admitted, sorted(rejected)


def _persisted_dependency_closure_available(candidate, persisted_candidates):
    """Require every persisted dependency ancestor to remain eligible."""
    eligible_states = {
        "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE", "CURATED", "READY",
    }
    visiting = set()
    verified = set()

    def visit(candidate_id):
        if candidate_id in verified:
            return True
        if candidate_id in visiting:
            return False
        persisted = persisted_candidates.get(candidate_id)
        if not isinstance(persisted, dict):
            return False
        try:
            checked = validate_candidate(persisted)
        except (TypeError, ValueError, KeyError):
            return False
        if checked["candidate_id"] != candidate_id \
                or checked["state"] not in eligible_states:
            return False
        visiting.add(candidate_id)
        if not all(visit(dependency) for dependency in checked["dependencies"]):
            visiting.remove(candidate_id)
            return False
        visiting.remove(candidate_id)
        verified.add(candidate_id)
        return True

    return all(visit(dependency) for dependency in candidate["dependencies"])


def _select_resume_sources(due, extraction_pending, candidate_groups, eligible,
                           blocked, today, *, candidate_group_eligible=None):
    """Allocate complete candidate groups, not isolated secondary sources."""
    selected = list(due)
    initially_present = {row["source_id"] for row in selected}
    limit = knowledge_domains._REVALIDATION_SLOTS
    protected = set(extraction_pending)
    candidate_group_eligible = candidate_group_eligible or {}
    # Preserve routine revalidation slots from candidate-context resumption.
    # Changed-only rows are not part of that reservation.
    routine = [row["source_id"] for row in selected
               if row.get("priority") == "DUE" and row.get("reason") != "changed"]
    protected.update(routine[:knowledge_domains._REVALIDATION_RESERVED_NONURGENT])

    def order(ident):
        return hashlib.sha256((today + "\0" + ident).encode()).hexdigest(), ident

    def fit(required, reason, allowed):
        present = {row["source_id"] for row in selected}
        missing = required - present
        if required & blocked or not missing <= allowed \
                or not (required - initially_present) <= allowed:
            return False
        victims = [
            index for index in range(len(selected) - 1, -1, -1)
            if selected[index].get("priority") != "PROTECTIVE"
            and selected[index]["source_id"] not in protected | required
        ]
        needed = max(0, len(selected) + len(missing) - limit)
        if needed > len(victims):
            return False
        removed = set(victims[:needed])
        selected[:] = [row for index, row in enumerate(selected) if index not in removed]
        selected.extend({
            "source_id": ident, "priority": "DUE",
            "reason": reason,
        } for ident in sorted(missing, key=order))
        protected.update(required)
        return True

    # Keep the existing one-extra-source extraction-resume policy.
    present = {row["source_id"] for row in selected}
    pending = sorted((extraction_pending & eligible) - present - blocked, key=order)
    if pending:
        fit({pending[0]}, "extraction_resume", eligible)

    # A group covered by due selection must not be made incomplete by eviction.
    present = {row["source_id"] for row in selected}
    for required in candidate_groups.values():
        if required <= present and not required & blocked:
            protected.update(required)
    deferred = []
    for ident in sorted(candidate_groups, key=order):
        allowed = candidate_group_eligible.get(ident, eligible)
        if not fit(candidate_groups[ident], "candidate_context_resume", allowed):
            deferred.append(ident)
    return selected, deferred


def _source_selection_observability(
    initial_due, selected, candidate_groups, deferred, extraction_pending,
    today, limit, *, sources, due_carry, eligible,
):
    selected_ids = {row["source_id"] for row in selected}
    initial_due_ids = {row["source_id"] for row in initial_due}
    deferred_ids = set(deferred)
    candidate_context_ids = set()
    for candidate_id, required in candidate_groups.items():
        if candidate_id not in deferred_ids and required <= selected_ids:
            candidate_context_ids.update(required)
    extraction_ids = extraction_pending & selected_ids & eligible
    protective_ids = {
        row["source_id"] for row in selected
        if row.get("priority") == "PROTECTIVE"
    }
    reallocated_ids = (candidate_context_ids | extraction_ids) - initial_due_ids
    source_index = {
        row["id"]: row for row in sources
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    unselected_ages = {}
    today_date = date.fromisoformat(today)
    all_due_not_selected = sorted(set(due_carry))
    for source_id in all_due_not_selected:
        last_attempt = source_index.get(source_id, {}).get("last_attempt_at")
        age = None
        if isinstance(last_attempt, str):
            try:
                age = max(0, (today_date - date.fromisoformat(last_attempt[:10])).days)
            except ValueError:
                age = None
        unselected_ages[source_id] = age
    return {
        "capacity": limit,
        "selected_unique_sources": len(selected_ids),
        "unused_capacity": max(0, limit - len(selected_ids)),
        "purpose_counts": {
            "protective_revalidation": len(protective_ids),
            "candidate_context_recovery": len(candidate_context_ids),
            "extraction_resume": len(extraction_ids),
            "routine_or_aged_revalidation": sum(
                1 for row in selected
                if row.get("priority") == "DUE"
                and row["source_id"] in initial_due_ids
            ),
        },
        "reallocated_source_count": len(reallocated_ids),
        "reallocated_source_ids": sorted(reallocated_ids),
        "initial_due_reallocated_out_ids": sorted(initial_due_ids - selected_ids),
        "eligible_due_not_selected_ids": all_due_not_selected,
        "eligible_due_not_selected_age_days": unselected_ages,
        "deferred_candidate_context_ids": sorted(deferred_ids),
        "safety_protected_source_ids": sorted(protective_ids),
        "protective_capacity_fully_occupied": (
            len(selected_ids) == limit and bool(protective_ids)
            and len(protective_ids) == len(selected_ids)
        ),
        "selection_date_utc": today,
    }


def _reconcile_assisted_batch(batch, endpoint, store, control, runtime):
    """Settle an exact Owner merge without merging, inference or Pages dispatch."""
    batch_id = batch["batch_id"]
    held = {"status": "HOLD", "batch_id": batch_id}
    if batch.get("control_epoch") != control["epoch"] \
            or runtime.get("master_sha") != control["master_sha"]:
        return {**held, "reason": "settlement_control_changed"}
    try:
        proof = endpoint.canonical_merge(batch_id)
        if isinstance(proof, dict) and proof.get("status") == "NOT_MERGED" \
                and batch.get("status") == "PREPARED":
            return {"status": "NOT_MERGED", "batch_id": batch_id}
        if not isinstance(proof, dict) or proof.get("status") != "MERGED":
            return {**held, "reason": "canonical_merge_unproven"}
        # The runtime already belongs to current master. Unlike the autonomous
        # in-run merge transition, do not rebase the fence to the historical SHA.
        fenced = _FencedStore(store, endpoint, control["epoch"], runtime)
        merged = knowledge_batch.reconcile_merge(batch, endpoint, fenced)
        if merged.get("status") != "MERGED" \
                or merged.get("merge_sha") != proof.get("merge_sha"):
            return {**held, "reason": "merge_reconciliation_failed"}
    except Exception:
        return {**held, "reason": "merge_reconciliation_failed"}
    pending = {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    # Assisted never creates or retries a publication dispatch. A historical
    # push deployment can be proven by its archived exact-manifest health run.
    if merged.get("publication_dispatch") is not None:
        return {**held, "reason": "unexpected_publication_dispatch"}
    try:
        observed = endpoint.verify_assisted_publication(
            batch_id, merged["merge_sha"],
        )
        if not isinstance(observed, dict) or set(observed) != {
            "manifest_sha256", "build_date", "run_id", "run_attempt",
        }:
            return pending
        digest = observed["manifest_sha256"]
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            return pending
        knowledge_state._valid_day(observed["build_date"], "publication_build_date")
        if any(type(observed[field]) is not int or observed[field] <= 0
               for field in ("run_id", "run_attempt")):
            return pending
        if merged.get("publication_manifest_sha256") not in {None, digest}:
            return pending
        head, updated = store.load()
        row = updated["batches"].get(batch_id)
        if row != merged:
            return {**held, "reason": "settlement_state_changed"}
        row.update({
            "status": "PUBLISHED",
            "publication_manifest_sha256": digest,
            "published_build_date": observed["build_date"],
            "published_run_id": observed["run_id"],
            "published_run_attempt": observed["run_attempt"],
        })
        fenced.commit(head, updated)
    except Exception:
        return pending
    return {"status": "PUBLISHED", "batch_id": batch_id,
            "source_commit": merged["merge_sha"], "manifest_sha256": digest}


def recover_stale_semantic_batch(identity, store, endpoint, runtime):
    """Run one Owner-dispatched, fenced semantic-batch retirement only."""
    batch_id = identity.get("batch_id") if isinstance(identity, dict) else None
    held = {"status": "HOLD", "batch_id": batch_id}
    if (not isinstance(runtime, dict)
            or runtime.get("event") != "workflow_dispatch"
            or runtime.get("workflow_path") != ".github/workflows/knowledge-pipeline.yml"
            or not _owner_runtime(runtime)):
        return {"status": "DENIED"}
    mode = runtime.get("pipeline_mode")
    fenced_runtime = deepcopy(runtime)
    fenced_runtime["mode"] = mode
    try:
        control = load_live_control(endpoint)
    except (TypeError, ValueError):
        return {"status": "DENIED"}
    if not authorize_mutation(
        control, control["epoch"], "pipeline", fenced_runtime,
    ):
        return {"status": "DENIED"}
    if (not isinstance(identity, dict)
            or identity.get("master_sha") != control["master_sha"]
            or identity.get("control_epoch") != control["epoch"]
            or runtime.get("master_sha") != control["master_sha"]
            or runtime.get("control_epoch") != control["epoch"]):
        return held
    try:
        fenced_store = _FencedStore(
            store, endpoint, control["epoch"], fenced_runtime,
            require_control_confirmation=True,
        )
        result = knowledge_batch.retire_stale_semantic_batch(
            identity, endpoint, fenced_store,
        )
        if result.get("status") != "STATE_REFLECTED":
            return result
        try:
            after = load_live_control(endpoint)
        except Exception:
            return {"status": "STATE_WRITE_UNCERTAIN", "batch_id": batch_id}
        if not isinstance(after, dict) or any(
            after.get(field) != control.get(field)
            for field in (
                "epoch", "writer_authority", "pipeline_mode",
                "control_blob_sha", "master_sha",
            )
        ) or not authorize_mutation(
            after, control["epoch"], "pipeline", fenced_runtime,
        ):
            return {"status": "STATE_WRITE_UNCERTAIN", "batch_id": batch_id}
        return result
    except Exception:
        return held


def run(mode, store, providers, endpoint, clock, *, stage="all"):
    """Run deterministic revalidation and candidate orchestration.

    Provider callback contracts (positional arguments in call order):

    * ``discover_candidates(snapshot, today, *, resume_candidates=())`` returns
      candidate dictionaries; ``resume_candidates`` is keyword-only and
      defaults to an empty sequence of ``(priority, saved_candidate)`` pairs.
      The pipeline validates discovered candidates before curation.
    * ``fetch_source(source_copy, today)`` returns fetched source material;
      the pipeline validates/normalizes it into observations and candidates.
    * ``maintain(candidate, observation, context, fenced_store,
      fenced_endpoint, clock, authority)`` handles suppression/refresh/restore
      and must return a verifiable receipt; the pipeline fences mutations and
      verifies the receipt before treating maintenance as complete.
    * ``curate(candidate, candidate_context, fenced_store, fenced_provider,
      fetch_evidence, clock, authority)`` handles semantic candidates. The
      pipeline validates the candidate, supplies a scoped context and fenced
      dependencies, and verifies the resulting receipt before publication.

    Callback results are never copied verbatim into the public summary.
    """
    runtime_budget = getattr(endpoint, "runtime_budget", None)
    if mode == "manual":
        return _summary("DISABLED")
    if mode not in {"offline", "assisted", "autonomous"} \
            or stage not in {"all", "maintenance", "curate"} \
            or not isinstance(providers, dict):
        return _summary("DENIED")
    try:
        control = load_live_control(endpoint)
    except (TypeError, ValueError):
        return _summary("DENIED")
    runtime = _runtime(endpoint, providers, mode)
    if not authorize_mutation(control, control["epoch"], "pipeline", runtime):
        return _summary("DENIED")
    if mode in {"assisted", "autonomous"} and not _receipt_authority_ready(
        providers, endpoint, control, runtime,
    ):
        return _summary("RECEIPT_AUTHORITY_UNAVAILABLE")
    if mode in {"assisted", "autonomous"}:
        try:
            state_head, state = store.load()
            knowledge_state.validate_state(state)
        except Exception:
            return _summary("STATE_UNAVAILABLE")
        quota_unknown = (
            state["budgets"]["curator"]["reconciliation_required"]
            or state["budgets"]["extractor"]["reconciliation_required"]
        )
    else:
        state_head, state = "", None
        quota_unknown = False

    # Settle already-merged batches before selecting any new work. Unmerged
    # stale PREPARED batches retain the existing Owner retirement path.
    assisted_reconciliations = []
    if mode == "assisted" and state is not None:
        for batch_id, batch in sorted(state["batches"].items()):
            if batch.get("status") != "MERGED" and not (
                batch.get("status") == "PREPARED"
                and batch.get("base") != control["master_sha"]
            ):
                continue
            if runtime_budget is not None \
                    and not runtime_budget.can_start_finalization(
                        knowledge_runtime_budget.FINALIZATION_RESERVE_SECONDS,
                    ):
                return _summary(
                    "TIME_BUDGET_DEFERRED",
                    time_budget_deferred_count=len({
                        item["candidate_id"] for item in batch.get("items", [])
                        if isinstance(item, dict)
                        and isinstance(item.get("candidate_id"), str)
                    }),
                    time_budget_deferred_candidate_ids=sorted({
                        item["candidate_id"] for item in batch.get("items", [])
                        if isinstance(item, dict)
                        and isinstance(item.get("candidate_id"), str)
                    })[:MAX_TIME_BUDGET_DEFERRED_IDENTITIES],
                    deferred_batch_id=batch_id,
                )
            settled = _reconcile_assisted_batch(
                deepcopy(batch), endpoint, store, control, runtime,
            )
            if settled["status"] == "NOT_MERGED":
                continue
            assisted_reconciliations.append(settled)
            if settled["status"] != "PUBLISHED":
                return _summary(
                    "ASSISTED_RECONCILIATION_HOLD",
                    assisted_reconciliations=assisted_reconciliations,
                    control_epoch=control["epoch"],
                    source_commit=control["master_sha"],
                )
            try:
                state_head, state = store.load()
                knowledge_state.validate_state(state)
            except Exception:
                return _summary("STATE_UNAVAILABLE",
                                assisted_reconciliations=assisted_reconciliations)

    # Assisted retains explicit Owner dispatch. Autonomous GitHub schedules
    # and authenticated CircleCI slots require an exact Owner comment.
    # Workflow actor/triggering_actor alone is never abandonment approval.
    retired_batches = []
    scheduled_retirement = mode == "autonomous" and (
        (
            runtime.get("event") == "schedule"
            and runtime.get("scheduler_source", "github") == "github"
        )
        or _circleci_scheduler_runtime(runtime)
    )
    manual_retirement = (mode == "assisted" and runtime.get("event") == "workflow_dispatch"
                         and _owner_runtime(runtime))
    if stage == "maintenance" and state is not None and (manual_retirement or scheduled_retirement):
        for batch_id, row in sorted(state["batches"].items()):
            if row.get("status") != "PREPARED" or row.get("base") == control["master_sha"]:
                continue
            try:
                retirement = knowledge_batch.retire_stale_maintenance_batch(
                    batch_id, control["master_sha"], control["epoch"], endpoint,
                    _FencedStore(store, endpoint, control["epoch"], runtime),
                    require_approval=scheduled_retirement,
                )
                if retirement.get("status") == "HOLD":
                    retirement["reason"] = "abandonment_unproven_or_batch_ineligible"
                retired_batches.append(retirement)
                state_head, state = store.load()
                knowledge_state.validate_state(state)
            except Exception:
                return _summary("STATE_UNAVAILABLE", batch_retirements=retired_batches)

    extraction_pending = set()
    candidate_context_pending = {}
    semantic_candidate_context_pending = {}
    eligible = set()
    candidate_group_eligible = {}
    registration_resume_candidates = []
    suspended_context_candidates = []
    try:
        snapshot = endpoint.pipeline_snapshot()
        if not isinstance(snapshot, dict):
            raise ValueError("pipeline_snapshot")
        sources = snapshot["sources"]
        evidence = snapshot["evidence"]
        observations = snapshot["observations"]
        context = snapshot["context"]
        if not isinstance(sources, list) or not isinstance(evidence, list) \
                or not isinstance(observations, list) or not isinstance(context, dict):
            raise ValueError("pipeline_snapshot")
        if not _context_matches_control(context, control, runtime):
            return _summary("CONTEXT_STALE")
        today = _now_utc(clock).date().isoformat()
        registry_sources = context.get("sources", {})
        suspended_source_ids = {
            source_id for source_id, source_row in registry_sources.items()
            if compass.source_suspended(source_row)
        } if isinstance(registry_sources, dict) else set()
        revalidation_sources = _active_revalidation_sources(sources, registry_sources)
        due = knowledge_domains.select_revalidation(
            revalidation_sources, evidence, observations, today,
        )
        if stage != "curate" and state is not None:
            extraction_pending = {
                source_id for source_id, progress in state.get("extraction_progress", {}).items()
                if isinstance(progress, dict) and progress.get("status") == "PENDING"
            } if callable(providers.get("extract")) and not quota_unknown else set()
            extraction_pending.difference_update(suspended_source_ids)
            linked_batch_ids = {
                item["candidate_id"]
                for batch in state["batches"].values()
                if batch["status"] in {"BATCHED", "PREPARED"}
                for item in batch["items"]
            }
            terminal_batch_ids = {
                item["candidate_id"]
                for batch in state["batches"].values()
                if batch.get("status") in {"MERGED", "PUBLISHED"}
                for item in batch.get("items", [])
                if isinstance(item, dict) and isinstance(item.get("candidate_id"), str)
            }
            registration_types = {
                "SOURCE_REGISTER", "MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE",
            }
            eligible_registration_states = {
                "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE",
                "CURATED", "READY",
            }
            for saved in state.get("candidates", {}).values():
                if not isinstance(saved, dict) \
                        or saved.get("type") not in registration_types \
                        or saved.get("state") not in eligible_registration_states \
                        or saved.get("candidate_id") in terminal_batch_ids \
                        or saved.get("candidate_id") in linked_batch_ids \
                        or not _persisted_dependency_closure_available(
                            saved, state.get("candidates", {}),
                        ):
                    continue
                statuses = [
                    attempt.get("status")
                    for attempt in state.get("attempts", {}).values()
                    if isinstance(attempt, dict)
                    and attempt.get("candidate_id") == saved.get("candidate_id")
                    and attempt.get("kind") == "curator"
                ]
                if saved["state"] in {"CURATED", "READY"} \
                        and "CONSUMED" in statuses:
                    priority = 0
                elif saved["state"] in {"VALIDATED", "RECOVERABLE"} \
                        and "RESERVED" in statuses:
                    priority = 1
                else:
                    priority = 2
                registration_resume_candidates.append(
                    (priority, deepcopy(saved)),
                )
            candidate_context_pending = {
                candidate["candidate_id"]: {candidate["source_id"]} | {
                    item["source_id"] for item in candidate["evidence"]
                }
                for candidate in state["candidates"].values()
                if candidate["operation_kind"] == "SEMANTIC"
                and (
                    candidate["state"] in {"DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE"}
                    or (
                        candidate["state"] in {"CURATED", "READY", "BATCHED"}
                        and (candidate["state"] != "BATCHED"
                             or candidate["candidate_id"] in linked_batch_ids)
                        and (stage == "maintenance" or candidate["candidate_id"]
                             not in context.get("candidate_contexts", {}))
                    )
                )
                and candidate["type"] not in {
                    "SOURCE_REGISTER", "MODEL_REGISTER", "MODEL_LIFECYCLE_UPDATE",
                }
            }
            semantic_candidate_context_pending = dict(candidate_context_pending)
            candidate_context_pending.update({
                candidate["candidate_id"]: {candidate["source_id"]}
                for candidate in state["candidates"].values()
                if candidate["operation_kind"] in {
                    "SUPPRESS", "REFRESH", "RESTORE",
                }
                and candidate["state"] == "VALIDATED"
            })
            suspended_source_ids = {
                source_id for source_id, source_row
                in context.get("sources", {}).items()
                if compass.source_suspended(source_row)
            }
            suspended_context_candidates = sorted(
                ident for ident, required in candidate_context_pending.items()
                if required.intersection(suspended_source_ids)
            )
            candidate_context_pending = {
                ident: required for ident, required in candidate_context_pending.items()
                if ident not in suspended_context_candidates
            }
            eligible = {
                row["id"] for row in sources if isinstance(row, dict)
                and row.get("verification_state", "UNVERIFIED") in {"ACTIVE", "UNVERIFIED"}
                and isinstance(row.get("id"), str)
            }
            eligible.difference_update(suspended_source_ids)
            # Keep the historical ACTIVE/UNVERIFIED set for extraction and
            # single-source cursor recovery. Only an exact saved SEMANTIC
            # evidence group may additionally fit a registered STALE source.
            stale_semantic_groups = {
                candidate_id: {
                    row["id"] for row in sources
                    if isinstance(row, dict)
                    and isinstance(row.get("id"), str)
                    and row["id"] in required
                    and row.get("verification_state") == "STALE"
                }
                for candidate_id, required
                in semantic_candidate_context_pending.items()
            }
            candidate_group_eligible = {
                candidate_id: eligible | stale_sources
                for candidate_id, stale_sources in stale_semantic_groups.items()
            }
    except Exception:
        return _summary("SNAPSHOT_UNAVAILABLE")
    if stage == "curate":
        # The preceding successful maintenance step owns this run's source
        # observations. Re-fetching here would violate the one-fetch budget.
        due = []
    initial_due = deepcopy(due)
    carry = _due_carry(revalidation_sources, evidence, observations, today, due)
    result = _summary(
        "OFFLINE" if mode == "offline" else "RUNNING",
        due_count=len(due),
        due_source_ids=[row["source_id"] for row in due],
        due_carry=carry,
        control_epoch=control["epoch"],
        source_commit=control["master_sha"],
        quota_reconciliation_required=quota_unknown,
        time_budget_deferred_count=0,
        time_budget_deferred_candidate_ids=[],
        time_budget_deferred_source_count=0,
        time_budget_deferred_source_ids=[],
    )
    if retired_batches:
        result["batch_retirements"] = retired_batches
    if assisted_reconciliations:
        result["assisted_reconciliations"] = assisted_reconciliations
    if mode == "offline":
        return result

    if mode == "autonomous" and stage != "maintenance" and state is not None:
        # A lost merge response may leave PREPARED on the old base. Settle
        # exact canonical merges before new inference or adoption. Never
        # dispatch an old master or treat read-only verification as settlement.
        pending = [
            deepcopy(batch) for _, batch in sorted(state.get("batches", {}).items())
            if isinstance(batch, dict) and (
                batch.get("status") == "MERGED" or (
                    batch.get("status") == "PREPARED" and batch.get("base") != control["master_sha"]
                )
            )
        ]
        for batch in pending:
            batch_id = batch["batch_id"]
            if runtime_budget is not None \
                    and not runtime_budget.can_start_finalization(
                        knowledge_runtime_budget.FINALIZATION_RESERVE_SECONDS,
                    ):
                deferred_ids = sorted({
                    item["candidate_id"] for item in batch.get("items", [])
                    if isinstance(item, dict)
                    and isinstance(item.get("candidate_id"), str)
                })
                _record_time_budget_deferral(result, deferred_ids)
                result["deferred_batch_id"] = batch_id
                result["status"] = "TIME_BUDGET_DEFERRED"
                return _finalize_time_budget_deferral_summary(result)
            try:
                if batch.get("status") == "PREPARED":
                    proof = endpoint.canonical_merge(batch_id)
                    if proof == {"status": "NOT_MERGED"}:
                        # Read-only replan assessment. No retirement or new
                        # receipt authority follows from this diagnosis.
                        try:
                            assessment = knowledge_batch._replan_after_base_change(
                                batch, endpoint, control["master_sha"],
                            )
                            result.setdefault("stale_recovery", []).append(assessment)
                        except Exception:
                            result.setdefault("stale_recovery", []).append({
                                "status": "HOLD", "batch_id": batch_id,
                                "reason": "replan_evidence_unavailable",
                            })
                        continue
                    if not isinstance(proof, dict) or proof.get("status") != "MERGED":
                        raise ValueError("canonical_merge_unproven")
                    merge_sha = proof.get("merge_sha")
                else:
                    merge_sha = batch.get("merge_sha")
                if merge_sha == control["master_sha"]:
                    outcome = resume(batch, endpoint, store, runtime=runtime)
                elif batch.get("publication_dispatch") is None:
                    outcome = resume(batch, endpoint, store, runtime=runtime)
                    if outcome.get("status") != "PUBLISHED":
                        # Preserve the existing authenticated push recovery as
                        # a separate fallback; manual-dispatch evidence is not
                        # passed into or treated as an assisted push proof.
                        outcome = _reconcile_assisted_batch(
                            batch, endpoint, store, control, runtime,
                        )
                else:
                    outcome = {"status": "HOLD", "batch_id": batch_id,
                               "reason": "historical_dispatch_unsettled"}
                state_head, state = store.load()
                knowledge_state.validate_state(state)
                if outcome.get("status") == "PUBLISHED" and (
                    state["batches"].get(batch_id, {}).get("status") != "PUBLISHED"
                ):
                    outcome = {"status": "HOLD", "batch_id": batch_id,
                               "reason": "publication_state_unsettled"}
            except Exception:
                outcome = {"status": "HOLD", "batch_id": batch_id,
                           "reason": "canonical_reconciliation_unavailable"}
            result.setdefault("publication_reconciliations", []).append(outcome)
            if outcome.get("status") != "PUBLISHED":
                result["status"] = "AUTONOMOUS_RECONCILIATION_HOLD"
                return _finalize_time_budget_deferral_summary(result)

    work = []
    batched_candidate_ids = set()
    batched_candidate_ids_by_batch = {}
    unlinked_batched_candidate_ids = set()
    if state is not None:
        for batch_id, batch in state.get("batches", {}).items():
            if not isinstance(batch, dict) \
                    or batch.get("status") not in {"BATCHED", "PREPARED"} \
                    or not isinstance(batch.get("items"), list):
                continue
            item_ids = {
                item.get("candidate_id") for item in batch["items"]
                if isinstance(item, dict)
                and isinstance(item.get("candidate_id"), str)
            }
            batched_candidate_ids.update(item_ids)
            batched_candidate_ids_by_batch[batch_id] = item_ids
        unlinked_batched_candidate_ids = {
            ident for ident, candidate in state["candidates"].items()
            if isinstance(candidate, dict) and candidate.get("state") == "BATCHED"
            and ident not in batched_candidate_ids
        }
        work.extend(
            deepcopy(candidate)
            for candidate in state["candidates"].values()
            if isinstance(candidate, dict) and (
                candidate.get("state") in {
                    "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE",
                    "CURATED", "READY",
                }
                or candidate.get("state") == "BATCHED"
                and candidate.get("candidate_id") in (
                    batched_candidate_ids | unlinked_batched_candidate_ids
                )
            )
        )
    suspended_work_ids = set(suspended_context_candidates)
    for candidate in work:
        if candidate.get("operation_kind") != "SEMANTIC":
            continue
        required_source_ids = {candidate.get("source_id")} | {
            item.get("source_id")
            for item in candidate.get("evidence", [])
            if isinstance(item, dict)
        }
        if required_source_ids.intersection(suspended_source_ids):
            suspended_work_ids.add(candidate.get("candidate_id"))
    suspended_work_ids.discard(None)
    if suspended_work_ids:
        prior_holds = result.get("candidate_context_holds", [])
        result["candidate_context_holds"] = [
            hold for hold in prior_holds
            if hold.get("reason") != "source_suspended"
        ] + [
            {"candidate_id": ident, "reason": "source_suspended"}
            for ident in sorted(suspended_work_ids)
        ]
    if suspended_work_ids:
        result["held_candidate_ids"] = sorted(
            set(result["held_candidate_ids"]) | suspended_work_ids,
        )
        work = [
            candidate for candidate in work
            if candidate.get("candidate_id") not in suspended_work_ids
        ]
    suspended_maintenance_ids = {
        candidate["candidate_id"] for candidate in work
        if isinstance(candidate.get("candidate_id"), str)
        and candidate.get("source_id") in suspended_source_ids
        and candidate.get("operation_kind") in {"SUPPRESS", "REFRESH", "RESTORE"}
        and (
            candidate.get("state") in {"RECOVERABLE", "READY"}
            or candidate.get("state") == "BATCHED"
            and candidate["candidate_id"] in batched_candidate_ids
        )
    }
    if suspended_maintenance_ids:
        result["held_candidate_ids"].extend(sorted(suspended_maintenance_ids))
        work = [
            candidate for candidate in work
            if candidate.get("candidate_id") not in suspended_maintenance_ids
        ]
    persisted_work_ids = {
        candidate["candidate_id"] for candidate in work
        if isinstance(candidate, dict)
        and isinstance(candidate.get("candidate_id"), str)
    }
    recovery_sources = {
        candidate.get("source_id") for candidate in work
        if isinstance(candidate, dict)
        and (candidate.get("state") in {"RECOVERABLE", "READY"}
             or candidate.get("state") == "BATCHED"
             and candidate.get("candidate_id") in batched_candidate_ids)
        and candidate.get("operation_kind") in {"SUPPRESS", "REFRESH", "RESTORE"}
        and isinstance(candidate.get("source_id"), str)
    }
    observation_blocked_source_ids = set()
    maintenance_protected_source_ids = set()
    maintenance_authority = _receipt_authority(
        providers, endpoint, control, runtime,
    )
    stale_maintenance_ids = set()
    recovery_statuses = {
        "AUTHENTICATED", "STALE_MASTER", "FAILED_STEP", "CONFLICT",
        "PENDING_ATTESTATION", "UNAUTHENTICATED", "MISSING", "UNAVAILABLE",
    }
    maintenance_recovery_started = set()
    maintenance_recovery_budget_exhausted = False
    for source_id in sorted(recovery_sources):
        saved = [
            candidate for candidate in work
            if isinstance(candidate, dict)
            and candidate.get("source_id") == source_id
            and (candidate.get("state") in {"RECOVERABLE", "READY"}
                 or candidate.get("state") == "BATCHED"
                 and candidate.get("candidate_id") in batched_candidate_ids)
            and candidate.get("operation_kind") in {"SUPPRESS", "REFRESH", "RESTORE"}
        ]
        statuses = []
        for candidate_index, candidate in enumerate(saved):
            if runtime_budget is not None \
                    and not runtime_budget.can_start_finalization(600):
                deferred = [
                    row["candidate_id"] for row in work
                    if isinstance(row, dict)
                    and row.get("candidate_id") not in maintenance_recovery_started
                    and row.get("state") in {"RECOVERABLE", "READY", "BATCHED"}
                    and row.get("operation_kind") in {
                        "SUPPRESS", "REFRESH", "RESTORE",
                    }
                    and isinstance(row.get("candidate_id"), str)
                ]
                _record_time_budget_deferral(result, deferred)
                result["status"] = "TIME_BUDGET_DEFERRED"
                maintenance_recovery_budget_exhausted = True
                statuses.extend(
                    "UNAVAILABLE" for _ in saved[candidate_index:]
                )
                break
            maintenance_recovery_started.add(candidate["candidate_id"])
            bindings = context.get("candidate_contexts", {})
            scoped = bindings.get(candidate["candidate_id"]) if isinstance(bindings, dict) else None
            receipt_context = deepcopy(context)
            if isinstance(scoped, dict):
                receipt_context.update(deepcopy(scoped))
            for field in (
                "context_digest", "policy_identity", "master_sha",
                "workflow_blob_sha", "control_epoch",
            ):
                receipt_context[field] = context.get(field)
            try:
                recovery = knowledge_state.recover_maintenance_receipt_for_candidate(
                    candidate, receipt_context, endpoint, maintenance_authority or {},
                )
                status = recovery.get("status") if isinstance(recovery, dict) else None
            except Exception:
                status = None
            statuses.append(
                status if isinstance(status, str) and status in recovery_statuses
                else "UNAVAILABLE"
            )
        result.setdefault("maintenance_recovery", []).append({
            "source_id": source_id,
            "statuses": list(statuses),
        })
        if maintenance_recovery_budget_exhausted:
            break
        if any(candidate["state"] == "BATCHED" for candidate in saved):
            observation_blocked_source_ids.add(source_id)
            maintenance_protected_source_ids.add(source_id)
        elif saved and all(
            status in {"STALE_MASTER", "FAILED_STEP"} for status in statuses
        ):
            stale_maintenance_ids.update(candidate["candidate_id"] for candidate in saved)
        elif statuses and all(status == "AUTHENTICATED" for status in statuses):
            due_source_ids = {
                row.get("source_id") for row in due if isinstance(row, dict)
            }
            pending_context_source_ids = {
                pending_source_id
                for source_ids in candidate_context_pending.values()
                if isinstance(source_ids, set)
                for pending_source_id in source_ids
            }
            if source_id not in due_source_ids \
                    and source_id not in extraction_pending \
                    and source_id not in pending_context_source_ids:
                observation_blocked_source_ids.add(source_id)
        elif statuses:
            maintenance_protected_source_ids.add(source_id)
    if stage != "curate" and state is not None:
        due, deferred = _select_resume_sources(
            due, extraction_pending, candidate_context_pending, eligible,
            observation_blocked_source_ids, today,
            candidate_group_eligible=candidate_group_eligible,
        )
        deferred = sorted(set(deferred) | set(suspended_context_candidates))
        if deferred:
            candidate_context_holds = result.setdefault(
                "candidate_context_holds", [],
            )
            existing_hold_keys = {
                (hold.get("candidate_id"), hold.get("reason"))
                for hold in candidate_context_holds
                if isinstance(hold, dict)
            }
            for ident in deferred:
                reason = (
                    "source_suspended"
                    if ident in suspended_context_candidates
                    else "candidate_context_unavailable"
                )
                hold_key = (ident, reason)
                if hold_key not in existing_hold_keys:
                    candidate_context_holds.append({
                        "candidate_id": ident,
                        "reason": reason,
                    })
                    existing_hold_keys.add(hold_key)
            result["held_candidate_ids"].extend(deferred)
        result["due_count"] = len(due)
        result["due_source_ids"] = [row["source_id"] for row in due]
        result["due_carry"] = _due_carry(
            revalidation_sources, evidence, observations, today, due,
        )
    if stage != "curate":
        result["source_selection"] = _source_selection_observability(
            initial_due, due, candidate_context_pending,
            deferred if state is not None else [],
            extraction_pending, today, knowledge_domains._REVALIDATION_SLOTS,
            sources=sources, due_carry=result["due_carry"], eligible=eligible,
        )
    curated_results = {}
    maintenance_observations = {}
    candidate_contexts = deepcopy(context.get("candidate_contexts", {}))
    if not isinstance(candidate_contexts, dict):
        candidate_contexts = {}
    receipts = []
    fetcher = providers.get("fetch_source")
    maintainer = providers.get("maintain")
    extractor = providers.get("extract")
    source_index = {row["id"]: row for row in sources if isinstance(row, dict)
                    and isinstance(row.get("id"), str)}
    extraction_fetches = []
    observed_source_ids = set()
    deferred_source_identities = set()
    maintenance_time_budget_exhausted = maintenance_recovery_budget_exhausted
    for due_index, selected in enumerate(due):
        if maintenance_time_budget_exhausted:
            _record_time_budget_source_deferral(
                result, due, due_index, deferred_source_identities,
            )
            result["status"] = "TIME_BUDGET_DEFERRED"
            break
        if runtime_budget is not None \
                and not runtime_budget.can_start_before_soft(20):
            _record_time_budget_source_deferral(
                result, due, due_index, deferred_source_identities,
            )
            result["status"] = "TIME_BUDGET_DEFERRED"
            break
        if selected["source_id"] in observation_blocked_source_ids:
            # A durable READY maintenance candidate is replayed from its
            # attested observation; do not refetch or reapply maintenance.
            continue
        source_row = source_index.get(selected["source_id"])
        if source_row is None or not callable(fetcher):
            result["held_candidate_ids"].append(selected["source_id"])
            continue
        # Do not reuse a stale snapshot after a failed current observation.
        context.setdefault("source_snapshots", {}).pop(source_row["id"], None)
        try:
            fetched = fetcher(deepcopy(source_row), today)
            result["fetches"] += 1
            items = knowledge_domains.observe_source(
                source_row, fetched, context, today,
            )
        except Exception:
            result["exceptions"].append({
                "source_id": selected["source_id"],
                "reason": "source_observation_failed",
            })
            result["held_candidate_ids"].append(selected["source_id"])
            continue
        if isinstance(fetched, dict) and fetched.get("complete") is True \
                and isinstance(fetched.get("normalized_content"), str) \
                and isinstance(fetched.get("sha256"), str) \
                and fetched.get("final_url") == source_row.get("url") \
                and hashlib.sha256(fetched["normalized_content"].encode("utf-8")).hexdigest() \
                == fetched["sha256"]:
            context.setdefault("source_snapshots", {})[source_row["id"]] = {
                "final_url": fetched["final_url"],
                "normalized_content": fetched["normalized_content"],
                "complete": True,
                "sha256": fetched["sha256"],
            }
            observed_source_ids.add(source_row["id"])
            if selected.get("reason") != "candidate_context_resume":
                extraction_fetches.append((
                    selected, deepcopy(source_row), deepcopy(fetched),
                ))
        for item_index, item in enumerate(items):
            candidate = item["candidate"]
            if candidate["candidate_id"] in persisted_work_ids \
                    and candidate["candidate_id"] not in stale_maintenance_ids \
                    and not (
                        candidate.get("operation_kind") in {
                            "SUPPRESS", "REFRESH", "RESTORE",
                        }
                        and candidate.get("state") == "VALIDATED"
                    ):
                # The saved revision is the source of truth for this operation.
                continue
            if candidate["candidate_id"] in stale_maintenance_ids:
                existing = state["candidates"].get(candidate["candidate_id"])
                if not isinstance(existing, dict) \
                        or revision_digest(existing) != revision_digest(candidate):
                    result["held_candidate_ids"].append(candidate["candidate_id"])
                    continue
            if candidate["operation_kind"] in {"SUPPRESS", "REFRESH", "RESTORE"}:
                if candidate["source_id"] in maintenance_protected_source_ids:
                    result["held_candidate_ids"].append(candidate["candidate_id"])
                    continue
                if not callable(maintainer):
                    result["held_candidate_ids"].append(candidate["candidate_id"])
                    continue
                if runtime_budget is not None \
                        and not runtime_budget.can_start_before_soft(60):
                    _persist_deferred_maintenance_candidates(
                        _FencedStore(store, endpoint, control["epoch"], runtime),
                        items, item_index,
                    )
                    _record_time_budget_deferral(
                        result,
                        [
                            row["candidate"]["candidate_id"]
                            for row in items[item_index:]
                            if isinstance(row, dict)
                            and isinstance(row.get("candidate"), dict)
                            and isinstance(
                                row["candidate"].get("candidate_id"), str,
                            )
                        ],
                    )
                    result["status"] = "TIME_BUDGET_DEFERRED"
                    maintenance_time_budget_exhausted = True
                    break
                authority = _receipt_authority(providers, endpoint, control, runtime)
                fenced_endpoint = _FencedEndpoint(endpoint, control["epoch"], runtime)
                maintenance_context = _maintenance_candidate_context(
                    context,
                    candidate,
                    item["observation"],
                    source_row,
                    fetched,
                    today,
                )
                try:
                    maintenance_result = maintainer(
                        candidate, item["observation"], maintenance_context,
                        _FencedStore(store, endpoint, control["epoch"], runtime),
                        fenced_endpoint, clock, authority or {},
                    )
                except Exception:
                    maintenance_result = None
                if stage == "maintenance":
                    try:
                        pending_candidate = validate_candidate(
                            maintenance_result["candidate"],
                        )
                        pointer = maintenance_result["pointer"]
                        if revision_digest(pending_candidate) != revision_digest(candidate) \
                                or not isinstance(pointer, dict) \
                                or set(pointer) != {
                                    "issue_number", "comment_id", "receipt_sha256",
                                } \
                                or type(pointer.get("issue_number")) is not int \
                                or pointer["issue_number"] != authority["issue_number"] \
                                or type(pointer.get("comment_id")) is not int \
                                or pointer["comment_id"] <= 0 \
                                or not isinstance(pointer.get("receipt_sha256"), str) \
                                or SHA256.fullmatch(pointer["receipt_sha256"]) is None:
                            raise ValueError("maintenance_attestation_pending")
                        pending_candidate["state"] = "RECOVERABLE"
                        head, updated = store.load()
                        existing = updated["candidates"].get(
                            pending_candidate["candidate_id"],
                        )
                        if existing is not None and revision_digest(existing) \
                                != revision_digest(pending_candidate):
                            raise ValueError("maintenance_candidate_revision_conflict")
                        updated["candidates"][pending_candidate["candidate_id"]] = \
                            pending_candidate
                        _FencedStore(
                            store, endpoint, control["epoch"], runtime,
                        ).commit(head, updated)
                        result.setdefault(
                            "attestation_pending_candidate_ids", [],
                        ).append(pending_candidate["candidate_id"])
                    except Exception:
                        result["held_candidate_ids"].append(candidate["candidate_id"])
                    continue
                verified_maintenance = _maintenance_receipt(
                    candidate,
                    maintenance_result,
                    item["observation"],
                    maintenance_context,
                    fenced_endpoint,
                    authority or {},
                )
                if verified_maintenance is not None:
                    if candidate["operation_kind"] == "SUPPRESS":
                        result["suppressed"] += 1
                    else:
                        result["refreshed"] += 1
                    maintenance_result = deepcopy(maintenance_result)
                    maintenance_result.update({
                        "authenticated": True,
                        "decision": deepcopy(verified_maintenance),
                    })
                    receipt_summary = _receipt_summary(
                        candidate["candidate_id"], maintenance_result,
                    )
                    if receipt_summary is not None:
                        receipts.append(receipt_summary)
                    ready_candidate = deepcopy(candidate)
                    ready_candidate["state"] = "READY"
                    try:
                        head, updated = store.load()
                        existing = updated["candidates"].get(candidate["candidate_id"])
                        if existing is not None and revision_digest(existing) \
                                != revision_digest(ready_candidate):
                            raise ValueError("maintenance_candidate_revision_conflict")
                        updated["candidates"][candidate["candidate_id"]] = ready_candidate
                        _FencedStore(
                            store, endpoint, control["epoch"], runtime,
                        ).commit(head, updated)
                    except Exception:
                        result["held_candidate_ids"].append(candidate["candidate_id"])
                        continue
                    maintenance_result["candidate"] = ready_candidate
                    curated_results[candidate["candidate_id"]] = maintenance_result
                    maintenance_observations[candidate["candidate_id"]] = deepcopy(
                        item["observation"],
                    )
                    candidate_contexts[candidate["candidate_id"]] = maintenance_context
                    result["ready_candidate_ids"].append(candidate["candidate_id"])
                else:
                    result["held_candidate_ids"].append(candidate["candidate_id"])
            else:
                observed_context = _observed_candidate_context(
                    candidate, context, source_row, fetched, today,
                )
                if observed_context is not None:
                    candidate_contexts[candidate["candidate_id"]] = observed_context
                work.append(candidate)

    if stage != "curate":
        # Rebuild multi-source bindings after all bounded source observations,
        # so the outcome does not depend on which required source was fetched first.
        observed_snapshots = context.get("source_snapshots", {})
        for saved in work:
            if saved.get("operation_kind") != "SEMANTIC" or saved.get("state") not in {
                "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE",
                "CURATED", "READY", "BATCHED",
            }:
                continue
            ident = saved["candidate_id"]
            required = candidate_context_pending.get(ident)
            if saved["state"] in {"CURATED", "READY", "BATCHED"} and required is None:
                # Existing scoped bindings in the combined path and unlinked
                # batches are not new observation work. Split maintenance
                # schedules linked semantic candidates explicitly above.
                continue
            if required is not None and not required <= observed_source_ids:
                if stage == "maintenance":
                    candidate_contexts.pop(ident, None)
                    if isinstance(context.get("candidate_contexts"), dict):
                        context["candidate_contexts"].pop(ident, None)
                    if ident not in result["held_candidate_ids"]:
                        result["held_candidate_ids"].append(ident)
                continue
            if required is None and _staged_evidence_matches(
                saved, candidate_contexts.get(ident), context,
            ):
                continue
            if required is not None:
                candidate_contexts.pop(ident, None)
                if isinstance(context.get("candidate_contexts"), dict):
                    context["candidate_contexts"].pop(ident, None)
            row = source_index.get(saved["source_id"])
            fetched = observed_snapshots.get(saved["source_id"])
            if not isinstance(row, dict) or not isinstance(fetched, dict):
                continue
            binding = _observed_candidate_context(saved, context, row, fetched, today)
            if binding is not None and _staged_evidence_matches(saved, binding, context):
                candidate_contexts[ident] = binding
            elif required is not None:
                result["held_candidate_ids"].append(ident)

    if stage != "curate":
        disabled_reason = providers.get("extractor_disabled_reason")
        if not isinstance(disabled_reason, str) or disabled_reason not in {
            "configuration_unavailable", "pr_event", "free_tier_unconfirmed",
            "credential_unavailable",
        }:
            disabled_reason = "adapter_unavailable"
        result["extractor"] = (
            {"status": "HELD", "reason": "quota_reconciliation_required"}
            if quota_unknown else
            {"status": "DISABLED", "reason": disabled_reason}
            if not callable(extractor) else
            {"status": "NOT_SELECTED", "reason": "no_eligible_verified_source"}
        )
    if stage != "curate" and not quota_unknown and callable(extractor) \
            and not maintenance_time_budget_exhausted:
        progress_rows = state.get("extraction_progress", {}) \
            if isinstance(state, dict) else {}
        extraction_eligible = [
            item for item in extraction_fetches
            if item[0]["source_id"] in eligible
            and item[0]["source_id"] not in observation_blocked_source_ids
            and isinstance(state, dict)
            and knowledge_state.extraction_snapshot_eligible(
                state, item[0]["source_id"], item[2]["sha256"],
            )
        ]
        extraction_eligible.sort(key=lambda item: item[0]["source_id"])
        extraction_resume_pick = next((
            item for item in extraction_eligible
            if isinstance(progress_rows.get(item[0]["source_id"]), dict)
            and progress_rows[item[0]["source_id"]].get("status") == "PENDING"
        ), None)
        extraction_pick = extraction_resume_pick or (
            extraction_eligible[
                date.fromisoformat(today).toordinal() % len(extraction_eligible)
            ] if extraction_eligible else None
        )
        if extraction_pick is not None:
            selected, source_row, fetched = extraction_pick
            saved_state = None
            extractor_invoked = False
            try:
                if runtime_budget is not None \
                        and not runtime_budget.can_start_inference():
                    result["extractor"] = {
                        "source_id": selected["source_id"],
                        "status": "TIME_BUDGET_DEFERRED",
                    }
                    deferred_source_identities.add(selected["source_id"])
                    _record_time_budget_source_deferral(
                        result, [], 0, deferred_source_identities,
                    )
                    result["status"] = "TIME_BUDGET_DEFERRED"
                    raise StopIteration
                extractor_invoked = True
                extraction = extractor(
                    deepcopy(source_row), fetched["normalized_content"], context,
                    store, endpoint, runtime, control["epoch"], _now_utc(clock),
                    lambda: _now_utc(clock),
                )
                status = extraction.get("status") if isinstance(extraction, dict) else None
                result["extractor"] = {
                    "source_id": selected["source_id"],
                    "status": status if isinstance(status, str) and status in {
                        "DISABLED", "HELD", "COMPLETE", "FAILED", "WAIT_QUOTA", "CONTINUE",
                    } else "UNKNOWN",
                }
                extracted = extraction.get("candidates", []) if isinstance(extraction, dict) else []
                if not isinstance(extracted, list):
                    raise ValueError("extractor_result")
                _, saved_state = store.load()
                staged_extracted = []
                for candidate in extracted:
                    checked = validate_candidate(candidate)
                    stored = saved_state["candidates"].get(checked["candidate_id"])
                    if not isinstance(stored, dict) or revision_digest(stored) != revision_digest(checked):
                        raise ValueError("extractor_candidate_not_persisted")
                    binding = _observed_candidate_context(
                        checked, context, source_row, fetched, today,
                    )
                    if binding is None:
                        raise ValueError("extractor_evidence_invalid")
                    staged_extracted.append((checked, binding))
                for checked, binding in staged_extracted:
                    candidate_contexts[checked["candidate_id"]] = binding
                    if checked["candidate_id"] not in persisted_work_ids:
                        work.append(checked)
                        persisted_work_ids.add(checked["candidate_id"])
            except StopIteration:
                pass
            except Exception:
                result["extractor"] = {
                    "source_id": selected["source_id"], "status": "FAILED",
                    "reason": "extraction_failed",
                }
                result["exceptions"].append({"source_id": selected["source_id"],
                                             "reason": "extraction_failed"})
                try:
                    _, saved_state = store.load()
                except Exception:  # noqa: BLE001 - fail closed if quota state is unavailable
                    saved_state = None
            quota_unknown = _quota_unknown_after_extraction(
                saved_state, quota_unknown,
                extractor_invoked=extractor_invoked,
            )
            result["quota_reconciliation_required"] = quota_unknown

    for work_index, candidate in enumerate(work):
        if not isinstance(candidate, dict) \
                or (candidate.get("state") not in {"RECOVERABLE", "READY"}
                    and not (candidate.get("state") == "BATCHED"
                             and candidate.get("candidate_id") in batched_candidate_ids)) \
                or candidate.get("operation_kind") not in {
                    "SUPPRESS", "REFRESH", "RESTORE",
                }:
            continue
        ident = candidate.get("candidate_id")
        if not isinstance(ident, str):
            continue
        if runtime_budget is not None \
                and not runtime_budget.can_start_finalization(600):
            deferred = [
                row.get("candidate_id") for row in work[work_index:]
                if isinstance(row, dict)
                and isinstance(row.get("candidate_id"), str)
                and row.get("state") in {"RECOVERABLE", "READY", "BATCHED"}
                and row.get("operation_kind") in {
                    "SUPPRESS", "REFRESH", "RESTORE",
                }
                and not (
                    row.get("state") == "BATCHED"
                    and row.get("candidate_id") not in batched_candidate_ids
                )
            ]
            _record_time_budget_deferral(result, deferred)
            result["status"] = "TIME_BUDGET_DEFERRED"
            break
        recovered = _recover_ready_maintenance(
            candidate,
            context,
            source_index,
            today,
            endpoint,
            maintenance_authority or {},
        )
        if recovered is None:
            result["held_candidate_ids"].append(ident)
            continue
        maintenance_result, observation, maintenance_context = recovered
        ready_candidate = deepcopy(candidate)
        ready_candidate["state"] = "READY"
        if candidate.get("state") not in {"READY", "BATCHED"}:
            try:
                head, updated = store.load()
                existing = updated["candidates"].get(ident)
                if not isinstance(existing, dict) \
                        or revision_digest(existing) != revision_digest(candidate):
                    raise ValueError("maintenance_candidate_revision_conflict")
                updated["candidates"][ident] = ready_candidate
                _FencedStore(
                    store, endpoint, control["epoch"], runtime,
                ).commit(head, updated)
            except Exception:
                result["held_candidate_ids"].append(ident)
                continue
        maintenance_result["candidate"] = ready_candidate
        curated_results[ident] = maintenance_result
        maintenance_observations[ident] = deepcopy(observation)
        candidate_contexts[ident] = deepcopy(maintenance_context)
        receipt_summary = _receipt_summary(ident, maintenance_result)
        if receipt_summary is not None:
            receipts.append(receipt_summary)
        result["ready_candidate_ids"].append(ident)

    discover = providers.get("discover_candidates")
    if stage != "curate" and not quota_unknown and callable(discover):
        resume_candidate_ids = {
            candidate.get("candidate_id")
            for _priority, candidate in registration_resume_candidates
            if isinstance(candidate, dict)
            and isinstance(candidate.get("candidate_id"), str)
        }
        context_candidate_contexts = context.get("candidate_contexts")
        if isinstance(context_candidate_contexts, dict):
            for ident in resume_candidate_ids:
                context_candidate_contexts.pop(ident, None)
        for ident in resume_candidate_ids:
            candidate_contexts.pop(ident, None)
        try:
            discovered = discover(
                snapshot, today,
                resume_candidates=registration_resume_candidates,
            )
            if isinstance(discovered, list):
                result["discovered"] = len(discovered)
                admitted, deferred = _dependency_closed_discoveries(
                    discovered, state or {},
                )
                if deferred:
                    result["exceptions"].append({
                        "reason": "candidate_dependency_unavailable",
                    })
                    result["held_candidate_ids"].extend(deferred)
                for checked in admitted:
                    if checked["candidate_id"] not in persisted_work_ids:
                        work.append(checked)
                        persisted_work_ids.add(checked["candidate_id"])
        except Exception:
            result["exceptions"].append({"reason": "discovery_failed"})

    discovered_contexts = context.get("candidate_contexts")
    if isinstance(discovered_contexts, dict):
        candidate_contexts.update({
            ident: deepcopy(bindings)
            for ident, bindings in discovered_contexts.items()
            if isinstance(ident, str) and isinstance(bindings, dict)
            and ident not in candidate_contexts
        })
    context["candidate_contexts"] = candidate_contexts

    if stage == "maintenance":
        # This stage deliberately records only typed candidate cache rows.
        # Receipt authentication and all semantic effects wait until a later
        # completed run can prove the exact job/step log.
        staged = []
        for candidate in work:
            checked = None
            commit_attempted = False
            try:
                checked = validate_candidate(candidate)
                if checked["state"] not in {
                    "DISCOVERED", "EXTRACTED", "VALIDATED", "RECOVERABLE",
                }:
                    continue
                head, updated = store.load()
                existing = updated["candidates"].get(checked["candidate_id"])
                if existing is not None:
                    if revision_digest(existing) != revision_digest(checked):
                        raise ValueError("staged_candidate_revision_conflict")
                    continue
                if not _persisted_dependency_closure_available(
                    checked, updated["candidates"],
                ):
                    raise ValueError("staged_candidate_dependency_unavailable")
                updated["candidates"][checked["candidate_id"]] = checked
                commit_attempted = True
                _FencedStore(
                    store, endpoint, control["epoch"], runtime,
                ).commit(head, updated)
                staged.append(checked["candidate_id"])
            except Exception:
                reconciled = False
                if commit_attempted and checked is not None:
                    try:
                        _, latest = store.load()
                        persisted = latest["candidates"].get(checked["candidate_id"])
                        reconciled = (
                            isinstance(persisted, dict)
                            and revision_digest(persisted) == revision_digest(checked)
                            and _persisted_dependency_closure_available(
                                persisted, latest["candidates"],
                            )
                        )
                    except Exception:
                        reconciled = False
                if checked is not None:
                    candidate_id = checked["candidate_id"]
                elif isinstance(candidate, dict):
                    candidate_id = candidate.get("candidate_id", "unknown")
                else:
                    candidate_id = "unknown"
                if reconciled:
                    staged.append(candidate_id)
                else:
                    result["held_candidate_ids"].append(candidate_id)
        result["staged_candidate_ids"] = sorted(staged)
        result["held_candidate_ids"] = sorted(set(result["held_candidate_ids"]))
        result["status"] = (
            "QUOTA_RECONCILIATION_REQUIRED" if quota_unknown else
            "TIME_BUDGET_DEFERRED" if result["time_budget_deferred_count"]
            or result["time_budget_deferred_source_count"] else
            "MAINTENANCE_STAGED" if staged or result.get(
                "attestation_pending_candidate_ids",
            ) or result["ready_candidate_ids"] or result["suppressed"]
            or result["refreshed"] else
            "HELD" if result["held_candidate_ids"] or result["exceptions"]
            else "MAINTENANCE_COMPLETE"
        )
        return _finalize_time_budget_deferral_summary(result)

    context["maintenance_observations"] = maintenance_observations
    curator = providers.get("curate")
    seen = set(curated_results)
    for work_index, candidate in enumerate(work):
        ident = candidate.get("candidate_id") if isinstance(candidate, dict) else None
        if not isinstance(ident, str) or ident in seen:
            continue
        seen.add(ident)
        if candidate.get("operation_kind") == "SEMANTIC":
            required_source_ids = {candidate.get("source_id")} | {
                item.get("source_id")
                for item in candidate.get("evidence", [])
                if isinstance(item, dict)
            }
            if required_source_ids.intersection(suspended_source_ids):
                result["held_candidate_ids"] = sorted(
                    set(result["held_candidate_ids"]) | {ident},
                )
                holds = result.setdefault("candidate_context_holds", [])
                if not any(
                    hold.get("candidate_id") == ident
                    and hold.get("reason") == "source_suspended"
                    for hold in holds
                ):
                    holds.append({
                        "candidate_id": ident,
                        "reason": "source_suspended",
                    })
                continue
        if candidate.get("operation_kind") in {"SUPPRESS", "REFRESH", "RESTORE"}:
            # Maintenance is authorized by its own receipt kind and must never
            # fall through to semantic inference while that receipt is pending.
            result["held_candidate_ids"].append(ident)
            continue
        if candidate.get("state") == "BATCHED" \
                and ident not in batched_candidate_ids:
            result["held_candidate_ids"].append(ident)
            continue
        if quota_unknown and candidate.get("state") not in {
            "CURATED", "READY", "BATCHED",
        }:
            result["quota_holds"] += 1
            result["held_candidate_ids"].append(ident)
            continue
        if runtime_budget is not None \
                and not runtime_budget.can_start_inference():
            has_prior_curator_attempt = any(
                isinstance(attempt, dict)
                and attempt.get("candidate_id") == ident
                and attempt.get("kind") == "curator"
                and attempt.get("status") in {"RESERVED", "CONSUMED"}
                for attempt in state.get("attempts", {}).values()
            )
            if has_prior_curator_attempt \
                    and not runtime_budget.can_start_finalization(600):
                deferred = _unprocessed_candidate_ids(work, work_index)
                _persist_deferred_candidates(
                    _FencedStore(store, endpoint, control["epoch"], runtime),
                    work[work_index:],
                )
                _record_time_budget_deferral(result, deferred)
                result["held_candidate_ids"] = sorted(set(
                    result["held_candidate_ids"] + deferred,
                ))
                result["status"] = "TIME_BUDGET_DEFERRED"
                break
        if not callable(curator):
            result["held_candidate_ids"].append(ident)
            continue
        try:
            validated = validate_candidate(candidate)
            candidate_contexts = context.get("candidate_contexts", {})
            candidate_context = (
                candidate_contexts.get(ident)
                if isinstance(candidate_contexts, dict)
                else None
            )
            if not isinstance(candidate_context, dict):
                if stage == "curate":
                    _curator_hold(result, ident, {"reason": "candidate_context_unavailable"})
                    continue
                candidate_context = context
            authority = _receipt_authority(providers, endpoint, control, runtime)
            if authority is None:
                # A failed authority lookup is not a candidate context defect.
                _curator_hold(result, ident, {
                    "reason": "receipt_authority_unavailable",
                })
                continue
            if validated["state"] in {"DISCOVERED", "EXTRACTED"} \
                    and _staged_evidence_matches(validated, candidate_context, context):
                head, updated = store.load()
                existing = updated["candidates"].get(ident)
                if not isinstance(existing, dict) \
                        or existing.get("state") != validated["state"] \
                        or revision_digest(existing) != revision_digest(validated):
                    raise ValueError("staged_candidate_revision_conflict")
                validated["state"] = "VALIDATED"
                updated["candidates"][ident] = deepcopy(validated)
                _FencedStore(store, endpoint, control["epoch"], runtime).commit(head, updated)
            curated = curator(
                validated,
                candidate_context,
                _FencedStore(store, endpoint, control["epoch"], runtime),
                _FencedProvider(
                    providers.get("curator_provider"),
                    endpoint,
                    control["epoch"],
                    runtime,
                    runtime_budget,
                ),
                providers.get("fetch_evidence"),
                clock,
                authority,
            )
        except Exception:
            result["exceptions"].append({
                "candidate_id": ident,
                "reason": "curation_unavailable",
            })
            result["curator_holds"].append({
                "candidate_id": ident, "reason": "curation_unavailable",
            })
            result["held_candidate_ids"].append(ident)
            continue
        if isinstance(curated, dict) \
                and curated.get("reason") == "time_budget_deferred":
            deferred = _unprocessed_candidate_ids(work, work_index)
            _persist_deferred_candidates(
                _FencedStore(store, endpoint, control["epoch"], runtime),
                work[work_index:],
            )
            _record_time_budget_deferral(result, deferred)
            result["held_candidate_ids"] = sorted(set(
                result["held_candidate_ids"] + deferred,
            ))
            result["status"] = "TIME_BUDGET_DEFERRED"
            break
        if isinstance(curated, dict) and (
            curated.get("state") == "WAIT_QUOTA"
            or (curated.get("state") == "RECOVERABLE"
                and curated.get("reason") == "WAIT_QUOTA")
        ):
            _curator_hold(result, ident, curated)
            continue
        if isinstance(candidate, dict) and candidate.get("state") == "BATCHED" \
                and isinstance(curated, dict) and curated.get("authenticated") is True \
                and isinstance(curated.get("candidate"), dict):
            curated = deepcopy(curated)
            curated["state"] = "CURATED"
            curated["candidate"]["state"] = "CURATED"
        receipt_authority = _receipt_authority(
            providers, endpoint, control, runtime,
        )
        if not _candidate_result(
            candidate, curated, candidate_context, runtime,
            endpoint, receipt_authority,
        ):
            _curator_hold(result, ident, curated)
            continue
        ready_candidate = validate_candidate(curated["candidate"])
        # Preserve the original issuer only in the candidate-scoped binding
        # after current-context compatibility and API attestation have passed.
        # The root context and batch base always remain the live master.
        if curated["decision"]["master_sha"] != context.get("master_sha"):
            candidate_contexts[ident] = {
                **deepcopy(candidate_context),
                "master_sha": curated["decision"]["master_sha"],
                "workflow_blob_sha": curated["decision"]["workflow_blob_sha"],
            }
        curated_results[ident] = deepcopy(curated)
        receipt_summary = _receipt_summary(ident, curated)
        if receipt_summary is not None:
            receipts.append(receipt_summary)
        result["ready_candidate_ids"].append(ident)
        try:
            head, updated = store.load()
            if candidate.get("state") != "BATCHED":
                updated["candidates"][ident] = ready_candidate
            elif not isinstance(updated["candidates"].get(ident), dict) \
                    or updated["candidates"][ident].get("state") != "BATCHED":
                raise ValueError("batched_candidate_state_conflict")
        except Exception:
            # A candidate must only be affected by its own state read/update
            # cycle; unrelated candidates keep their independent outcomes.
            result["ready_candidate_ids"].remove(ident)
            result["held_candidate_ids"].append(ident)
            continue
        try:
            _FencedStore(
                store, endpoint, control["epoch"], runtime,
            ).commit(head, updated)
        except Exception:
            result["ready_candidate_ids"].remove(ident)
            result["held_candidate_ids"].append(ident)
    result["ready_candidate_ids"] = sorted(set(result["ready_candidate_ids"]))
    result["held_candidate_ids"] = sorted(set(result["held_candidate_ids"]))
    result["receipts"] = sorted(receipts, key=lambda item: item["candidate_id"])
    context_receipts = context.get("receipts")
    if isinstance(context_receipts, dict):
        context_receipts.update(deepcopy(curated_results))
    expected_batch_id = None
    if mode == "autonomous" and batched_candidate_ids_by_batch:
        active = {ident: state["batches"][ident] for ident in batched_candidate_ids_by_batch}
        if any(row.get("base") != control["master_sha"] or row.get("control_epoch") != control["epoch"]
               for row in active.values()):
            # Other observations and candidates may progress, but never add
            # another merge while an older active identity is unresolved.
            result["status"] = "STALE_BATCH_HOLD"
            return _finalize_time_budget_deferral_summary(result)
        if len(active) != 1:
            result["status"] = "ACTIVE_BATCH_HELD"
            return _finalize_time_budget_deferral_summary(result)
        expected_batch_id = next(iter(active))
        if not batched_candidate_ids_by_batch[expected_batch_id] <= set(result["ready_candidate_ids"]):
            result["status"] = "ACTIVE_BATCH_HELD"
            return _finalize_time_budget_deferral_summary(result)
    if result["ready_candidate_ids"] and mode in {"assisted", "autonomous"}:
        ready_for_batch = [
            validate_candidate(curated_results[ident]["candidate"])
            for ident in result["ready_candidate_ids"]
            if ident in curated_results
        ]
        new_candidates = [
            candidate for candidate in ready_for_batch
            if candidate["candidate_id"] not in batched_candidate_ids
        ]
        if expected_batch_id is not None:
            ready_for_batch = [
                candidate for candidate in ready_for_batch
                if candidate["candidate_id"] in batched_candidate_ids_by_batch[expected_batch_id]
            ]
        elif new_candidates:
            # Persisted BATCHED candidates already belong to an exact existing
            # batch. Never combine them with newly resumed unbatched candidates
            # into a second batch or a second PR.
            ready_for_batch = new_candidates
        elif batched_candidate_ids_by_batch:
            first_batch_id = sorted(batched_candidate_ids_by_batch)[0]
            first_batch_candidates = batched_candidate_ids_by_batch[first_batch_id]
            ready_for_batch = [
                candidate for candidate in ready_for_batch
                if candidate["candidate_id"] in first_batch_candidates
            ]
        if runtime_budget is not None \
                and not runtime_budget.can_start_finalization(
                    knowledge_runtime_budget.FINALIZATION_RESERVE_SECONDS,
                ):
            deferred = sorted({
                candidate["candidate_id"] for candidate in ready_for_batch
            })
            _record_time_budget_deferral(result, deferred)
            result["status"] = "TIME_BUDGET_DEFERRED"
        else:
            budget_options = (
                {"runtime_budget": runtime_budget}
                if runtime_budget is not None else {}
            )
            _prepare_and_publish(
                ready_for_batch,
                curated_results,
                context,
                store,
                endpoint,
                control,
                runtime,
                mode,
                result,
                expected_batch_id=expected_batch_id,
                **budget_options,
            )
    elif result["status"] == "TIME_BUDGET_DEFERRED":
        result["status"] = "TIME_BUDGET_DEFERRED"
    elif quota_unknown:
        result["status"] = "QUOTA_RECONCILIATION_REQUIRED"
    elif result["ready_candidate_ids"]:
        result["status"] = "READY"
    elif result["quota_holds"]:
        result["status"] = "QUOTA_RECONCILIATION_REQUIRED" if quota_unknown else "WAIT_QUOTA"
    elif result["suppressed"] or result["refreshed"]:
        result["status"] = "MAINTENANCE_COMPLETE"
    elif not result["discovered"] and not result["due_count"]:
        result["status"] = "NO_ELIGIBLE_CANDIDATES"
    else:
        result["status"] = "HELD"
    return _finalize_time_budget_deferral_summary(result)


def migration_report(observations, canonical_registry, ledgers):
    """Return a read-only, bounded report; never writes or infers adoption."""
    state = knowledge_state.reconcile_legacy(
        observations, canonical_registry, ledgers,
    )
    migration = state["migration"]
    budget_flags = {
        "curator": state["budgets"]["curator"]["reconciliation_required"],
        "extractor": state["budgets"]["extractor"]["reconciliation_required"],
    }
    return {
        "schema_version": 1,
        "status": "RECONCILIATION_REQUIRED" if any(budget_flags.values()) else "READY",
        "rollback_ready": not any(budget_flags.values()),
        "adopted_identities": migration["report"]["adopted_identities"],
        "closed_unadopted": migration["report"]["closed_unadopted"],
        "imported_advisory_attempts": migration["report"]["imported_advisory_attempts"],
        "quota_reconciliation_required": budget_flags,
        "identity_map": deepcopy(migration["identity_map"]),
        "closed_unadopted_ids": list(migration["closed_unadopted"]),
    }


def _verify_published_read_only(endpoint, batch_id, row, canonical_merge):
    """Re-verify an already published merge without writing state or dispatching.

    A verified merge M may only be reconciled read-only while master has since
    advanced to N: re-dispatching M would publish stale pages against N.
    """
    if not isinstance(canonical_merge, dict) \
            or set(canonical_merge) != {
                "status", "ancestor", "base", "batch_id", "tree_digest",
                "receipt_digest", "record_digests", "merge_sha",
            } or canonical_merge.get("status") != "MERGED" \
            or canonical_merge.get("ancestor") is not True \
            or canonical_merge.get("base") != row.get("base") \
            or canonical_merge.get("batch_id") != batch_id \
            or canonical_merge.get("tree_digest") != row.get("expected_tree") \
            or canonical_merge.get("merge_sha") != row.get("merge_sha"):
        return {
            "status": "HOLD", "reason": "canonical_merge_mismatch",
            "batch_id": batch_id,
        }
    receipt_path = f"adoptions/{batch_id}.json"
    file_digests = row.get("file_digests")
    if not isinstance(file_digests, dict) \
            or canonical_merge.get("receipt_digest") != file_digests.get(receipt_path) \
            or canonical_merge.get("record_digests") != row.get("record_digests"):
        return {
            "status": "HOLD", "reason": "canonical_merge_mismatch",
            "batch_id": batch_id,
        }
    expected_getter = getattr(endpoint, "expected_publication_manifest", None)
    verify = getattr(endpoint, "verify_publication", None)
    if not callable(expected_getter) or not callable(verify):
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    build_date = row.get("published_build_date")
    if build_date is not None:
        try:
            knowledge_state._valid_day(
                build_date, "publication_build_date",
            )
        except ValueError:
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    try:
        expected_manifest = expected_getter(
            batch_id,
            canonical_merge["merge_sha"],
            build_date=build_date,
        )
    except Exception:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if not isinstance(expected_manifest, str) \
            or not SHA256.fullmatch(expected_manifest):
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    recorded_manifest = row.get("publication_manifest_sha256")
    if recorded_manifest is not None and recorded_manifest != expected_manifest:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    try:
        observed = verify(batch_id, build_date=build_date)
    except Exception:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if isinstance(observed, dict) \
            and observed.get("manifest_sha256") == expected_manifest:
        return {
            "status": "PUBLISHED",
            "batch_id": batch_id,
            "manifest_sha256": expected_manifest,
            "read_only": True,
        }
    return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}


def _settle_historical_publication(
    endpoint, store, runtime, control, expected_head, batch_id,
    input_batch, row, proof,
):
    """Settle an already-published historical merge under today's fence."""
    held = {"status": "HOLD", "batch_id": batch_id}
    if control.get("master_sha") != runtime.get("master_sha") \
            or row.get("control_epoch") != control.get("epoch") \
            or runtime.get("control_epoch") != control.get("epoch") \
            or runtime.get("mode") != "autonomous" \
            or not authorize_mutation(
                control, control.get("epoch"), "pipeline", runtime,
            ):
        return {**held, "reason": "PUBLICATION_AUTHORIZATION_DENIED"}
    proof_fields = {
        "status", "ancestor", "base", "batch_id", "tree_digest",
        "receipt_digest", "record_digests", "merge_sha",
    }
    if not isinstance(proof, dict) or set(proof) != proof_fields \
            or proof.get("status") != "MERGED" \
            or proof.get("ancestor") is not True \
            or not isinstance(proof.get("merge_sha"), str) \
            or not GIT_SHA.fullmatch(proof["merge_sha"]) \
            or proof.get("batch_id") != batch_id \
            or proof.get("base") != row.get("base") \
            or proof.get("tree_digest") != row.get("expected_tree") \
            or row.get("merge_tree_digest") not in {
                None, proof.get("tree_digest"),
            } \
            or proof.get("merge_sha") != row.get("merge_sha") \
            or proof.get("record_digests") != row.get("record_digests") \
            or proof.get("receipt_digest") != row.get("file_digests", {}).get(
                f"adoptions/{batch_id}.json",
            ):
        return {**held, "reason": "canonical_merge_mismatch"}
    identity_fields = (
        "batch_id", "base", "head", "pr_number", "items",
        "record_digests", "file_digests", "expected_tree",
        "policy_identity", "control_epoch", "merge_sha",
    )
    if row.get("status") not in {"MERGED", "PUBLISHED"} \
            or row.get("publication_dispatch") is not None \
            or any(
                input_batch.get(field) != row.get(field)
                for field in identity_fields
            ):
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    for field in identity_fields:
        if field not in row:
            return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    evidence_fields = {
        "kind", "manifest_sha256", "build_date", "run_id",
        "run_attempt", "health_run_id", "health_run_attempt",
        "artifact_id", "artifact_sha256", "pages_workflow_id",
        "health_workflow_id",
    }
    verifier = getattr(endpoint, "verify_historical_publication", None)
    if row.get("status") == "PUBLISHED":
        stored = row.get("publication_evidence")
        if (
            isinstance(stored, dict) and set(stored) == evidence_fields
            and stored.get("kind") == "OWNER_MANUAL_PAGES"
            and stored.get("manifest_sha256")
            == row.get("publication_manifest_sha256")
            and stored.get("build_date") == row.get("published_build_date")
            and stored.get("run_id") == row.get("published_run_id")
            and stored.get("run_attempt") == row.get("published_run_attempt")
        ):
            return {
                "status": "PUBLISHED", "batch_id": batch_id,
                "source_commit": row["merge_sha"],
                "manifest_sha256": stored["manifest_sha256"],
                "historical": True,
                "idempotent": True,
            }
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    if not callable(verifier):
        return {**held, "reason": "PUBLICATION_EVIDENCE_UNAVAILABLE"}
    try:
        evidence = verifier(batch_id, row["merge_sha"])
    except Exception as exc:
        reason = str(exc)
        if reason == "github_publication_evidence_expired":
            return {**held, "reason": "PUBLICATION_EVIDENCE_EXPIRED"}
        if reason == "github_publication_owner_identity":
            return {**held, "reason": "PUBLICATION_AUTHORIZATION_DENIED"}
        if reason in {
            "github_publication_run_changed", "github_publication_run_ambiguous",
            "github_publication_verifier_changed", "github_manifest_archive_digest",
            "github_manifest_archive_shape", "github_manifest_archive_entries",
            "github_manifest_export_digest", "github_manifest_artifact_identity",
        }:
            return {**held, "reason": "PUBLICATION_IDENTITY_MISMATCH"}
        return {**held, "reason": "PUBLICATION_EVIDENCE_UNAVAILABLE"}
    if isinstance(evidence, dict) and evidence.get("status") \
            == "PUBLICATION_HEALTH_UNVERIFIED":
        return {**held, "reason": "PUBLICATION_HEALTH_UNVERIFIED"}
    if isinstance(evidence, dict) and evidence.get("status") \
            == "PUBLICATION_EVIDENCE_UNAVAILABLE":
        return {**held, "reason": "PUBLICATION_EVIDENCE_UNAVAILABLE"}
    if not isinstance(evidence, dict) or set(evidence) != evidence_fields \
            or evidence.get("kind") != "OWNER_MANUAL_PAGES" \
            or not isinstance(evidence.get("manifest_sha256"), str) \
            or not SHA256.fullmatch(evidence["manifest_sha256"]) \
            or not isinstance(evidence.get("artifact_sha256"), str) \
            or not SHA256.fullmatch(evidence["artifact_sha256"]):
        return {**held, "reason": "PUBLICATION_IDENTITY_MISMATCH"}
    try:
        knowledge_state._valid_day(
            evidence["build_date"], "publication_build_date",
        )
    except (KeyError, TypeError, ValueError):
        return {**held, "reason": "PUBLICATION_IDENTITY_MISMATCH"}
    for field in (
        "run_id", "run_attempt", "health_run_id", "health_run_attempt",
        "artifact_id", "pages_workflow_id", "health_workflow_id",
    ):
        if type(evidence.get(field)) is not int or evidence[field] <= 0:
            return {**held, "reason": "PUBLICATION_IDENTITY_MISMATCH"}

    try:
        latest_head, updated = store.load()
        if latest_head != expected_head or updated["batches"].get(batch_id) != row:
            return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
        for item in row.get("items", []):
            candidate = updated["candidates"].get(item.get("candidate_id"))
            if not isinstance(candidate, dict) \
                    or revision_digest(candidate) != item.get("revision_digest") \
                    or candidate.get("state") not in {"BATCHED", "MERGED"}:
                return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
            candidate["state"] = "MERGED"
        settled = updated["batches"][batch_id]
        if settled.get("publication_manifest_sha256") not in {
            None, evidence["manifest_sha256"],
        }:
            return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
        settled.update({
            "status": "PUBLISHED",
            "merge_tree_digest": proof["tree_digest"],
            "publication_manifest_sha256": evidence["manifest_sha256"],
            "published_build_date": evidence["build_date"],
            "published_run_id": evidence["run_id"],
            "published_run_attempt": evidence["run_attempt"],
            "publication_evidence": deepcopy(evidence),
        })
        intended = deepcopy(updated)
        try:
            _FencedStore(
                store, endpoint, control["epoch"], runtime,
            ).commit(latest_head, updated)
        except Exception:
            # A lost response is resolved only by reading the canonical CAS
            # state; never repeat a possibly completed write blindly.
            read_head, readback = store.load()
            if readback != intended:
                return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
        read_head, readback = store.load()
        if not isinstance(read_head, str) or readback != intended:
            return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    except Exception:
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    return {
        "status": "PUBLISHED",
        "batch_id": batch_id,
        "source_commit": row["merge_sha"],
        "manifest_sha256": evidence["manifest_sha256"],
        "historical": True,
    }


def _verify_saved_scheduled_publication(batch_id, row, canonical_merge):
    """Return stored Owner-scheduled publication evidence without writing state."""
    held = {"status": "HOLD", "batch_id": batch_id}
    proof_fields = {
        "status", "ancestor", "base", "batch_id", "tree_digest",
        "receipt_digest", "record_digests", "merge_sha",
    }
    if not isinstance(canonical_merge, dict) \
            or set(canonical_merge) != proof_fields \
            or canonical_merge.get("status") != "MERGED" \
            or canonical_merge.get("ancestor") is not True \
            or canonical_merge.get("batch_id") != batch_id \
            or canonical_merge.get("base") != row.get("base") \
            or canonical_merge.get("tree_digest") != row.get("expected_tree") \
            or canonical_merge.get("merge_sha") != row.get("merge_sha") \
            or canonical_merge.get("record_digests") != row.get("record_digests") \
            or canonical_merge.get("receipt_digest") != row.get(
                "file_digests", {},
            ).get(f"adoptions/{batch_id}.json"):
        return {**held, "reason": "canonical_merge_mismatch"}
    evidence_fields = {
        "kind", "manifest_sha256", "expected_manifest_sha256",
        "build_date", "run_id", "run_attempt", "health_run_id",
        "health_run_attempt", "artifact_id", "artifact_sha256",
        "pages_workflow_id", "health_workflow_id", "model_variables",
        "approval",
    }
    evidence = row.get("publication_evidence")
    if not isinstance(evidence, dict) or set(evidence) != evidence_fields \
            or evidence.get("kind") != "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION":
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    approval = evidence.get("approval")
    approval_fields = {
        "digest", "payload", "owner_id", "run_id", "run_attempt",
        "workflow_id",
    }
    if not isinstance(approval, dict) or set(approval) != approval_fields \
            or not isinstance(approval.get("payload"), dict):
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    payload = approval["payload"]
    try:
        calculated = knowledge_state.publication_approval_digest(payload)
        knowledge_state._valid_day(
            evidence.get("build_date"), "publication_build_date",
        )
    except (TypeError, ValueError):
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    if approval.get("digest") != calculated \
            or not isinstance(evidence.get("manifest_sha256"), str) \
            or not SHA256.fullmatch(evidence["manifest_sha256"]) \
            or not isinstance(evidence.get("expected_manifest_sha256"), str) \
            or not SHA256.fullmatch(evidence["expected_manifest_sha256"]) \
            or not isinstance(evidence.get("artifact_sha256"), str) \
            or not SHA256.fullmatch(evidence["artifact_sha256"]):
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    for field in (
        "run_id", "run_attempt", "health_run_id", "health_run_attempt",
        "artifact_id", "pages_workflow_id", "health_workflow_id",
    ):
        if type(evidence.get(field)) is not int or evidence[field] <= 0:
            return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    for field in ("owner_id", "run_id", "run_attempt", "workflow_id"):
        if type(approval.get(field)) is not int or approval[field] <= 0:
            return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    variables = evidence.get("model_variables")
    if not isinstance(variables, dict) or set(variables) != {
        "expected_sha256", "published_sha256", "difference_paths",
        "values_sha256",
    } or variables.get("difference_paths") != [
        "api/v1/model-variables.json",
    ]:
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    identity_sha = hashlib.sha256(canonical({
        field: row.get(field)
        for field in (
            "batch_id", "base", "head", "pr_number", "items",
            "record_digests", "file_digests", "expected_tree",
            "policy_identity", "control_epoch", "merge_sha",
        )
    })).hexdigest()
    history = row.get("publication_dispatch_history")
    expected_payload = {
        "repository": REPOSITORY,
        "operation": "reconcile-publication",
        "batch_id": batch_id,
        "batch_identity_sha256": identity_sha,
        "merge_sha": row.get("merge_sha"),
        "control_epoch": row.get("control_epoch"),
        "dispatch_attempt": history.get("attempt") if isinstance(history, dict) else None,
        "expected_manifest_sha256": evidence["expected_manifest_sha256"],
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
        "model_variables": variables,
    }
    if row.get("status") != "PUBLISHED" \
            or not isinstance(history, dict) \
            or set(history) != {
                "merge_sha", "manifest_sha256", "build_date", "attempt", "run_id",
            } \
            or history.get("merge_sha") != row.get("merge_sha") \
            or history.get("manifest_sha256") != evidence["expected_manifest_sha256"] \
            or history.get("build_date") != evidence["build_date"] \
            or history.get("run_id") is not None \
            or row.get("publication_manifest_sha256") \
            != evidence["expected_manifest_sha256"] \
            or row.get("published_manifest_sha256") != evidence["manifest_sha256"] \
            or row.get("published_build_date") != evidence["build_date"] \
            or row.get("published_run_id") != evidence["run_id"] \
            or row.get("published_run_attempt") != evidence["run_attempt"] \
            or any(payload.get(key) != value for key, value in expected_payload.items()):
        return {**held, "reason": "PUBLICATION_STATE_CONFLICT"}
    return {
        "status": "PUBLISHED",
        "batch_id": batch_id,
        "source_commit": row["merge_sha"],
        "manifest_sha256": evidence["manifest_sha256"],
        "idempotent": True,
    }


def resume(batch, endpoint, store, runtime=None):
    """Reconcile a possibly merged batch and retry only exact-manifest publication."""
    if not isinstance(batch, dict):
        return {"status": "HOLD", "reason": "batch_invalid"}
    batch_id = batch.get("batch_id")
    if not isinstance(batch_id, str) or not SHA256.fullmatch(batch_id):
        return {"status": "HOLD", "reason": "batch_invalid"}
    if runtime is None:
        runtime = _runtime(endpoint, {}, "autonomous")
    else:
        runtime = deepcopy(runtime)
    try:
        control = load_live_control(endpoint)
    except (TypeError, ValueError):
        return {"status": "HOLD", "reason": "control_unavailable"}
    if not authorize_mutation(control, control["epoch"], "pipeline", runtime):
        return {"status": "HOLD", "reason": "pipeline_not_authorized"}
    try:
        head, state = store.load()
    except Exception:
        return {"status": "HOLD", "reason": "state_unavailable"}
    current = state["batches"].get(batch_id)
    if not isinstance(current, dict):
        return {"status": "HOLD", "reason": "batch_missing"}
    for field in (
        "base", "items", "record_digests", "file_digests",
        "expected_tree", "policy_identity", "control_epoch",
    ):
        if field in batch and batch.get(field) != current.get(field):
            return {"status": "HOLD", "reason": "batch_identity_mismatch"}
    pending_manifest = current.get("publication_manifest_sha256")
    read_only = (
        current.get("status") == "PUBLISHED"
        and isinstance(pending_manifest, str)
        and SHA256.fullmatch(pending_manifest)
        and isinstance(current.get("merge_sha"), str)
        and GIT_SHA.fullmatch(current["merge_sha"])
    )
    try:
        canonical_merge = endpoint.canonical_merge(batch_id)
    except Exception:
        return {"status": "HOLD", "reason": "merge_reconciliation_failed"}
    if isinstance(canonical_merge, dict) \
            and canonical_merge.get("status") == "RACE":
        return {
            "status": "ALERT", "reason": "master_advanced_race",
            "batch_id": batch_id,
        }
    if isinstance(canonical_merge, dict) \
            and canonical_merge.get("status") == "MERGED" \
            and control.get("master_sha") != current.get("merge_sha") \
            and runtime.get("master_sha") == control.get("master_sha") \
            and runtime.get("mode") == "autonomous" \
            and current.get("status") == "MERGED" \
            and current.get("publication_dispatch") is not None:
        return {
            "status": "HOLD",
            "reason": "PUBLICATION_STATE_CONFLICT",
            "batch_id": batch_id,
        }
    if isinstance(canonical_merge, dict) \
            and canonical_merge.get("status") == "MERGED" \
            and control.get("master_sha") != current.get("merge_sha") \
            and runtime.get("master_sha") == control.get("master_sha") \
            and runtime.get("mode") == "autonomous" \
            and current.get("status") == "MERGED":
        return _settle_historical_publication(
            endpoint, store, runtime, control, head, batch_id,
            batch, current, canonical_merge,
        )
    if isinstance(canonical_merge, dict) \
            and canonical_merge.get("status") == "MERGED" \
            and current.get("status") == "PUBLISHED" \
            and runtime.get("mode") == "autonomous" \
            and "publication_evidence" in current \
            and batch.get("publication_evidence") == current.get(
                "publication_evidence",
            ):
        evidence = current.get("publication_evidence")
        if isinstance(evidence, dict) and evidence.get("kind") \
                == "OWNER_AUTHORIZED_SCHEDULED_PUBLICATION":
            return _verify_saved_scheduled_publication(
                batch_id, current, canonical_merge,
            )
        return _settle_historical_publication(
            endpoint, store, runtime, control, head, batch_id,
            batch, current, canonical_merge,
        )
    if read_only:
        # An already published batch must never dispatch again, even when a
        # fully authorized runtime resumes it after master moved on.
        return _verify_published_read_only(
            endpoint, batch_id, current, canonical_merge,
        )
    if isinstance(canonical_merge, dict) \
            and canonical_merge.get("status") == "MERGED":
        merge_sha = canonical_merge.get("merge_sha")
        if not isinstance(merge_sha, str) or not GIT_SHA.fullmatch(merge_sha) \
                or canonical_merge.get("batch_id") != batch_id \
                or canonical_merge.get("base") != current.get("base") \
                or canonical_merge.get("ancestor") is not True \
                or runtime.get("master_sha") not in {current.get("base"), merge_sha}:
            return {"status": "HOLD", "reason": "merge_master_identity_mismatch"}
        if control.get("master_sha") != merge_sha:
            # Master already advanced past this verified merge before the
            # PUBLISHED marker could be persisted. Reconciling the live
            # publication read-only is the only safe outcome; never re-dispatch
            # Pages for the old SHA or write state against the new master.
            return _verify_published_read_only(
                endpoint, batch_id, current, canonical_merge,
            )
        # The ordinary merge is the only permitted master-SHA transition for
        # this batch. Rebase subsequent fenced publication/state effects to the
        # exact verified current merge commit, never to an arbitrary new HEAD.
        runtime["master_sha"] = merge_sha
    elif runtime.get("master_sha") != control.get("master_sha"):
        return {"status": "HOLD", "reason": "master_commit_changed"}
    try:
        merged = knowledge_batch.reconcile_merge(
            current,
            endpoint,
            _FencedStore(store, endpoint, current.get("control_epoch"), runtime),
        )
    except Exception:
        return {"status": "HOLD", "reason": "merge_reconciliation_failed"}
    if not isinstance(merged, dict) or merged.get("status") != "MERGED":
        status = merged.get("status") if isinstance(merged, dict) else "HOLD"
        if status == "PUBLISHED":
            # A cached publication marker is not enough; continue to exact HTTP
            # verification below after canonical merge ancestry was rechecked.
            pass
        elif status != "MERGED":
            return {"status": status, "batch_id": batch_id}
    if not isinstance(merged, dict) or merged.get("status") not in {"MERGED", "PUBLISHED"}:
        return {"status": "HOLD", "batch_id": batch_id}
    expected_getter = getattr(endpoint, "expected_publication_manifest", None)
    build_date_getter = getattr(endpoint, "publication_build_date", None)
    attempt_getter = getattr(endpoint, "publication_dispatch_attempt", None)
    verify = getattr(endpoint, "verify_publication", None)
    dispatch = getattr(endpoint, "dispatch_pages", None)
    if not callable(expected_getter) or not callable(build_date_getter) \
            or not callable(attempt_getter) or not callable(verify) \
            or not callable(dispatch):
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    merge_sha = merged["merge_sha"]
    try:
        _state_head, latest_state = store.load()
        publication_row = latest_state["batches"].get(batch_id)
    except Exception:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if not isinstance(publication_row, dict) \
            or publication_row.get("status") not in {"MERGED", "PUBLISHED"} \
            or publication_row.get("merge_sha") != merge_sha:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    intent = publication_row.get("publication_dispatch")
    try:
        build_date = (
            intent.get("build_date")
            if isinstance(intent, dict)
            else build_date_getter(batch_id, merge_sha)
        )
        knowledge_state._valid_day(build_date, "publication_build_date")
        expected_manifest = expected_getter(
            batch_id, merge_sha, build_date=build_date,
        )
    except Exception as exc:
        if str(exc) == "github_publication_history_incomplete":
            return {
                "status": "PUBLICATION_PENDING",
                "reason": "PUBLICATION_HISTORY_INCOMPLETE",
                "batch_id": batch_id,
            }
        if str(exc) == "github_publication_build_failed":
            return {
                "status": "PUBLICATION_PENDING",
                "reason": "PUBLICATION_MANIFEST_BUILD_FAILED",
                "batch_id": batch_id,
            }
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if not isinstance(expected_manifest, str) or not SHA256.fullmatch(expected_manifest):
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if isinstance(intent, dict) and (
        intent.get("merge_sha") != merge_sha
        or intent.get("manifest_sha256") != expected_manifest
        or intent.get("build_date") != build_date
    ):
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    recorded_manifest = publication_row.get("publication_manifest_sha256")
    if recorded_manifest is not None and recorded_manifest != expected_manifest:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}

    try:
        observed = verify(batch_id, build_date=build_date)
    except Exception:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if isinstance(observed, dict) \
            and observed.get("manifest_sha256") == expected_manifest:
        published = True
    else:
        published = False
        observed_status = (
            observed.get("status") if isinstance(observed, dict) else None
        )
        if observed_status == "IN_PROGRESS":
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
        if isinstance(intent, dict) and observed_status == "NOT_FOUND":
            # The dispatch may have succeeded while run indexing is delayed.
            # Keep the intent durable and never issue a second POST on absence.
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
        if isinstance(intent, dict) and observed_status == "MISMATCH":
            return {"status": "HOLD", "reason": "dispatch_ambiguous", "batch_id": batch_id}
        if observed_status not in {"NOT_FOUND", "FAILED", "OUTDATED"}:
            return {"status": "MANIFEST_MISMATCH", "batch_id": batch_id}

    def persist_intent(next_intent, previous_intent):
        try:
            head, updated = store.load()
            row = updated["batches"].get(batch_id)
            if not isinstance(row, dict) or row.get("status") != "MERGED" \
                    or row.get("merge_sha") != merge_sha \
                    or row.get("publication_dispatch") != previous_intent:
                return False
            row["publication_dispatch"] = deepcopy(next_intent)
            _FencedStore(
                store, endpoint, current["control_epoch"], runtime,
            ).commit(head, updated)
        except Exception:
            return False
        return True

    def persist_run_id(run_id, expected_intent):
        try:
            head, updated = store.load()
            row = updated["batches"].get(batch_id)
            if not isinstance(row, dict) \
                    or row.get("publication_dispatch") != expected_intent:
                return False
            row["publication_dispatch"]["run_id"] = run_id
            _FencedStore(
                store, endpoint, current["control_epoch"], runtime,
            ).commit(head, updated)
        except Exception:
            return False
        return True

    def persist_published():
        try:
            head, updated = store.load()
            row = updated["batches"].get(batch_id)
            if not isinstance(row, dict) or row.get("status") not in {"MERGED", "PUBLISHED"} \
                    or row.get("merge_sha") != merge_sha \
                    or row.get("publication_dispatch") != intent:
                return False
            row["status"] = "PUBLISHED"
            row["publication_manifest_sha256"] = expected_manifest
            row["published_build_date"] = build_date
            run_id = observed.get("run_id")
            run_attempt = observed.get("run_attempt")
            if run_id is not None or run_attempt is not None:
                if type(run_id) is not int or run_id <= 0 \
                        or type(run_attempt) is not int or run_attempt <= 0:
                    return False
                row["published_run_id"] = run_id
                row["published_run_attempt"] = run_attempt
            row.pop("publication_dispatch", None)
            _FencedStore(
                store, endpoint, current["control_epoch"], runtime,
            ).commit(head, updated)
        except Exception:
            return False
        return True

    if published:
        if not persist_published():
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
        return {
            "status": "PUBLISHED",
            "batch_id": batch_id,
            "manifest_sha256": expected_manifest,
            "source_commit": merge_sha,
        }

    if publication_row.get("status") == "PUBLISHED":
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}

    next_date_getter = getattr(endpoint, "next_publication_build_date", None)
    if callable(next_date_getter):
        try:
            build_date = next_date_getter()
            knowledge_state._valid_day(build_date, "publication_build_date")
            expected_manifest = expected_getter(
                batch_id, merge_sha, build_date=build_date,
            )
            if not isinstance(expected_manifest, str) or not SHA256.fullmatch(expected_manifest):
                raise ValueError("publication_manifest")
        except Exception:
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}

    try:
        next_attempt = attempt_getter(batch_id, merge_sha)
        if type(next_attempt) is not int or next_attempt <= 0:
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
        if isinstance(intent, dict) and next_attempt > intent.get("attempt", 0) + 1:
            return {"status": "HOLD", "reason": "dispatch_ambiguous", "batch_id": batch_id}
        attempt = max(
            intent.get("attempt", 0) + 1
            if isinstance(intent, dict) else 1,
            next_attempt,
        )
    except Exception:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if attempt > 2:
        return {"status": "HOLD", "batch_id": batch_id,
                "reason": "publication_attempt_limit"}
    next_intent = {
        "merge_sha": merge_sha,
        "manifest_sha256": expected_manifest,
        "build_date": build_date,
        "attempt": attempt,
        "run_id": None,
    }
    if not persist_intent(next_intent, intent):
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    intent = next_intent

    dispatched = execute_fenced_effect(
        endpoint,
        expected_epoch=current["control_epoch"],
        operation="pages_dispatch",
        runtime=runtime,
        effect=lambda: dispatch(batch_id),
    )
    if dispatched.get("status") not in {"COMPLETED", "RECONCILED"}:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    dispatch_value = dispatched.get("value")
    if isinstance(dispatch_value, dict):
        run_id = dispatch_value.get("workflow_run_id")
        if set(dispatch_value) != {"workflow_run_id"} \
                or type(run_id) is not int or run_id <= 0:
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
        if not persist_run_id(run_id, intent):
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
        intent = dict(intent, run_id=run_id)
    elif dispatch_value is not None and dispatch_value is not True:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}

    try:
        observed = verify(batch_id, build_date=build_date)
    except Exception:
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if not isinstance(observed, dict):
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    if observed.get("manifest_sha256") != expected_manifest:
        if observed.get("status") in {
            "NOT_FOUND", "IN_PROGRESS", "FAILED", "OUTDATED",
        }:
            return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
        return {"status": "MANIFEST_MISMATCH", "batch_id": batch_id}
    if not persist_published():
        return {"status": "PUBLICATION_PENDING", "batch_id": batch_id}
    return {
        "status": "PUBLISHED",
        "batch_id": batch_id,
        "manifest_sha256": expected_manifest,
        "source_commit": merge_sha,
    }
