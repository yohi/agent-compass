# PR #18 Remaining Findings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (or superpowers:subagent-driven-development) to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the ten PR #18 findings previously assessed as partial, unresolved, or not adopted, with regression coverage for recovery gaps and explicit contracts for evidence authority and attempt identity.

**Architecture:** Product changes stay at existing boundaries: read-only publication reconciliation in `knowledge_pipeline.resume`, and attempt-specific upstream verification in `auto_adoption.verify_upstream_advisory`. The remaining tasks are test strengthening or documentation of contracts the code already enforces. Every behavior change gets a RED→GREEN test; characterization tests must pass against current code and are labeled as such.

**Tech Stack:** Python >=3.11 standard library, `unittest`, Node built-in test runner, static docs.

**Spec:** `docs/superpowers/specs/2026-12-06-pr18-remaining-findings-design.md`

## Global Constraints

- Keep `registry/knowledge-control.json` at `stopped/manual`, epoch 1; do not activate writers, initialize state, call an inference provider, create live receipts, merge, deploy, or change repository settings or Actions variables.
- Add no dependencies; do not broaden trust roots or change the public v1 schema.
- Do not push or force-push; delivery stays local unless the owner separately requests it.
- Do not add a cross-runner lock for curator requests; rely on the existing in-process send lock and the shared non-canceling writer concurrency group.
- Preserve exact receipt run/attempt/job binding everywhere else; only `auto_adoption.verify_upstream_advisory` may treat an omitted optional `run_attempt` field as acceptable when the endpoint path pins the attempt.
- All tests are offline; GitHub/provider interactions use fixtures.

## Review Focus

- An expired receipt-log recovery must apply source and dependent evidence as one atomic authenticated cohort and never emit an evidence-only refresh — Task 1.
- A failed locator-free fetch must record today's failed-attempt stamp while materialization preserves the last-good content hash, inspection dates, and expiry — Task 2.
- A merge published before its `PUBLISHED` state persisted, followed by a master advance, must reconcile read-only against the exact expected manifest and never redispatch the old merge — Task 3.
- Omitted optional `run_attempt` fields must not stall verified adoption, while any present attempt mismatch or unexpected change stays rejected — Task 4.
- A receipt-digest or policy-identity rejection must hold even when the pointer digest is self-consistent — Task 5.

---

## File map

- `knowledge_pipeline.py`, `tests/test_knowledge_pipeline.py`: read-only reconciliation when publication succeeded but the marker was not persisted before master advanced.
- `auto_adoption.py`, `tests/test_auto_adoption.py`: attempt-specific endpoints, optional omitted fields, present-mismatch rejection.
- `tests/test_knowledge_maintenance.py`: expired receipt-log cohort application and locator-free failure record coverage.
- `tests/test_knowledge_pipeline.py`, `tests/test_knowledge_cutover.py`: isolated digest/policy mismatch and exact upstream event→environment mapping.
- `tests/test_knowledge_registration.py`: evidence-authority pin test.
- `docs/MODEL_SELECTION.md`, `docs/KNOWLEDGE_PIPELINE.md`: state the evidence-excerpt authority and the cross-run spacing boundary.

## Task 1: Expired receipt-log recovery through full cohort materialization

**Files:**
- Modify: `knowledge_domains.py` (only if a characterization test exposes a defect)
- Test: `tests/test_knowledge_maintenance.py`

**Interfaces:**
- Consumes: `knowledge_domains.observe_source(source, fetch_result, context, today) -> entries`; `knowledge_domains.maintenance_receipt(candidate, observation, context, authority) -> receipt`; `knowledge_domains.refresh_cohort(source, evidence, observation, context) -> files`; the expired-log context keys `receipt_log_status`, `source_decision_pointers`, `canonical_admissions` already used by `test_expired_receipt_log_is_reusable_only_with_canonical_merge_proof`.
- Produces: an end-to-end application test proving the `MERGED`-proof path updates `inspected`/`expires`/`reviewed` together via `refresh_cohort`, and the prepared/missing-proof path is fail-closed at the application layer.

- [x] **Step 1: Write the application-level characterization test.** Mirror the fixture of `test_expired_source_refreshes_atomically_or_holds_incomplete_cohort` (selection registry rows patched to `ACTIVE` with `content_sha256: CONTENT_SHA`), extend `context_for(source, evidence)` with `receipt_log_status: "EXPIRED"`, emptied `source_decision_pointers`, and canonical `MERGED` admissions for both `MS-001` and the source id (status `MERGED`, `ancestor: True`, valid digests, and the context's `policy_identity`). Run `observe_source` and require exactly one ordered component (`SOURCE_UPDATE REFRESH` with a dependent `SELECTION_EVIDENCE_UPDATE REFRESH` whose `dependencies` point at the source candidate). Build `maintenance_receipt` for both candidates, wrap each with `authenticated_maintenance_result`, and call `refresh_cohort`. Assert `inspected == TODAY`, `expires == (TODAY + 90 days).isoformat()`, `reviewed == TODAY`, and `source_sha256` unchanged. Name it `test_expired_log_canonical_merge_proof_applies_cohort_via_refresh_cohort`.
- [x] **Step 2: Write the fail-closed application tests.** In the same test method or siblings, with the prepared-proof variant (evidence admission `PREPARED`, source admission missing), assert `refresh_cohort` raises `ValueError` (`selection_maintenance_missing`), and with only the source-refresh entry supplied, it raises `selection_cohort_evidence_incomplete`. Name `test_expired_log_unproved_or_partial_proof_never_materializes_evidence_only_refresh`.
- [x] **Step 3: Run the focused module to verify the expected result.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_maintenance.py' -v`

Expected: the new tests PASS against current code (characterization). If any assertion fails, the failure is a product defect: use systematic-debugging, fix `knowledge_domains.py` with a RED→GREEN cycle, and record the ruling in the ledger.

- [x] **Step 4: Commit.**

```bash
git add tests/test_knowledge_maintenance.py
git commit -m "test: 期限切れreceiptログの回復をコホート適用まで検証"
```

## Task 2: Locator-free failure records the failed-attempt stamp

**Files:**
- Modify: `knowledge_domains.py` (only if a characterization test exposes a defect)
- Test: `tests/test_knowledge_maintenance.py`

**Interfaces:**
- Consumes: `observe_source` with `fetched("UNAVAILABLE", source, None, error="timeout")` and an emptied `source_decision_pointers`; `refresh_cohort` as in `test_locator_free_suppression_materialization_preserves_last_good_source_fields`.
- Produces: an observation test pinning that the protective suppression proposes `last_attempt_at` for today and `last_error` for the failure, and that materialization preserves `content_sha256`, `inspected`, and `expires` while advancing nothing else.

- [ ] **Step 1: Write the failing (or characterization) test.** Name `test_no_locator_failure_records_attempt_stamp_and_preserves_last_good_fields`. Use `source_row()` with explicit older `inspected`/`expires` (e.g. `2026-11-01` / `2027-01-30`), observe the `UNAVAILABLE` fetch, find the `SOURCE_UPDATE` supply-candidate, and assert `last_attempt_at == TODAY + "T00:00:00Z"`, `last_error == "timeout"`, and that `content_sha256`, `inspected`, and `expires` are absent from `proposed`. Then materialize through `refresh_cohort` exactly as `test_locator_free_surpression_materialization_preserves_last_good_source_fields` does and assert the preserved fields equal the originals.
- [ ] **Step 2: Run the focused module to verify the expected result.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_maintenance.py' -v`

Expected: PASS against current code (the assertion adds the missing attempt-stamp pin); any failure is a product defect to fix via RED→GREEN and to ledger.

- [ ] **Step 3: Commit.**

```bash
git add tests/test_knowledge_maintenance.py
git commit -m "test: locatorなし取得失敗の試行時刻とlast-good保持を検証"
```

## Task 3: Read-only publication reconciliation when the marker was lost

**Files:**
- Modify: `knowledge_pipeline.py` (`_verify_published_read_only` and `resume`)
- Test: `tests/test_knowledge_pipeline.py`

**Interfaces:**
- Consumes: `expected_publication_manifest(batch_id, merge_sha)` and `verify_publication(batch_id)` from the fixture endpoint; `canonical_merge(batch_id)` returning `status == "MERGED"` with `ancestor true`.
- Produces: `_verify_published_read_only` accepts a row whose `publication_manifest_sha256` is absent (if present it must equal the expected manifest) and returns `{"status": "PUBLISHED", "read_only": True}` only when the observed manifest matches the expected manifest derived from the exact verified merge SHA; `resume` falls back to this read-only check when the only mismatch is that live control's `master_sha` has advanced beyond the canonical merge SHA, without writing state or dispatching.

- [ ] **Step 1: Rewrite the unmarked-publication test to the new contract.** Rename `test_unmarked_publication_holds_after_master_advances_without_redispatch` to `test_unmarked_published_manifest_reconciles_read_only_after_master_advances`. Keep the setup (rewind `status` to `"MERGED"`, `pop("publication_manifest_sha256")`, persist, advance `current_master`/`control["commit_sha"]` to `"d" * 40`, zero the counters). Assert `resume` returns `status == "PUBLISHED"`, `read_only is True`, `manifest_sha256 == endpoint.verified_manifest`, `merge_calls == 0`, `dispatch_calls == 0`, and the persisted row is still `"MERGED"` without a `publication_manifest_sha256` (no state write against advanced master). Then set `endpoint.observed_manifest = "0" * 64` → `resume` returns `PUBLICATION_PENDING` with `dispatch_calls == 0`; and `endpoint.canonical_merge_result = {"status": "RACE"}` → `ALERT`/`master_advanced_race` with `dispatch_calls == 0`.
- [ ] **Step 2: Run the focused module to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`

Expected: the rewritten test FAILS with `HOLD merge_master_identity_mismatch` against current code; the marked-path test `test_published_batch_reconciles_read_only_after_master_advances` still passes.

- [ ] **Step 3: Implement the minimal reconciliation change.** In `_verify_published_read_only`, treat the stored manifest field as optional: keep the exact-match requirement when present, proceed to `verify(batch_id)` when absent, and return `PUBLICATION_PENDING` on mismatch/unavailable proof (marker-present mismatch stays `HOLD`) — never write state. In `resume`'s canonical-`MERGED` branch, when every identity condition (`merge_sha` shape, `batch_id`, `base`, `ancestor`) holds and `runtime.get("master_sha") in {base, merge_sha}` but `control.get("master_sha") != merge_sha`, return `_verify_published_read_only(endpoint, batch_id, current, canonical_merge)` instead of `HOLD merge_master_identity_mismatch`. Do not relax the exact-attempt checks or any other `HOLD` reason.
- [ ] **Step 4: Run the focused module to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`

Expected: all pipeline tests pass including `test_exact_manifest_mismatch_never_marks_batch_published` and the marked-path read-only test.

- [ ] **Step 5: Commit.**

```bash
git add knowledge_pipeline.py tests/test_knowledge_pipeline.py
git commit -m "fix: master進行後も公開済みマージをmanifest一致でread-only照合"
```

## Task 4: Attempt-specific upstream verification tolerates omitted optional fields

**Files:**
- Modify: `auto_adoption.py` (`verify_upstream_advisory`)
- Test: `tests/test_auto_adoption.py`

**Interfaces:**
- Consumes: GitHub REST attempt-specific paths `actions/runs/{run_id}/attempts/{attempt}` and `actions/runs/{run_id}/attempts/{attempt}/jobs`; `_upstream_number` env parsing stays strict.
- Produces: run and job objects whose optional `run_attempt` field is absent pass verification (the endpoint path pins the attempt), while any present-but-mismatched value remains a hard `ValueError("upstream_run_identity"/"upstream_evaluator_job")`.

- [ ] **Step 1: Update the happy-path test and add the omission test.** In `test_workflow_run_verifies_exact_advisory_run_attempt_and_evaluator_job`, expect the run fetch URL `f"{self.endpoint}/actions/runs/900/attempts/2"` second in the call order. Add `test_workflow_run_accepts_omitted_optional_run_attempt_fields` with the same fixture where `run.pop("run_attempt")` and `jobs["jobs"][0].pop("run_attempt")`; assert `a.run(...) == 0` and the attempt-specific URLs are called.
- [ ] **Step 2: Run the focused module to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_auto_adoption.py' -v`

Expected: the omission test FAILS (`upstream_evaluator_job`/`upstream_run_identity` because the field is required today) and the happy-path test FAILS on the unexpected run URL.

- [ ] **Step 3: Implement the smallest verification change.** Fetch the run from `f"{endpoint}/actions/runs/{run_id}/attempts/{attempt}"`; accept a missing `run_attempt` on the run object (present value must still equal `attempt`); for the evaluator job keep every equality requirement except `run_attempt`, which must equal `attempt` only when the field is not `None`/absent. Keep `workflow_id`, `event`, actors, repository, conclusion, and step checks strict.
- [ ] **Step 4: Run the focused module to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_auto_adoption.py' -v`

Expected: all auto-adoption tests pass, including the mismatch rejection cases (`run_attempt` mutated to `1` still raises).

- [ ] **Step 5: Commit.**

```bash
git add auto_adoption.py tests/test_auto_adoption.py
git commit -m "fix: 試行指定endpointでrun_attempt省略の検証を許容し不一致は拒否"
```

## Task 5: Isolated receipt-digest and policy-identity rejection tests

**Files:**
- Test: `tests/test_knowledge_pipeline.py`

**Interfaces:**
- Consumes: `make_curator_result`, `make_context`, `make_candidate`, the `knowledge_state.authenticate_receipt` fixture patch, and the imports of `hashlib`/`canonical` already present in this test module.
- Produces: two single-condition tests that vary exactly one input from a valid result.

- [ ] **Step 1: Write the isolated mismatch tests.** `test_receipt_digest_mismatch_alone_holds_the_candidate`: run the untouched valid result for the ready control, then rerun with `pointer["receipt_sha256"]` replaced by another full SHA-256 hex value; assert ready vs `held_candidate_ids` and empty persisted batches for the mismatch. `test_policy_identity_mismatch_holds_even_with_self_consistent_pointer`: set `decision["policy_identity"]` to an unrelated 64-hex value AND recompute `pointer["receipt_sha256"] = sha256(canonical(decision))`, then assert held and no batches; a matching-identity recomputation control stays ready.
- [ ] **Step 2: Run the focused module to verify the expected result.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`

Expected: the new tests PASS (characterization); a failure would mean the rejection triggers only via the stale digest, which is a product defect to fix via RED→GREEN and to ledger.

- [ ] **Step 3: Commit.**

```bash
git add tests/test_knowledge_pipeline.py
git commit -m "test: receipt digestとpolicy identityの不一致を単独条件で検証"
```

## Task 6: Exact upstream event-to-environment mapping assertion

**Files:**
- Test: `tests/test_knowledge_cutover.py`

**Interfaces:**
- Consumes: the auto-adopt workflow text and the existing `test_auto_adopt_workflow_passes_upstream_run_identity_for_api_verification`.
- Produces: a per-variable pairing assertion with exact expressions.

- [ ] **Step 1: Write the mapping test.** Name `test_auto_adopt_workflow_maps_upstream_event_fields_to_intended_env_vars`. Define the mapping `{"UPSTREAM_RUN_ID": "workflow_run.id", "UPSTREAM_RUN_ATTEMPT": "workflow_run.run_attempt", "UPSTREAM_WORKFLOW_ID": "workflow_run.workflow_id", "UPSTREAM_EVENT": "workflow_run.event", "UPSTREAM_HEAD_SHA": "workflow_run.head_sha", "UPSTREAM_REPOSITORY": "workflow_run.repository.full_name", "UPSTREAM_BRANCH": "workflow_run.head_branch", "UPSTREAM_REPO": "workflow_run.head_repository.full_name", "UPSTREAM_CONCLUSION": "workflow_run.conclusion", "KNOWLEDGE_CONTROL_UPSTREAM_WORKFLOW": "workflow_run.name", "KNOWLEDGE_CONTROL_UPSTREAM_REPOSITORY": "workflow_run.repository.full_name"}` and for each pair assert exactly one line of the form `VAR: ${{ github.event.EXPR }}` matches in `.github/workflows/auto-adopt.yml` (regex with an anchored capture), reporting each variable as a subtest.
- [ ] **Step 2: Run the focused module to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v`

Expected: PASS (characterization of the current correct mapping).

- [ ] **Step 3: Commit.**

```bash
git add tests/test_knowledge_cutover.py
git commit -m "test: 上流workflow_runの環境変数対応を一対一で検証"
```

## Task 7: Evidence authority documentation and pin test

**Files:**
- Modify: `docs/MODEL_SELECTION.md`
- Modify: `docs/KNOWLEDGE_PIPELINE.md`
- Test: `tests/test_knowledge_registration.py`

**Interfaces:**
- Consumes: the existing registration candidate/assess helpers in `tests/test_knowledge_registration.py`.
- Produces: a behavioral pin that the excerpt authenticates against the index snapshot only, plus operator-facing contract text.

- [ ] **Step 1: Write the authority pin test.** Name `test_evidence_excerpt_binds_to_index_snapshot_and_not_a_linked_page_copy`. Build a valid registration candidate whose primary-evidence locator matches its `source_snapshots` entry, add a deliberately different `linked_page` entry to the context that validation must ignore, and assert the assessment is `READY`; then flip the snapshot content hash and assert the same assessment fails with an evidence-snapshot reason.
- [ ] **Step 2: Run registration tests to verify the expected result.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_registration.py' -v`

Expected: PASS (characterization). A failure is a product defect to fix via RED→GREEN and to ledger.

- [ ] **Step 3: Document the contracts.** In `docs/MODEL_SELECTION.md` under "Evidence and maintenance," add: evidence excerpts are authenticated against the exact normalized, hashed trusted-index snapshot the candidate cites; the official linked URL documents provenance and scope, and the linked page body is not a required second copy of the excerpt. In `docs/KNOWLEDGE_PIPELINE.md`, in the run-summaries/drain area, add one sentence: actual provider request starts are serialized within the process and across writer runs by the shared non-canceling `agent-compass-knowledge-writer` concurrency group, so the 15-second spacing contract holds without an additional distributed lock.
- [ ] **Step 4: Commit.**

```bash
git add tests/test_knowledge_registration.py docs/MODEL_SELECTION.md docs/KNOWLEDGE_PIPELINE.md
git commit -m "docs: 証拠抜粋の正本をindex snapshotとして明文化"
```

## Final verification and delivery

- [ ] Run the full Python suite, registry validation, render check, Node tests, and whitespace checks.

Run: `python3 compass.py validate && python3 compass.py render --check && python3 -m unittest discover -s tests -v && node --test tests/*.cjs && git diff --check`

Expected: all pass with `registry/knowledge-control.json` unchanged at `stopped/manual`, epoch 1.

- [ ] Re-read the spec's triage mapping and confirm each of the ten findings now has its owning test or document change in the diff; record any ledger rulings and deferred minors.
- [ ] Confirm the worktree is clean and the branch state matches `origin/feature/autonomous-knowledge-pipeline` head `b13bd95…` plus this plan's commits, without pushing.
