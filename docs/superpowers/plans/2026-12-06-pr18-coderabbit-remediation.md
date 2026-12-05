# PR #18 CodeRabbit Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Correct every CodeRabbit finding verified at the PR #18 review HEAD, with regression tests and documentation updates, then push the reviewed commits to the existing PR branch.

**Architecture:** Work in four independently testable slices: durable curator/state recovery, evidence maintenance and registration, batch/pipeline effect reconciliation, then selection/changelog/public UI. Preserve the existing closed schemas, authentication boundaries, quotas, public v1 API, and default-deny control; consolidate duplicate review findings in the owning slice.

**Tech Stack:** Python >=3.11 standard library, `unittest`, Node built-in test runner, static JSON/HTML/JS, existing GitHub Actions adapters.

**Spec:** `docs/superpowers/specs/2026-12-06-pr18-coderabbit-remediation-design.md`; normative pipeline limits and contracts in `docs/superpowers/specs/2026-12-04-autonomous-knowledge-pipeline-design.md`.

## Global Constraints

- Keep `registry/knowledge-control.json` at `stopped/manual`, epoch 1; do not activate writers, initialize state, call inference, create receipts, merge, or deploy Pages.
- No new dependencies; support Python >=3.11 and use the repository's standard-library and Node built-in tests.
- Curator calls remain <=4 reservations per candidate total, with at most one technical retry, one evidence expansion, and one revision plus one final confirmation; reservations are never refunded.
- Curator budgets remain 10/day and 300/month UTC with >=15 seconds between requests.
- Revalidate <=10 distinct sources per run/day window, include sources expiring within 7 UTC days, preserve the 2-slot nonurgent fairness rule, and never fetch the same source twice in one run.
- Batches remain <=25 candidates; dependency components are atomic and are never split; no required-check or branch-protection bypass.
- Public model-selection output remains the exact v1 record contract; omit unavailable, stale, withdrawn, unverified, hash-mismatched, or expired evidence from both evidence and matrix projections.
- Changelog JSON must remain <=4 MiB, matching `check_portal.py`; no inference or fabricated publication dates for history.
- Keep the review's unresolved index-excerpt-vs-linked-page evidence rule unchanged pending an owner decision.

## Review Focus

1. A crash between reservation, receipt publication, and candidate persistence must recover authenticated work without repeating inference or applying it twice — Task 1 tests receipt lookup, pending curator stages, and replay.
2. Receipt lookup must remain complete and detect duplicates above 100 matching comments, while failing closed on demonstrably incomplete pagination — Task 1 tests multi-page lookup and duplicate proofs.
3. A source outage after its content changes must suppress only currently admitted evidence and preserve last-good hashes/dates — Task 2 tests mixed `STALE`/`ACTIVE` evidence and cohort application.
4. A verified merge followed by an exception, cancellation, or later master commit must not repeat the merge or dispatch publication for the wrong SHA — Task 3 tests durable drain obligations, post-effect fences, and read-only manifest reconciliation.
5. Large history and UI redraws must not produce an oversized endpoint or erase the observed fetch status — Task 4 tests serialized-byte bounds and each UI status/language/filter combination.

---

## File map

- `knowledge_types.py`, `knowledge_state.py`, `knowledge_curator.py`: strict candidate/state validation, durable curator stage, reservation, receipt lookup and authentication.
- `knowledge_domains.py`, `knowledge_policy.py`: source observation, protective suppression, verified refresh/update, registration discovery, and deterministic materialization.
- `knowledge_batch.py`, `knowledge_pipeline.py`, `compass.py`, `auto_adoption.py`: dependency reconstruction, idempotent batch recovery, writer-run draining, runtime transfer, and legacy effect fences.
- `model_selection.py`, `knowledge_changelog.py`, `build_site.py`, `check_portal.py`, `web/changelog.js`: compatibility projection, history identity/size, and changelog rendering state.
- `advisory.py`: bounded HTTP response handling inside the legacy effect guard.
- `tests/test_knowledge_state.py`, `tests/test_knowledge_receipts.py`, `tests/test_knowledge_curator.py`, `tests/test_knowledge_domains.py`, `tests/test_knowledge_policy.py`, `tests/test_knowledge_maintenance.py`, `tests/test_knowledge_registration.py`, `tests/test_knowledge_batch.py`, `tests/test_knowledge_pipeline.py`, `tests/test_knowledge_cutover.py`, `tests/test_auto_adoption.py`, `tests/test_knowledge_selection.py`, `tests/test_model_selection.py`, `tests/test_knowledge_changelog.py`, `tests/test_site.py`, `tests/test_advisory.py`, `tests/test_changelog_web.cjs`: behavior and test-quality regression coverage.
- `docs/MODEL_SELECTION.md`, `knowledge_pipeline.py` callback documentation, and the two new remediation documents: accurate contracts and traceability.

## Task 1: Durable state, receipts, and curator recovery

**Files:**
- Modify: `knowledge_types.py`
- Modify: `knowledge_state.py`
- Modify: `knowledge_curator.py`
- Test: `tests/test_knowledge_state.py`
- Test: `tests/test_knowledge_receipts.py`
- Test: `tests/test_knowledge_curator.py`

**Interfaces:**
- Preserve `validate_candidate(value) -> dict` compatibility with existing v1 candidates while normalizing a bounded mutable curator-progress object that is excluded from `revision_digest`.
- Make receipt lookup traverse explicit endpoint pages to completion (bounded page count); return `UNAVAILABLE` only when the endpoint fails or the result is known to be incomplete. Keep receipt authentication bound to the reservation, candidate, run, and exact step.
- Persist `curation_progress` as a mutable candidate field with exact keys `pending_operation` (`null`, `REVISE`, or `NEED_EVIDENCE`), `next_purpose` (`null`, `confirmation`, or `evidence`), and `receipt_reservation_id` (`null` or a SHA-256 ID). Missing progress on an existing v1 candidate normalizes to all `null`; exclude it from `revision_digest`.
- Mark a receipt reservation `CONSUMED` in the same state commit that durably stores the resulting revision/evidence, so replay cannot re-apply a completed operation.
- Endpoint pagination uses `find_comments(issue_number, marker, limit, page)` with one-based pages and at most 100 comments per page; stop only on a short page. Cap traversal at `MAX_RECEIPT_LOOKUP_PAGES = 100`; a full final page at the cap is incomplete and returns `UNAVAILABLE`.

- [ ] **Step 1: Add failing state/receipt regression tests.** Cover: UTC-day rollover clearing only the daily curator model/provider block; 1,025 state-map entries accepted under `MAX_STATE_ITEMS` while 5,001 are rejected; one >64 KiB record rejected even when total state is <4 MiB; UTC rollback with valid `month_utc` fails specifically as `curator_clock_moved_backwards`; unrelated receipt markers in one step are allowed but duplicate markers for the same target are rejected; paginated receipt lookup finds a target beyond the first 100 and still rejects duplicate authenticated proofs; duplicate-key JSON test uses one otherwise-valid decision and proves valid JSON succeeds before its duplicate-key variant fails.
- [ ] **Step 2: Run state and receipt tests to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_state.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_receipts.py' -v`

Expected: the new tests fail on the 1,024-key canonical bound, receipt page cap/step-wide marker count, or ineffective UTC test setup; existing tests otherwise run.

- [ ] **Step 3: Implement the minimal state and receipt changes.** Apply `MAX_STATE_ITEMS` to bounded state maps without loosening per-record limits; preserve provider-vs-model block identity during legacy migration; scope marker uniqueness to the target receipt; add complete bounded pagination; keep all authentication checks fail-closed.
- [ ] **Step 4: Run state and receipt tests to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_state.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_receipts.py' -v`

Expected: both modules pass, including existing migration, quota, and receipt-authentication cases.

- [ ] **Step 5: Add failing curator recovery tests.** Cover: failed evidence fetch after authenticated `REVISE` does not consume the completed revision; stored revisions re-enter the next run; `NEED_EVIDENCE` after final confirmation terminates without another inference; the next purpose survives `WAIT_QUOTA`; technical retry exhaustion does not prevent one still-unmade confirmation; replaying `ADOPT` never regresses `BATCHED`; evidence expansion must add at least one new request.
- [ ] **Step 6: Run curator tests to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_curator.py' -v`

Expected: the new recovery/purpose/state-preservation tests fail against the current transitions.

- [ ] **Step 7: Implement durable curator progress and safe state transitions.** Keep limits in the existing design; authenticate receipts before resuming; atomically persist the updated candidate and consumed receipt stage; retain the stored next purpose until reservation succeeds; never demote progressed or terminal states.
- [ ] **Step 8: Run curator tests to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_curator.py' -v`

Expected: the full curator module passes with no extra inference or reservation in resume-only cases.

- [ ] **Step 9: Run the full Python suite and commit Task 1.**

Run: `python3 -m unittest discover -s tests -v`

Expected: all unittest cases pass.

Commit: `git add knowledge_types.py knowledge_state.py knowledge_curator.py tests/test_knowledge_state.py tests/test_knowledge_receipts.py tests/test_knowledge_curator.py && git commit -m "fix: make curator recovery and receipt lookup durable"`

## Task 2: Source maintenance, policy, and registration

**Files:**
- Modify: `knowledge_domains.py`
- Modify: `knowledge_policy.py`
- Test: `tests/test_knowledge_domains.py`
- Test: `tests/test_knowledge_policy.py`
- Test: `tests/test_knowledge_maintenance.py`
- Test: `tests/test_knowledge_registration.py`

**Interfaces:**
- Keep source/evidence changes within existing typed candidate and authenticated maintenance-receipt contracts.
- Materialize each dependency component against the working registry that includes earlier accepted items in that same component.
- Leave the unresolved linked-page excerpt requirement unchanged.

- [ ] **Step 1: Add failing domain/policy regression tests.** Cover: failed suppression cannot advance `reviewed`; confirmed `SOURCE_UPDATE` writes its observed hash as `STALE`; outage with an old `STALE` hash suppresses current `ACTIVE` evidence without changing the last-good source hash/date; expired-log refresh updates source and evidence together, while a missing source proof produces no evidence-only `REFRESH`; no-locator fetch failure creates a protective source suppression; expired/due sources precede changed-only observations; verified `href` links survive when normalized text lacks the literal URL; dotted model IDs retain explicit lifecycle; supported `SUPPRESSED` status has a fixed reason; repeated same-target/en/ja `PRACTICE_ADD` cannot create two records; invalid status/model-record types are rejected before set/dict operations.
- [ ] **Step 2: Run domain/policy tests to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_domains.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_policy.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_maintenance.py' -v`

Expected: new assertions fail on the cited behavior; existing maintenance tests remain diagnostic.

- [ ] **Step 3: Implement the minimum domain and policy corrections.** Preserve last-good data on failure, form complete authenticated cohorts, validate types before operations, use captured snapshot link evidence rather than requiring an href literal in normalized text, and apply duplicate checks against the updated working registry.
- [ ] **Step 4: Run domain/policy tests to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_domains.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_policy.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_maintenance.py' -v`

Expected: all three modules pass, including existing cohort, suppression, and fairness contracts.

- [ ] **Step 5: Strengthen registration tests.** Make out-of-scope and cross-publisher URL tests include the URL in the observed normalized body, add an in-scope control, and keep the linked-page excerpt ambiguity explicitly unchanged.
- [ ] **Step 6: Run registration tests and full Python suite to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_registration.py' -v && python3 -m unittest discover -s tests -v`

Expected: registration tests and the full unittest suite pass.

- [ ] **Step 7: Commit Task 2.**

Commit: `git add knowledge_domains.py knowledge_policy.py tests/test_knowledge_domains.py tests/test_knowledge_policy.py tests/test_knowledge_maintenance.py tests/test_knowledge_registration.py && git commit -m "fix: preserve verified source maintenance cohorts"`

## Task 3: Batch/pipeline recovery and writer-effect fences

**Files:**
- Modify: `knowledge_batch.py`
- Modify: `knowledge_pipeline.py`
- Modify: `compass.py`
- Modify: `auto_adoption.py`
- Modify: `advisory.py`
- Test: `tests/test_knowledge_batch.py`
- Test: `tests/test_knowledge_pipeline.py`
- Test: `tests/test_knowledge_cutover.py`
- Test: `tests/test_auto_adoption.py`
- Test: `tests/test_advisory.py`

**Interfaces:**
- Batch planning and validation reconstruct the same ordered dependency components from trusted base state.
- Resume-only reads of a prior merge are separate from authorization to write against current master; no old batch dispatches Pages for a later SHA.
- Drain obligations survive calls until every canceled run is terminal and reconciled.
- The internal merge-to-resume path preserves the already-authorized runtime while still re-reading live control and pinning the verified merge commit.
- Durable drain obligations are stored in a bounded `KnowledgeState.drain_obligations` map keyed by decimal run ID and containing exactly `run_id` and `workflow_id`.

- [ ] **Step 1: Add failing batch/pipeline tests.** Cover: mixed independent candidate types validate in separate components; saved `BATCHED` work is retried without new candidates and reuses an existing branch/PR; authorized runtime reaches `resume`; receipt recovery carries its durable reservation and issuer identity; canceled run IDs remain obligations across calls; `store.load()` failure is candidate-local; exceptions after an external effect still run post-effect control checks; terminal `MERGED`/`PUBLISHED` rows cannot return to `PREPARED`; receipt endpoint B writes a receipt while live control continues to be read from control endpoint A; already-published merge M can be checked read-only after master advances to N, without dispatching M against N.
- [ ] **Step 2: Run batch/pipeline tests to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_batch.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`

Expected: the new mixed-component, retry, runtime, and read-only reconciliation cases fail against current code.

- [ ] **Step 3: Implement batch and pipeline recovery.** Reuse exact batch identity and verified plan, re-read existing refs/PR before creating, propagate the authorized runtime, preserve receipt bindings, persist drain obligations, and isolate candidate read/update/save failures without swallowing unrelated errors.
- [ ] **Step 4: Run batch/pipeline tests to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_batch.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v`

Expected: both modules pass and existing exact-merge/manifest checks remain fail-closed.

- [ ] **Step 5: Add failing fence/auto-adoption/advisory tests.** Cover: a verified legacy merge from A to M may complete its exact merge/tree reconciliation and dispatch only M; unrelated master or epoch changes remain denied; response-uncertain side effects remain `RECONCILE_REQUIRED`; the upstream workflow test checks all six env-key/event-value pairs; retain strict exact `run_attempt` proof in code; receipt-digest mismatch alone holds an otherwise-acceptable candidate; policy-identity mismatch alone holds a candidate with an unchanged valid receipt; advisory response body is bounded-read and closed before the post-effect fence exits.
- [ ] **Step 6: Run cutover, auto-adoption, and advisory tests to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v && python3 -m unittest discover -s tests -p 'test_auto_adoption.py' -v && python3 -m unittest discover -s tests -p 'test_advisory.py' -v`

Expected: the new fence, uncertain-effect, explicit environment-mapping, receipt-binding, and response-close tests fail where current code/test coverage is incomplete.

- [ ] **Step 7: Implement narrowly-scoped post-merge reconciliation and fence checks.** Do not weaken general master-advance detection or exact run-attempt checks; only the authenticated merge result may advance the local publication authority to M.
- [ ] **Step 8: Run cutover, auto-adoption, and advisory tests, then the full Python suite.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v && python3 -m unittest discover -s tests -p 'test_auto_adoption.py' -v && python3 -m unittest discover -s tests -p 'test_advisory.py' -v && python3 -m unittest discover -s tests -v`

Expected: all named test modules and the complete unittest suite pass.

- [ ] **Step 9: Commit Task 3.**

Commit: `git add knowledge_batch.py knowledge_pipeline.py compass.py auto_adoption.py advisory.py tests/test_knowledge_batch.py tests/test_knowledge_pipeline.py tests/test_knowledge_cutover.py tests/test_auto_adoption.py tests/test_advisory.py && git commit -m "fix: reconcile batches and fenced writer effects safely"`

## Task 4: Model-selection compatibility, changelog, and public documentation

**Files:**
- Modify: `model_selection.py`
- Modify: `knowledge_changelog.py`
- Modify: `build_site.py`
- Modify: `check_portal.py`
- Modify: `web/changelog.js`
- Modify: `docs/MODEL_SELECTION.md`
- Modify: `knowledge_pipeline.py` callback documentation
- Test: `tests/test_model_selection.py`
- Test: `tests/test_knowledge_selection.py`
- Test: `tests/test_knowledge_changelog.py`
- Test: `tests/test_site.py`
- Test: `tests/test_knowledge_cutover.py`
- Test: `tests/test_changelog_web.cjs`

**Interfaces:**
- `project_v1(data, today_utc)` publishes only source IDs permitted by the v1 contract and evidence from that same set.
- `snapshot` returns known catalog model identity independently from currently eligible evidence.
- History entries are projected through explicit public fields; serialized JSON bytes, not entry count alone, control the 4 MiB bound.
- The public page renders software version and a stored status state (`verifying`, `complete`, `incomplete`, or `failed`) on every redraw.
- A strict public build may identify only the exact Git tree that supplied its registry and changelog data; preview builds must not label dirty working-tree data as HEAD content.

- [ ] **Step 1: Add failing model-selection and fixture tests.** Cover: discovery-only sources are not emitted through the old v1 source/evidence contract; expired evidence for a known model keeps catalog identity but yields no recommendation; target data are read once per validation snapshot; v1 compatibility fixtures are immutable pre-v2 inputs with no v2 hashes; checked-in-registry preview tests assert schema/projection properties rather than mutable row counts/statuses.
- [ ] **Step 2: Run model-selection tests to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_model_selection.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_selection.py' -v`

Expected: the new projection, expired-model, and fixed-fixture assertions fail against current behavior.

- [ ] **Step 3: Implement version-safe projection and fixtures.** Filter v1 sources and evidence together, retain known model catalog data independently of eligible evidence, share one target snapshot, and remove the tests' dependency on live preview row status/count.
- [ ] **Step 4: Run model-selection tests to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_model_selection.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_selection.py' -v`

Expected: both modules pass and existing v1 readers remain compatible.

- [ ] **Step 5: Add failing changelog/build/UI tests.** Cover: `SUPERSEDED` lifecycle labeling; latest summary selected by first-parent commit identity rather than timestamp; nested lifecycle fields explicitly projected; serialized history never exceeds 4 MiB (strict builds fail rather than silently publishing a false-complete history); dirty preview data are not attributed to HEAD; software rows show `entry.version`; language/filter redraw preserves complete, incomplete, and failed status.
- [ ] **Step 6: Run changelog, site, curator, and Node changelog tests to verify RED.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_changelog.py' -v && python3 -m unittest discover -s tests -p 'test_site.py' -v && node --test tests/test_changelog_web.cjs`

Expected: each new changelog, build, and UI assertion fails for its intended missing behavior.

- [ ] **Step 7: Implement bounded truthful history and UI state.** Preserve public schema and safe field allowlists; enforce the exact serialized-byte limit in generation and portal validation; distinguish dirty previews from exact Git-tree builds; keep filters/language presentation derived from stored fetch state.
- [ ] **Step 8: Update model-selection and callback documentation.** State that static API rows are evidence-backed candidates, not constraint-aware final decisions; clarify publication lag until suppression is recorded; list actual callback argument order/count and wrapper responsibilities.
- [ ] **Step 9: Run focused tests to verify GREEN.**

Run: `python3 -m unittest discover -s tests -p 'test_knowledge_changelog.py' -v && python3 -m unittest discover -s tests -p 'test_site.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_curator.py' -v && python3 -m unittest discover -s tests -p 'test_model_selection.py' -v && python3 -m unittest discover -s tests -p 'test_knowledge_selection.py' -v && node --test tests/test_changelog_web.cjs`

Expected: all focused modules pass; generated changelog test fixtures remain at or below 4 MiB.

- [ ] **Step 10: Run full verification and commit Task 4.**

Run: `python3 compass.py validate && python3 compass.py render --check && python3 -m unittest discover -s tests -v && node --check web/changelog.js && node --test tests/*.cjs && git diff --check`

Expected: registry validation, render check, all Python/Node tests, and whitespace checks pass.

Commit: `git add model_selection.py knowledge_changelog.py build_site.py check_portal.py web/changelog.js docs/MODEL_SELECTION.md knowledge_pipeline.py tests/test_model_selection.py tests/test_knowledge_selection.py tests/test_knowledge_changelog.py tests/test_site.py tests/test_knowledge_cutover.py tests/test_changelog_web.cjs && git commit -m "fix: preserve selection compatibility and bounded history"`

## Final verification and delivery

- [ ] Read the entire remediation diff and verify every inventory category from design doc against its owning test or documented exclusion.
- [ ] Run `python3 compass.py validate`, `python3 compass.py render --check`, `python3 -m unittest discover -s tests -v`, `node --check web/app.js`, `node --check web/changelog.js`, `node --test tests/*.cjs`, and `git diff --check` at the final commit.
- [ ] Build the static site into a new directory under `/tmp/opencode`, then verify changelog JSON serialized size is <=4 MiB and the manifest identity matches the generated file.
- [ ] Perform one fresh whole-branch review; fix only confirmed Critical/Important findings with RED→GREEN tests and a full suite rerun. Record deferred Minor findings and the unresolved evidence-contract ruling.
- [ ] Confirm the checked-in control remains `stopped/manual`, the worktree is clean, and the target remote branch has not advanced unexpectedly.
- [ ] Push the verified commits to `origin/feature/autonomous-knowledge-pipeline`; do not force-push.
