"""Offline knowledge policy/domain fixtures; never read mutable live registries."""
import copy
import hashlib
from pathlib import Path

import compass
import generator
from knowledge_types import canonical, revision_digest


FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "knowledge-registry"


SOURCE_TEXT = (
    "Require signed requests and reject unauthenticated access in each workflow. "
    "Use least-privilege credentials and preserve the established approval boundary."
)
SOURCE_ID = "codex-harness"
TARGET = "codex"


def digest(value):
    return hashlib.sha256(value).hexdigest()


def text_digest(value):
    return digest(value.encode("utf-8"))


def make_candidate(
    *,
    candidate_id=None,
    kind="PRACTICE_ADD",
    target=TARGET,
    source_id=SOURCE_ID,
    source_text=SOURCE_TEXT,
    category="security",
    status="recommended",
    en="Require authenticated requests and preserve least privilege.",
    ja="認証済みリクエストを要求し、最小権限を維持する。",
    scope="Codex workflow security guidance.",
    proposed_extra=None,
    practice_id=None,
    expected_record_digest=None,
    dependencies=None,
    operation_kind="SEMANTIC",
):
    source_sha = text_digest(source_text)
    locator = {
        "unit": "unicode-codepoint",
        "start": 0,
        "end": len(source_text),
        "excerpt_sha256": text_digest(source_text),
    }
    proposed = {
        "category": category,
        "status": status,
        "en": en,
        "ja": ja,
        "scope": scope,
    }
    if practice_id is not None:
        proposed["practice_id"] = practice_id
    if proposed_extra:
        proposed.update(copy.deepcopy(proposed_extra))
    value = {
        "schema_version": 1,
        "candidate_id": candidate_id or text_digest(
            kind + "\0" + target + "\0" + source_id + "\0" + en
        ),
        "revision": 1,
        "type": kind,
        "operation_kind": operation_kind,
        "target": target,
        "source_id": source_id,
        "source_sha256": source_sha,
        "evidence": [{
            "source_id": source_id,
            "source_sha256": source_sha,
            "locator": locator,
        }],
        "proposed": proposed,
        "expected_record_digest": expected_record_digest,
        "dependencies": list(dependencies or []),
        "risk": "LOW",
        "state": "CURATED",
        "attempts": {
            "extraction": 1,
            "curation": 1,
            "recovery": 0,
            "revision": 0,
            "evidence": 0,
        },
        "provenance": {
            "origin": "synthetic",
            "source_snapshot": {
                "sha256": source_sha,
                "chunk": {"start": 0, "end": len(source_text)},
            },
            "registry_sha256": "1" * 64,
            "checked_at": "2026-12-04T00:00:00Z",
            "model_route": {"provider": "fixture", "model": "offline-test"},
            "parent_revision_digest": None,
        },
    }
    return value


def typed_candidate(*, extraction=0, curation=0, scope=None):
    """Typed PRACTICE_ADD candidate shared by the schema-v2 offline tests."""
    proposed = {"en": "Fixture guidance.", "ja": "検証用の指針。"}
    if scope is not None:
        proposed["scope"] = scope
    source_hash = "b" * 64
    return {
        "schema_version": 1,
        "candidate_id": "a" * 64,
        "revision": 1,
        "type": "PRACTICE_ADD",
        "operation_kind": "SEMANTIC",
        "target": "common",
        "source_id": "official-docs",
        "source_sha256": source_hash,
        "evidence": [{
            "source_id": "official-docs",
            "source_sha256": source_hash,
            "locator": {
                "unit": "unicode-codepoint",
                "start": 10,
                "end": 34,
                "excerpt_sha256": "c" * 64,
            },
        }],
        "proposed": proposed,
        "expected_record_digest": None,
        "dependencies": [],
        "risk": "LOW",
        "state": "VALIDATED",
        "attempts": {
            "extraction": extraction,
            "curation": curation,
            "recovery": 0,
            "revision": 0,
            "evidence": 0,
        },
        "provenance": {
            "origin": "synthetic",
            "source_snapshot": {"sha256": source_hash, "chunk": {"start": 0, "end": 64}},
            "registry_sha256": "d" * 64,
            "checked_at": "2026-12-04T00:00:00Z",
            "model_route": {"provider": "fixture", "model": "fixture-only"},
            "parent_revision_digest": None,
        },
    }


def _registry():
    source_rows, target_rows, practice_rows = compass.load_registry(FIXTURE_ROOT)
    sources = copy.deepcopy(source_rows)
    targets = copy.deepcopy(target_rows)
    practices = copy.deepcopy(practice_rows)
    generation = generator.load_generation(targets, practices, root=FIXTURE_ROOT)
    audit = compass.read_json(FIXTURE_ROOT / "registry/audit.json")
    return sources, targets, practices, generation, audit


def make_shared_context(**overrides):
    sources, targets, practices, generation, audit = _registry()
    context = {
        "registry_sha256": "1" * 64,
        "sources": sources,
        "targets": targets,
        "practices": practices,
        "generation": generation,
        "audit": audit,
        "selection_registry": compass.read_json(
            FIXTURE_ROOT / "registry/model-selection.json",
        ),
        "source_snapshots": {},
        "conflicts": [],
        "today_utc": "2026-12-04",
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
    }
    context.update(copy.deepcopy(overrides))
    return context


def make_context(candidate, *, complete=True, final_url=None):
    sources, targets, practices, generation, audit = _registry()
    source = sources[candidate["source_id"]]
    text = SOURCE_TEXT
    snapshot = {
        "sha256": text_digest(text),
        "normalized_content": text,
        "complete": complete,
        "final_url": source["url"] if final_url is None else final_url,
    }
    evidence = copy.deepcopy(candidate["evidence"])
    return {
        "registry_sha256": "1" * 64,
        "verified_evidence": evidence,
        "evidence_digest": digest(canonical(evidence)),
        "context_digest": "c" * 64,
        "policy_identity": "d" * 64,
        "master_sha": "e" * 40,
        "workflow_blob_sha": "f" * 40,
        "control_epoch": 7,
        "sources": sources,
        "targets": targets,
        "practices": practices,
        "generation": generation,
        "audit": audit,
        "selection_registry": compass.read_json(
            FIXTURE_ROOT / "registry/model-selection.json",
        ),
        "source_snapshots": {candidate["source_id"]: snapshot},
        "conflicts": [],
        "today_utc": "2026-12-04",
    }


def make_curator_result(candidate, context, *, verdict="ADOPT", risk="LOW"):
    state = "CURATED" if verdict == "ADOPT" and risk in {"LOW", "MODERATE"} \
        else "OWNER_REQUIRED"
    decision = {
        "schema_version": 1,
        "kind": "CURATOR",
        "repository": "yohi/agent-compass",
        "candidate_id": candidate["candidate_id"],
        "revision_digest": revision_digest(candidate),
        "evidence_digest": context["evidence_digest"],
        "context_digest": context["context_digest"],
        "policy_identity": context["policy_identity"],
        "verdict": verdict,
        "semantic_risk": risk,
        "risk_reason": "The verified claim is scoped to its cited evidence.",
        "reason": "The evidence supports the proposed scope.",
        "revision_or_null": None,
        "evidence_requests": [],
        "provider": "nvidia",
        "model": "moonshotai/kimi-k3.1-pro",
        "reservation_id": "2" * 64,
        "master_sha": context["master_sha"],
        "workflow_path": ".github/workflows/knowledge-pipeline.yml",
        "workflow_blob_sha": context["workflow_blob_sha"],
        "run_id": 101,
        "run_attempt": 1,
        "job_id": 102,
        "control_epoch": context["control_epoch"],
    }
    pointer = {
        "issue_number": 77,
        "comment_id": 103,
        "receipt_sha256": digest(canonical(decision)),
    }
    resolved = copy.deepcopy(candidate)
    resolved["state"] = state
    return {
        "state": state,
        "candidate": resolved,
        "authenticated": True,
        "decision": decision,
        "pointer": pointer,
    }


def record_digest(record):
    return digest(canonical(record))
