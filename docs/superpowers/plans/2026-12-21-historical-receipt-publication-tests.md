# Historical Receipt and Publication Tests Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Correct the epoch-2 historical curator receipt authentication defect and make the two historical publication tests independent of wall-clock expiry.

**Architecture:** Reconstruct curator receipt issuer authority from the committed historical control, policy, and workflow binding, then use it only to authenticate the historical receipt. Keep current candidate and adoption checks intact. For publication tests, pin the verifier clock in tests and retain coverage for expired evidence.

**Tech Stack:** Python 3, `unittest`, existing `knowledge_state.py`, `knowledge_github.py`, and test fixtures.

**Spec:** `docs/superpowers/specs/2026-12-21-historical-receipt-and-publication-test-design.md`

## Global Constraints

- Do not grant an old receipt current adoption authority or relax receipt authentication.
- Genuine conflicts, missing evidence, and unauthenticated receipts remain on HOLD.
- Do not change Batch identity, Trusted CI, canonical merge, CAS, control fence, quota, free-provider restrictions, or runtime budget.
- Do not modify production expiry logic or PR #74 publication evidence.
- Do not retire or regenerate a batch, change production state/configuration, dispatch workflows, or call providers.
- No commit, push, PR/Issue operation, or merge.

## F-080-01: Evidence and operational boundary

Task 1's `test_epoch2_historical_curator_receipt_authenticates_without_replay`
uses the pre-fix `master` identity `c534cab79400a36f5d40043897629ad688ec7c83`
and synthetic receipts. Its proof is limited to strict historical issuer
authentication, `STALE_AUTHENTICATED` classification, and no replay; it is not
an operational retry of PR #78 and provides no production-success evidence.
At assessment time PR #78 is open with that base SHA. Merging this correction
advances `master` and changes the blob-derived policy identity because
`knowledge_state.py` is one of the policy blobs (`knowledge_github.py` policy
identity construction). Existing Batch base and policy identity checks remain
in force (`knowledge_pipeline.py`); consequently an ordinary run against the
existing PR #78 is expected to HOLD on the stale base and policy identity.
Preserve that HOLD as expected safe behavior, not as a failure of Task 1.

Any operational disposition of PR #78, and any follow-up work, require
separate Human Owner approval. This plan authorizes no production run,
rebase, dispatch, state/control/quota change, or other operational action.

## Review Focus

- Historical control binding is missing, malformed, or names a non-pipeline issuer: recovery must fail closed; test the unavailable/invalid binding cases in Task 1.
- Receipt epoch, workflow, or policy differs from committed history: authentication must fail; test each mismatch in Task 1.
- Current candidate revision or evidence differs from the authenticated receipt: it must not become adoptable; retain or add the relevant negative assertion in Task 1.
- More than one authenticated receipt or an invalid matching proof exists: preserve the existing duplicate/conflict HOLD behavior; cover this in Task 1.
- Publication artifact is at or beyond expiry: verification must reject it even with a pinned test clock; cover this in Task 2.

---

### Task 1: Authenticate historical curator receipts with historical issuer authority

**Files:**
- Modify: `knowledge_state.py` (`_authenticate_historical_curator`)
- Test: `tests/test_knowledge_pipeline.py`
- Test: `tests/test_knowledge_curator.py`

**Interfaces:**
- Consume: `endpoint.committed_maintenance_issuer_binding(master_sha)`, returning the exact historical binding already used by `_historical_maintenance_issuer`.
- Produce: `_authenticate_historical_curator(...)` returns an authenticated historical receipt only when receipt identity, reservation, candidate revision/evidence, and committed historical issuer binding all match. Its result must not itself authorize adoption.

- [x] **Step 1: Add a failing two-receipt epoch-2-to-epoch-4 regression test**

Add a `KnowledgePipelineTests` case with two independently attested receipts for the same candidate revision and evidence: one under epoch 2 and one under epoch 4, each linked to its own consumed reservation. Advance current authority/context to epoch 4 and recover both using their persisted reservation rows. Assert the epoch-4 receipt is `AUTHENTICATED`; assert the epoch-2 receipt is currently `UNAUTHENTICATED` before the fix and becomes `STALE_AUTHENTICATED` after the fix. Assert neither recovery changes the receipt epoch, invokes a provider, nor creates a reservation. This models the two authenticated receipt paths reported for PR #78 without granting the old receipt current adoption authority.

- [x] **Step 2: Run the focused test and verify the expected failure**

Run: `PYTHONPATH=tests python3 -m unittest -v test_knowledge_pipeline.KnowledgePipelineTests.test_epoch2_historical_curator_receipt_authenticates_without_replay`

Expected before implementation: the current receipt authenticates, but the historical receipt is `UNAUTHENTICATED` under the epoch-4 authority.

- [x] **Step 3: Rebuild only historical issuer authority in `knowledge_state.py`**

Use the committed historical issuer binding for the receipt’s `master_sha`. Require its control epoch, workflow blob, and policy identity to match the receipt; require the same pipeline writer/mode constraints already applied to historical maintenance. Construct the verifier authority with the historical epoch and issuer fields, then authenticate through the existing strict receipt verifier. Preserve current candidate/evidence compatibility checks and do not pass historical authority to any adoption decision or batch operation. A valid old receipt must be reported as `STALE_AUTHENTICATED`, not current `AUTHENTICATED`.

- [x] **Step 4: Add fail-closed historical binding and conflict assertions**

Extend the regression coverage to assert unavailable history, malformed binding, wrong epoch/workflow/policy, wrong candidate revision/evidence, and duplicate or unauthenticated matching proof do not produce an adoptable authenticated result. Ensure invalid history remains unavailable/HOLD and no receipt is silently excluded.

Add a `KnowledgeCuratorTests` case exercising the caller with an epoch-2 receipt under epoch-4 current context. Assert it is settled only as historical accounting evidence (`RECOVERABLE`, no `decision`, no additional inference), and that the reservation is already `CONSUMED`.

- [x] **Step 5: Run Task 1 focused tests**

Run: `PYTHONPATH=tests python3 -m unittest -v test_knowledge_pipeline test_knowledge_curator`

Expected: PASS, with positive historical authentication, caller settlement without adoption, and all fail-closed subcases.

### Task 2: Make historical publication test time deterministic

**Files:**
- Modify: `tests/test_knowledge_github.py`
- Do not modify: `knowledge_github.py` production expiry validation or any PR #74 evidence.

**Interfaces:**
- Consume: the existing historical artifact fixture and the verifier’s `datetime.now(timezone.utc)` lookup.
- Produce: both existing historical publication tests run with a pinned UTC clock and retain their expired-evidence rejection assertions.

- [x] **Step 1: Pin UTC time in both historical publication tests**

In `test_assisted_historical_publication_requires_exact_verified_artifact` and `test_historical_owner_manual_publication_checks_numeric_owner_identity`, patch the test module’s `knowledge_github.datetime` with a wrapped datetime implementation whose `now(timezone.utc)` is fixed to `2026-12-20T13:11:13Z`, one second before the fixture expiry. Keep `fromisoformat` and other datetime parsing delegated to the real datetime class.

- [x] **Step 2: Run both tests to verify the fixture-time correction**

Run: `PYTHONPATH=tests python3 -m unittest -v test_knowledge_github.GitHubPipelineEndpointTests.test_assisted_historical_publication_requires_exact_verified_artifact test_knowledge_github.GitHubPipelineEndpointTests.test_historical_owner_manual_publication_checks_numeric_owner_identity`

Expected: PASS for valid historical publication evidence; the assisted test’s explicit `artifact["expired"] = True` case must still raise `github_publication_evidence_expired`.

- [x] **Step 3: Verify expiry boundary behavior remains strict**

Add or adjust a test-only clock assertion at exactly `2026-12-20T13:11:14Z` and confirm the verifier rejects the artifact with `github_publication_evidence_expired`. Do not alter production expiry logic or refresh the fixed PR #74 evidence.

- [x] **Step 4: Run both publication tests again**

Run the command from Step 2.

Expected: PASS, including the explicit expired-evidence case and exact-expiry boundary.

### Final verification

- [x] Run the full unittest suite: `PYTHONPATH=tests python3 -m unittest discover -s tests -v`
- [x] Run registry validation: `python3 compass.py validate`
- [x] Run generated registry check: `python3 compass.py render --check`
- [x] Run whitespace validation: `git diff --check`
- [x] Inspect the final diff and confirm only the scoped source, test, design, and plan files changed; no external operation or production-state/configuration change occurred.
