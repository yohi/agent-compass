# Task 10 Review Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve the four P1/P2 review findings with regression-tested, fail-closed recovery while keeping PR #26 offline-only.

**Architecture:** Bind each receipt to its named workflow step, resume batch PR creation only from an exact existing Git commit, and make Pages publication use a persisted dispatch intent with a pinned build date. The Pages workflow remains the existing workflow; a returned dispatch run ID is recorded when available, while an ambiguous request is never repeated merely because run listing is delayed.

**Tech Stack:** Python 3.11+ standard library; GitHub Actions YAML; GitHub REST API; `unittest`, Node tests, and `actionlint`. No runtime dependencies.

**Spec:** `docs/superpowers/specs/2026-12-06-task10-review-remediation-design.md` and `docs/superpowers/specs/2026-12-04-autonomous-knowledge-pipeline-design.md`.

## Global Constraints

- Preserve approved R0.1.2 and Tasks 1–9.
- Python >=3.11; Actions Python 3.12; no runtime dependencies.
- Keep the default control `stopped/manual`, epoch 1; Task 10 preparation is offline-only.
- Do not perform live inference, initialize state or receipts, migrate or activate, change live settings or secrets, manually dispatch, deploy Pages, or merge.
- Offline tests are not live acceptance evidence; AC-12 remains NOT_RUN until separately authorized and observed.
- Add no SDK, service, independent workflow, or new workflow file.
- Merge remains the Human Owner’s decision.

## Review Focus

1. Forged state or crashes around receipt/ref/dispatch effects must recover only from exact authenticated or Git-verified evidence. Pin with the new batch-ref and Pages-intent tests plus existing `test_forged_state_adopt` and `test_crash_after_successful_attestation_recovers_even_if_later_job_failed`.
2. Malformed semantic risk must not be confused with valid HIGH/INVALID/REJECT decisions. Retain `test_adopt_high_holds`, `test_adopt_invalid_rejects`, and the full `test_knowledge_policy.py` suite.
3. Empty discovery, expired evidence, outage, changed hashes, conflicts, and quota exhaustion must remain fail-closed and candidate-local. Retain the corresponding `test_knowledge_maintenance.py` suite, including `test_no_discovery_still_selects_expired_and_seven_day_due_sources`.
4. Concurrent refs, epoch changes, and writer overlap must not bypass fences. Retain `test_competing_commits_from_same_head_reject_second_without_force`, `test_state_ref_update_is_fenced_after_commit_creation`, and the workflow-lock tests.
5. UTC date boundaries, delayed Pages visibility, publication mismatch, stale receipts, and unsafe rendering must not create false publication proof. Add the date-boundary and repeated-`NOT_FOUND` tests; retain the exact-manifest, changelog-safety, and publication tests.

---

### Task 1: Bind Receipt Attestations to Workflow Steps

**Files:**
- Modify: `.github/workflows/knowledge-pipeline.yml`
- Test: `tests/test_knowledge_cutover.py`

**Interfaces:**
- Use the existing exact values `knowledge_state.MAINTENANCE_STEP` (`Maintain and attest evidence`) and `knowledge_state.DECISION_STEP` (`Curate and attest decision`).
- The environment variable `KNOWLEDGE_ATTESTATION_STEP` must match the step that emits the receipt.

- [x] **Step 1: Add a failing workflow-mapping test**

Add `test_pipeline_workflow_attestation_steps_bind_receipt_kind` to assert that the maintenance and curation step environment blocks set their corresponding exact step names.

- [x] **Step 2: Run the focused test and confirm it fails**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v`

Expected: the new test fails because both environment bindings are absent.

- [x] **Step 3: Add the two exact environment bindings**

Set `KNOWLEDGE_ATTESTATION_STEP` under the existing maintenance and curate step environments. Do not broaden permissions or change job gates.

- [x] **Step 4: Verify workflow mapping and syntax**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v`

Run: `actionlint .github/workflows/knowledge-pipeline.yml`

Expected: both commands exit successfully.

- [x] **Step 5: Commit this task**

Stage only `.github/workflows/knowledge-pipeline.yml` and `tests/test_knowledge_cutover.py`; commit as `fix: receipt attestationを正しいstepにbind`.

### Task 2: Resume Batch Creation from an Exact Existing Ref

**Files:**
- Modify: `knowledge_github.py:create_batch`
- Test: `tests/test_knowledge_github.py`

**Interfaces:**
- Keep `create_batch(batch_id, base, branch, files, expected_tree)` unchanged.
- An existing branch may be reused only when its commit has exactly the requested base as its sole parent and its tree equals the tree reconstructed from the normalized allowlisted files.
- A mismatched, moved, or malformed branch remains a hard error; never force-update or delete it.

- [x] **Step 1: Add the interrupted-ref regression tests**

Add `test_create_batch_reuses_exact_existing_ref_after_interruption` and `test_create_batch_rejects_unexpected_existing_ref`. The first supplies an existing branch commit with the exact expected tree and parent, then asserts the PR uses that commit without creating a second commit or ref. The second changes the parent or tree and asserts no PR is created.

- [x] **Step 2: Run the focused tests and confirm they fail**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_github.py' -v`

Expected: the exact existing-ref case fails at the current `github_batch_branch_exists` guard.

- [x] **Step 3: Verify and reuse the existing commit**

In `create_batch`, reconstruct the expected tree before handling the existing ref. For an existing ref, read back and validate its commit identity, sole parent, and exact tree; reuse its commit SHA for ordinary PR creation only after all checks pass. Preserve the current create-commit/create-ref path when the ref is absent.

- [x] **Step 4: Run the complete adapter test module**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_github.py' -v`

Expected: all adapter tests pass, including both interrupted-ref cases.

- [x] **Step 5: Commit this task**

Stage only `knowledge_github.py` and `tests/test_knowledge_github.py`; commit as `fix: exact batch refからPR作成を再開`.

### Task 3: Pin the UTC Date for Reproducible Pages Builds

**Files:**
- Modify: `build_site.py` CLI
- Modify: `.github/workflows/pages.yml`
- Test: `tests/test_site.py`
- Test: `tests/test_knowledge_cutover.py`

**Interfaces:**
- Add optional CLI argument `--today-utc YYYY-MM-DD` and forward it to the existing `build(output, today_utc=...)`.
- Add an optional string `workflow_dispatch` input named `build_date`. When supplied, the Pages build passes it through `--today-utc`; when omitted or triggered by `push`, retain the current UTC build-time behavior.
- The GitHub adapter will supply the pinned date for recovery dispatches in Task 4.

- [x] **Step 1: Add a synthetic date-boundary CLI build test**

The checked-in model-selection data is intentionally unverified, so its public snapshot does not currently vary at the expiry boundary. Add `test_site_build_cli_honors_pinned_utc_date` to run the actual CLI with both `2027-02-27` and `2027-02-28`, and add `test_site_build_pinned_date_changes_synthetic_expiry_manifest` using a small valid active-evidence fixture through `build()`. Confirm the CLI accepts both dates and the synthetic boundary changes the evidence, snapshot digest, and manifest entry.

- [x] **Step 2: Run the focused test and confirm it fails**

Run: `python3 -m unittest discover -s tests -p 'test_site.py' -v`

Expected: the CLI invocation fails because `--today-utc` is not yet supported.

- [x] **Step 3: Add and validate the CLI date option**

Extract a `main(argv=None)` CLI entry point, add `--today-utc`, and pass it to `build()`. Keep date validation on the existing model-selection date path.

- [x] **Step 4: Add a failing workflow-mapping test**

Add `test_pages_workflow_routes_optional_build_date_to_site_builder` to `tests/test_knowledge_cutover.py`; assert the input is optional and the build step passes its environment value to `--today-utc`.

- [x] **Step 5: Run the focused workflow test and confirm it fails**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v`

Expected: the new test fails because the Pages workflow does not yet accept or pass a build date.

- [x] **Step 6: Add the optional Pages dispatch input and build routing**

Declare optional string input `build_date` on the existing Pages `workflow_dispatch`. Pass the input through an environment variable—not shell interpolation—and use it as `--today-utc` only when non-empty. Keep the existing `push` build behavior and do not add a workflow.

- [x] **Step 7: Verify site and workflow behavior**

Run: `python3 -m unittest discover -s tests -p 'test_site.py' -v`

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v`

Run: `actionlint .github/workflows/pages.yml`

Expected: all commands exit successfully.

- [x] **Step 8: Commit this task**

Stage only `build_site.py`, `.github/workflows/pages.yml`, `tests/test_site.py`, and `tests/test_knowledge_cutover.py`; commit as `fix: Pages buildでUTC日付を固定可能にする`.

### Task 4: Persist and Reconcile Pages Dispatch Intents

**Files:**
- Modify: `knowledge_state.py:validate_state` batch validation
- Modify: `knowledge_pipeline.py:resume`
- Modify: `knowledge_github.py:publication_build_date`, `expected_publication_manifest`, `publication_dispatch_attempt`, `dispatch_pages`, `verify_publication`, `_pages_dispatch_run_status`, and `_pages_run_status`
- Test: `tests/test_knowledge_state.py`
- Test: `tests/test_knowledge_pipeline.py`
- Test: `tests/test_knowledge_github.py`

**Interfaces:**
- Add an optional `publication_dispatch` object to a `MERGED` batch row with exactly these fields: `merge_sha` (40-character Git SHA), `manifest_sha256` (64-character SHA-256), `build_date` (valid UTC `YYYY-MM-DD`), `attempt` (positive integer), and `run_id` (positive integer or `null`). Add optional `published_build_date` to completed rows and retain it with `publication_manifest_sha256`.
- Add `publication_build_date(batch_id, merge_sha) -> str`. Use the matching persisted intent date, otherwise the published row's `published_build_date` when present, otherwise the selected Pages run’s `created_at` UTC date, otherwise the current UTC date when no run exists.
- Extend `expected_publication_manifest(batch_id, merge_sha, build_date=None) -> str` to build/cache against the supplied pinned date.
- `resume()` persists a new or terminal-retry intent through `_FencedStore` before calling `dispatch_pages`. A matching intent plus `NOT_FOUND` returns `PUBLICATION_PENDING` without another dispatch. A matching visible terminal failure/outdated run may advance `attempt`, clear the old `run_id`, and dispatch again. Verified publication clears the pending intent, records `published_build_date` with the manifest digest, and preserves deterministic read-only reconciliation.
- `dispatch_pages(batch_id)` sends `inputs.build_date` from the persisted intent and returns `{"workflow_run_id": positive_int}` when supplied, `True` for an accepted no-body response or reconciled run, or `False` when it cannot proceed. Only `resume()` persists the validated run ID through `_FencedStore`; the adapter never writes state. If the response is lost or has no body, preserve the intent and reconcile the `workflow_dispatch` run list. With no run ID, `attempt` is the ordinal count of matching dispatch runs, not GitHub's per-run `run_attempt`: fewer runs means pending, more means mismatch, and exactly that count selects the latest matching run. This assumes no indistinguishable external dispatch; an ambiguous origin requires a hold and manual reconciliation. When a persisted run ID exists, verify it directly and retain all existing workflow, repository, branch, SHA, attempt, and job checks.

- [x] **Step 1: Add state-marker and published-date validation tests**

Add tests for accepting a valid optional `publication_dispatch` marker and rejecting wrong merge-SHA, digest, date, attempt, run-ID, and unknown-field shapes. Add coverage that optional `published_build_date` accepts valid UTC dates and rejects invalid dates while old published rows without it remain readable.

- [x] **Step 2: Run the focused state tests and confirm they fail**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_state.py' -v`

Expected: malformed markers currently pass generic batch-record validation.

- [x] **Step 3: Validate the optional marker in `knowledge_state.py`**

Validate exact keys and types when the marker exists; leave pre-existing batch rows without either new field valid. Validate `published_build_date` when present. Run the state test module and confirm all tests pass.

- [x] **Step 4: Add the repeated-visibility regression**

Add `test_repeated_pages_not_found_does_not_dispatch_again` to `tests/test_knowledge_pipeline.py`. Use the real `resume()` orchestration and a persisted in-memory state store; have run verification return `NOT_FOUND` across multiple resumes, then expose the exact successful run. Assert the dispatch callback observes the already-persisted intent, one dispatch total, `PUBLICATION_PENDING` while invisible, and `PUBLISHED` after exact verification. Also add `test_visible_terminal_pages_failure_allows_one_new_attempt` to prove retries are allowed only after a matching run is visible and terminal.

- [x] **Step 5: Run the focused pipeline test and confirm it fails**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`

Expected: the second `NOT_FOUND` resume dispatches again under the current orchestration.

- [x] **Step 6: Persist the fenced intent in `resume()`**

Derive the pinned date and expected manifest, then write the exact intent through `_FencedStore` before dispatch. Persist a returned run ID through the same fenced owner. If the matching intent already exists and verification is still `NOT_FOUND`, return pending without invoking the dispatch effect. Allow a new attempt only after the previous exact run is visible and terminal; when publishing state is committed, clear the marker and record `published_build_date`.

- [x] **Step 7: Add adapter tests for date, response ID, and direct run reconciliation**

Add tests asserting the dispatch request contains `inputs.build_date`, a valid returned `workflow_run_id` is persisted, that run ID is directly queried and identity-checked, an ambiguous/lost response does not clear the persisted intent or enable a second POST, and a run created on the following UTC day still builds the manifest using the persisted date. Add a published-row regression proving later read-only verification uses `published_build_date`, not the Pages run’s `created_at`.

Run `python3 -m unittest discover -s tests -p 'test_knowledge_github.py' -v` before Step 8; expect the new adapter tests to fail for the missing behavior, not for fixture errors. Run the pipeline suite after Step 6 when its adapter dependencies are isolated, otherwise run it after Step 8.

- [x] **Step 8: Implement adapter dispatch and reconciliation**

Use the persisted intent date for the expected manifest. Pass it to the existing Pages workflow; return only a valid documented run ID or the existing no-body response shape to `resume()`. On run-ID lookup 404, return pending and do not dispatch again. `resume()` records `PUBLISHED` and moves the intent date to `published_build_date` alongside the manifest digest; use that stored date for later read-only verification even if the run’s `created_at` date differs. Keep all existing exact-run and endpoint verification requirements.

- [x] **Step 9: Run focused suites**

Run:

```bash
python3 -m unittest discover -s tests -p 'test_knowledge_state.py' -v
python3 -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v
python3 -m unittest discover -s tests -p 'test_knowledge_github.py' -v
```

Expected: all tests pass, including the repeated-`NOT_FOUND`, lost-response, exact-manifest, and control-fence cases.

- [x] **Step 10: Commit this task**

Stage only `knowledge_state.py`, `knowledge_pipeline.py`, `knowledge_github.py`, and their three test modules; commit as `fix: Pages dispatchを重複なく再開`.

### Final Verification and PR Update

- [x] Run `python3 compass.py validate`.
- [x] Run `python3 compass.py render --check`.
- [x] Run `python3 -m unittest discover -s tests -v`.
- [x] Run `node --check web/app.js` and `node --check web/changelog.js`.
- [x] Run `node --test tests/*.cjs`.
- [x] Run `actionlint .github/workflows/knowledge-pipeline.yml .github/workflows/pages.yml`.
- [x] Run `site_parent=$(mktemp -d /tmp/opencode/agent-compass-site.XXXXXX)` followed by `python3 build_site.py --output "$site_parent/site"`. Expect exit 0 and `$site_parent/site/api/v1/manifest.json`; strict history is the default (do not pass `--allow-incomplete-history`). The temporary directory may be retained for inspection.
- [x] Run `python3 -m py_compile knowledge_github.py knowledge_pipeline.py knowledge_state.py build_site.py` and `git diff --check`.
- [x] Review the complete branch diff against both specs, address any Critical/Important findings with TDD, and rerun the affected tests.
- [x] Update `.superpowers/sdd/2026-12-06-task10-review-remediation/progress.md` with task commits, verification commands/results, review decisions, and PR update; it is a local ignored ledger, not a deliverable to commit. Commit only intended files, push the existing branch, and update PR #26. Stop before merge and all live acceptance actions.
