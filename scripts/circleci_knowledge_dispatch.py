#!/usr/bin/env python3
"""Dispatch one fixed daily Knowledge Pipeline slot from CircleCI."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, time, timedelta, timezone
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API_ROOT = "https://api.github.com"
API_VERSION = "2026-03-10"
OWNER = "yohi"
REPOSITORY = "agent-compass"
REPOSITORY_FULL_NAME = "yohi/agent-compass"
REPOSITORY_ID = 1473339811
DEFAULT_BRANCH = "master"
WORKFLOW_FILE = "knowledge-pipeline.yml"
SCHEDULE_TIME = time(18, 47, tzinfo=timezone.utc)
MAX_START_DELAY = timedelta(minutes=30)
HTTP_TIMEOUT_SECONDS = 15
MAX_RUN_HISTORY_PAGES = 100
APP_ID_RE = re.compile(r"^[1-9][0-9]{0,19}$")


class PreflightError(ValueError):
    """A fail-closed input, identity, history, or dispatch check failed."""


class GitHubRequestError(RuntimeError):
    """A GitHub HTTP failure that retains only its safe status code."""

    def __init__(self, status_code: int):
        self.code = status_code
        super().__init__(f"GitHub API returned HTTP {status_code}")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _slot_id(day) -> str:
    return f"circleci-{day:%Y%m%d}-1847z"


def validate_preconditions(env: dict[str, str], now: datetime) -> dict[str, str]:
    """Validate CircleCI's system trigger and the one fixed UTC daily window."""
    if env.get("CIRCLECI_TRIGGER_TYPE") != "schedule":
        raise PreflightError("pipeline trigger is not schedule")
    if env.get("CIRCLECI_GIT_BRANCH") != DEFAULT_BRANCH:
        raise PreflightError("pipeline checkout branch is not trusted master")
    if not isinstance(now, datetime) or now.tzinfo is None \
            or now.utcoffset() != timedelta(0):
        raise PreflightError("clock must be timezone-aware UTC")

    app_id = env.get("GITHUB_APP_ID", "")
    installation_id = env.get("GITHUB_INSTALLATION_ID", "")
    private_key = env.get("GITHUB_APP_PRIVATE_KEY", "")
    if not APP_ID_RE.fullmatch(app_id) or not APP_ID_RE.fullmatch(installation_id):
        raise PreflightError("GitHub App identity is missing or invalid")
    if not isinstance(private_key, str) or not private_key.strip():
        raise PreflightError("GitHub App private key is missing")

    now = now.astimezone(timezone.utc)
    scheduled = datetime.combine(now.date(), SCHEDULE_TIME)
    if not scheduled <= now < scheduled + MAX_START_DELAY:
        raise PreflightError("current time is outside the authorized UTC slot")

    return {
        "app_id": app_id,
        "installation_id": installation_id,
        "private_key": private_key.replace("\\n", "\n"),
        "repository": REPOSITORY_FULL_NAME,
        "workflow": WORKFLOW_FILE,
        "branch": DEFAULT_BRANCH,
        "mode": "autonomous",
        "slot_id": _slot_id(now.date()),
        "slot_start": scheduled.isoformat().replace("+00:00", "Z"),
        "slot_deadline": (scheduled + MAX_START_DELAY).isoformat().replace("+00:00", "Z"),
    }


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def create_app_jwt(app_id: str, private_key: str, now: datetime) -> str:
    """Create a short-lived GitHub App JWT without exposing key material."""
    issued = int(now.timestamp())
    header = _b64url(
        json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode(),
    )
    claims = _b64url(
        json.dumps(
            {"iat": issued - 60, "exp": issued + 540, "iss": app_id},
            separators=(",", ":"),
        ).encode(),
    )
    signing_input = f"{header}.{claims}".encode("ascii")
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as key_file:
            os.chmod(key_file.name, 0o600)
            key_file.write(private_key)
            key_file.flush()
            signed = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", key_file.name],
                input=signing_input,
                capture_output=True,
                check=True,
                timeout=HTTP_TIMEOUT_SECONDS,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("GitHub App JWT signing failed") from exc
    return f"{header}.{claims}.{_b64url(signed.stdout)}"


def github_request(
    method: str,
    path: str,
    token: str,
    payload: dict | None = None,
) -> tuple[int, dict]:
    """Issue exactly one bounded GitHub API request; never retry implicitly."""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        f"{API_ROOT}{path}",
        data=body,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
            "Content-Type": "application/json",
            "User-Agent": "agent-compass-circleci-scheduler",
        },
    )
    try:
        with urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raise GitHubRequestError(exc.code) from None
    except (URLError, TimeoutError, OSError, json.JSONDecodeError):
        raise RuntimeError("GitHub API acceptance is unavailable or unknown")


def has_prior_slot_run(runs: list[dict], slot: str) -> bool:
    """Return an exact-title match; malformed history is an authorization failure."""
    if not isinstance(runs, list):
        raise PreflightError("workflow run history is malformed")
    expected_title = f"Knowledge pipeline [{slot}]"
    for run in runs:
        if not isinstance(run, dict) or not isinstance(run.get("display_title"), str):
            raise PreflightError("workflow run history is incomplete")
        if run["display_title"] == expected_title:
            return True
    return False


def _all_slot_runs(
    request: Callable,
    token: str,
    slot_start: str,
    slot_deadline: str,
) -> list[dict]:
    query = urlencode({
        "event": "workflow_dispatch",
        "created": f"{slot_start}..{slot_deadline}",
        "per_page": "100",
        "page": "1",
    })
    first_status, first = request(
        "GET",
        f"/repos/{OWNER}/{REPOSITORY}/actions/workflows/{WORKFLOW_FILE}/runs?{query}",
        token,
    )
    runs = first.get("workflow_runs") if isinstance(first, dict) else None
    total = first.get("total_count") if isinstance(first, dict) else None
    if first_status != 200 or not isinstance(runs, list) or type(total) is not int \
            or total < len(runs):
        raise PreflightError("workflow run history is unavailable")
    if len(runs) >= total:
        return runs

    collected = list(runs)
    for page_number in range(2, MAX_RUN_HISTORY_PAGES + 1):
        page_query = urlencode({
            "event": "workflow_dispatch",
            "created": f"{slot_start}..{slot_deadline}",
            "per_page": "100",
            "page": str(page_number),
        })
        status, data = request(
            "GET",
            f"/repos/{OWNER}/{REPOSITORY}/actions/workflows/{WORKFLOW_FILE}/runs?{page_query}",
            token,
        )
        page = data.get("workflow_runs") if isinstance(data, dict) else None
        if status != 200 or not isinstance(data, dict) \
                or data.get("total_count") != total or not isinstance(page, list):
            raise PreflightError("workflow run history is unavailable")
        collected.extend(page)
        if len(collected) >= total:
            break
    if len(collected) != total:
        raise PreflightError("workflow run history is incomplete")
    return collected


def log_event(event: str, **fields: object) -> None:
    record = {"event": event, "at_utc": utc_now().isoformat()}
    record.update(fields)
    print(json.dumps(record, sort_keys=True))


def dispatch(
    env: dict[str, str],
    *,
    now: datetime | None = None,
    request: Callable = github_request,
) -> dict[str, object]:
    """Mint one scoped token, check the slot once, and issue at most one dispatch."""
    try:
        values = validate_preconditions(env, now or utc_now())
    except PreflightError as exc:
        log_event("dispatch_blocked", reason=str(exc))
        return {"outcome": "BLOCKED"}

    try:
        app_jwt = create_app_jwt(
            values["app_id"], values["private_key"], now or utc_now(),
        )
        token_status, token_data = request(
            "POST",
            f"/app/installations/{values['installation_id']}/access_tokens",
            app_jwt,
            {
                "repository_ids": [REPOSITORY_ID],
                "permissions": {"actions": "write"},
            },
        )
        repositories = token_data.get("repositories") \
            if isinstance(token_data, dict) else None
        permissions = token_data.get("permissions") \
            if isinstance(token_data, dict) else None
        if token_status != 201 or not isinstance(token_data, dict) \
                or permissions != {"actions": "write", "metadata": "read"} \
                or not isinstance(repositories, list) or len(repositories) != 1 \
                or not isinstance(repositories[0], dict) \
                or repositories[0].get("id") != REPOSITORY_ID \
                or repositories[0].get("full_name", "").lower() != REPOSITORY_FULL_NAME:
            raise PreflightError("Installation token scope was not confirmed")
        token = token_data.get("token")
        if not isinstance(token, str) or not token:
            raise PreflightError("Installation token was absent")

        repository_status, repository = request(
            "GET", f"/repos/{OWNER}/{REPOSITORY}", token,
        )
        if repository_status != 200 or not isinstance(repository, dict) \
                or repository.get("id") != REPOSITORY_ID \
                or repository.get("full_name", "").lower() != REPOSITORY_FULL_NAME \
                or repository.get("default_branch") != DEFAULT_BRANCH:
            raise PreflightError("repository identity check failed")

        runs = _all_slot_runs(
            request, token, values["slot_start"], values["slot_deadline"],
        )
        if has_prior_slot_run(runs, values["slot_id"]):
            log_event(
                "dispatch_skipped",
                reason="slot_already_has_a_workflow_run",
                slot_id=values["slot_id"],
            )
            return {"outcome": "SKIP_PRIOR_SLOT", "slot_id": values["slot_id"]}

        try:
            status, response = request(
                "POST",
                f"/repos/{OWNER}/{REPOSITORY}/actions/workflows/"
                f"{WORKFLOW_FILE}/dispatches",
                token,
                {
                    "ref": DEFAULT_BRANCH,
                    "inputs": {
                        "mode": "autonomous",
                        "scheduler_slot": values["slot_id"],
                    },
                },
            )
        except Exception:
            log_event(
                "dispatch_unknown",
                slot_id=values["slot_id"],
                scheduled_at_utc=values["slot_start"],
            )
            return {"outcome": "UNKNOWN", "slot_id": values["slot_id"]}
        if status != 200 or not isinstance(response, dict) \
                or type(response.get("workflow_run_id")) is not int \
                or response["workflow_run_id"] <= 0:
            log_event(
                "dispatch_unknown",
                slot_id=values["slot_id"],
                scheduled_at_utc=values["slot_start"],
            )
            return {"outcome": "UNKNOWN", "slot_id": values["slot_id"]}

        run_id = response["workflow_run_id"]
        log_event(
            "dispatch_accepted",
            slot_id=values["slot_id"],
            scheduled_at_utc=values["slot_start"],
            dispatched_at_utc=(now or utc_now()).astimezone(timezone.utc).isoformat(),
            github_run_id=run_id,
        )
        return {
            "outcome": "ACCEPTED",
            "slot_id": values["slot_id"],
            "github_run_id": run_id,
        }
    except PreflightError:
        log_event("dispatch_blocked", code="DISPATCH_GUARD_FAILED", stage="dispatch_guard")
        return {'outcome': 'BLOCKED'}
    except (RuntimeError, KeyError, TypeError, ValueError) as exc:
        log_event(
            "dispatch_blocked",
            code="GITHUB_REQUEST_FAILED",
            stage="dispatch",
            http_status=getattr(exc, "code", None),
        )
        return {"outcome": "BLOCKED"}


def _diagnostic_failure(
    code: str, stage: str, http_status: int | None = None
) -> None:
    fields: dict[str, object] = {"code": code, "stage": stage}
    if http_status is not None:
        fields["http_status"] = http_status
    log_event("diagnostics_failed", **fields)
    raise PreflightError(code)


def _diagnostic_request(
    request: Callable,
    method: str,
    path: str,
    token: str,
    code: str,
    stage: str,
) -> tuple[int, dict]:
    try:
        return request(method, path, token)
    except Exception as exc:
        _diagnostic_failure(code, stage, getattr(exc, "code", None))


def _diagnostic_access_token(
    env: dict[str, str], request: Callable
) -> str:
    app_id = env.get("GITHUB_APP_ID", "")
    installation_id = env.get("GITHUB_INSTALLATION_ID", "")
    private_key = env.get("GITHUB_APP_PRIVATE_KEY", "").replace("\\n", "\n")
    if not APP_ID_RE.fullmatch(app_id):
        _diagnostic_failure("INVALID_APP_ID", "app_id")
    if not APP_ID_RE.fullmatch(installation_id):
        _diagnostic_failure("INVALID_INSTALLATION_ID", "installation_id")
    if not private_key:
        _diagnostic_failure("PRIVATE_KEY_MISSING", "private_key")
    try:
        app_jwt = create_app_jwt(app_id, private_key, utc_now())
    except Exception:
        _diagnostic_failure("JWT_SIGNING_FAILED", "jwt_signing")

    try:
        status, token_data = request(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            app_jwt,
            {
                "repository_ids": [REPOSITORY_ID],
                "permissions": {"actions": "read"},
            },
        )
    except Exception as exc:
        _diagnostic_failure(
            "INSTALLATION_TOKEN_REQUEST_FAILED",
            "installation_token",
            getattr(exc, "code", None),
        )
    if status != 201 or not isinstance(token_data, dict):
        _diagnostic_failure(
            "INSTALLATION_TOKEN_REQUEST_FAILED", "installation_token", status
        )
    token = token_data.get("token")
    repositories = token_data.get("repositories")
    repository = repositories[0] if isinstance(repositories, list) and len(repositories) == 1 else None
    repository_name = repository.get("full_name") if isinstance(repository, dict) else None
    if (
        not isinstance(token, str)
        or not token
        or not isinstance(repository, dict)
        or repository.get("id") != REPOSITORY_ID
        or not isinstance(repository_name, str)
        or repository_name.lower() != REPOSITORY_FULL_NAME
        or token_data.get("permissions") != {"actions": "read", "metadata": "read"}
    ):
        _diagnostic_failure("INSTALLATION_SCOPE_MISMATCH", "token_scope")
    return token


def _diagnostic_repository(request: Callable, token: str) -> None:
    status, repository = _diagnostic_request(
        request,
        "GET",
        f"/repos/{OWNER}/{REPOSITORY}",
        token,
        "REPOSITORY_IDENTITY_MISMATCH",
        "repository_identity",
    )
    if (
        status != 200
        or not isinstance(repository, dict)
        or repository.get("id") != REPOSITORY_ID
        or repository.get("full_name") != REPOSITORY_FULL_NAME
        or repository.get("default_branch") != DEFAULT_BRANCH
    ):
        _diagnostic_failure(
            "REPOSITORY_IDENTITY_MISMATCH", "repository_identity", status
        )


def _diagnostic_workflow_history(request: Callable, token: str) -> None:
    workflow_path = (
        f"/repos/{OWNER}/{REPOSITORY}/actions/workflows/{WORKFLOW_FILE}"
    )
    status, workflow = _diagnostic_request(
        request, "GET", workflow_path, token, "WORKFLOW_LOOKUP_FAILED", "workflow_lookup"
    )
    if (
        status != 200
        or not isinstance(workflow, dict)
        or workflow.get("path") != f".github/workflows/{WORKFLOW_FILE}"
    ):
        _diagnostic_failure("WORKFLOW_LOOKUP_FAILED", "workflow_lookup", status)

    status, history = _diagnostic_request(
        request,
        "GET",
        f"{workflow_path}/runs?per_page=1&page=1",
        token,
        "RUN_HISTORY_FETCH_FAILED",
        "run_history",
    )
    if (
        status != 200
        or not isinstance(history, dict)
        or type(history.get("total_count")) is not int
        or not isinstance(history.get("workflow_runs"), list)
    ):
        _diagnostic_failure("RUN_HISTORY_FETCH_FAILED", "run_history", status)


def diagnose(
    env: dict[str, str], *, request: Callable = github_request
) -> dict[str, object]:
    """Read-only authentication, repository, workflow, and history check."""
    token = _diagnostic_access_token(env, request)
    _diagnostic_repository(request, token)
    _diagnostic_workflow_history(request, token)
    log_event("diagnostics_passed", code="DIAGNOSTICS_PASSED", stage="complete")
    return {"code": "DIAGNOSTICS_PASSED", "stage": "complete"}


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    environment = os.environ if env is None else env
    if args == ["--diagnose"]:
        try:
            result = diagnose(environment)
        except PreflightError:
            return 1
        return 0 if result.get("code") == "DIAGNOSTICS_PASSED" else 1
    if args:
        log_event("dispatch_blocked", code="INVALID_ARGUMENTS", stage="cli")
        return 2
    result = dispatch(environment)
    return 0 if result["outcome"] in {"ACCEPTED", "SKIP_PRIOR_SLOT"} else 1


if __name__ == "__main__":
    sys.exit(main())
