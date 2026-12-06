# PR #18 Unresolved Review Follow-up Implementation Plan

> **Decision update (2026-12-06):** This plan's task commits are `49ce654`,
> `d200d2c`, and `7f7350a`, with later fixes in `fdfcde3` and `b13bd95`; its
> checkboxes below are stale. The Global Constraints on the evidence contract
> and omitted `run_attempt` are superseded by
> `docs/superpowers/specs/2026-12-06-pr18-remaining-findings-design.md`
> (index snapshot is authoritative evidence; attempt-specific endpoints accept
> omitted optional `run_attempt` fields while present mismatches stay
> rejected). Follow-up work continues in
> `docs/superpowers/plans/2026-12-06-pr18-remaining-findings.md`.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve the actionable unresolved findings from the PR #18 triage with regression tests, then push verified commits to the existing PR branch.

**Architecture:** Work through curator recovery, pipeline/batch/fence recovery, then source-policy and quota correctness. Each behavior change starts with a failing test. Preserve fail-closed receipt identity and the existing evidence trust contract; where the earlier review left a product decision unresolved, do not silently change it.

**Tech Stack:** Python standard library, `unittest`, existing GitHub endpoint adapters.

**Spec:** `docs/superpowers/specs/2026-12-06-pr18-coderabbit-remediation-design.md`

## Global Constraints

- Keep `registry/knowledge-control.json` at `stopped/manual`, epoch 1.
- Do not activate writers, run inference, create live receipts, merge, or deploy.
- Preserve exact receipt run/attempt/job binding; do not accept omitted `run_attempt`.
- Preserve the current index excerpt/link-body evidence contract pending an owner decision.
- Add no dependencies and do not force-push.

## Review Focus

- A persisted revised or evidence-expanded candidate is re-enqueued on a later pipeline run without repeating completed external effects.
- A saved `BATCHED` batch can be prepared/reconciled again without new discoveries or duplicate branches/PRs.
- Receipt recovery stays bound to the original reservation and issuer while surviving a new pipeline invocation.
- External-effect exceptions cannot be reported as completed without reconciliation and fresh control validation.
- Source suppression without a locator preserves last-good source data and still records the failed attempt.
- Invalid selection shapes fail closed without raising uncaught type/attribute errors.
- Curator request spacing reflects provider send timing, including slow state commits.
- Canceled writer obligations survive a real caller's persistence and retry boundary.

---

## File map

- `knowledge_curator.py`, `knowledge_pipeline.py`: resume persisted curator work and batch preparation.
- `knowledge_pipeline.py`, `knowledge_state.py`, `compass.py` or `auto_adoption.py`: external-effect fencing and durable writer-drain integration, only where the actual caller exists.
- `knowledge_domains.py`, `knowledge_policy.py`: no-locator suppression and malformed selection validation.
- `knowledge_state.py`, `knowledge_curator.py`: provider request spacing.
- Corresponding `tests/test_knowledge_*.py`, `tests/test_knowledge_cutover.py`, `tests/test_auto_adoption.py`: regression coverage.

## Task 1: Curator and receipt recovery

**Files:** `knowledge_curator.py`, `knowledge_pipeline.py`; tests in `tests/test_knowledge_curator.py`, `tests/test_knowledge_pipeline.py`, and `tests/test_knowledge_receipts.py`.

- [ ] Add a failing test proving a persisted revision/`NEED_EVIDENCE` candidate is re-enqueued by a subsequent `run()` and does not repeat completed inference.
- [ ] Add a failing test proving technical retry exhaustion does not skip a still-unmade confirmation, while final `NEED_EVIDENCE` is handled according to the stored purpose.
- [ ] Add a failing test for recovery of a receipt from an earlier invocation with its durable reservation identity.
- [ ] Run the focused tests and verify each fails for the missing recovery behavior.
- [ ] Implement minimal durable candidate re-enqueue and purpose-aware recovery; retain strict issuer/run/attempt/job validation.
- [ ] Run focused curator, pipeline, and receipt tests.
- [ ] Commit this task as `fix: 再開時のcurator回復を保証`.

## Task 2: Batch resume, drain integration, and effect fencing

**Files:** `knowledge_pipeline.py` and actual orchestration caller(s); tests in `tests/test_knowledge_pipeline.py` and `tests/test_knowledge_cutover.py`.

- [ ] Add failing tests proving a persisted `BATCHED` candidate resumes without new discoveries and does not duplicate an existing branch/PR.
- [ ] Add failing tests proving canceled-run obligations are persisted before cancellation/retry and supplied on the next drain invocation.
- [ ] Add a failing test proving an external-effect exception performs the required post-effect control check and only reports reconciled outcomes when independently verified.
- [ ] Run focused tests and verify expected RED failures.
- [ ] Implement the smallest caller-level recovery and fence changes consistent with the existing authorization model.
- [ ] Run focused batch, pipeline, and cutover tests.
- [ ] Commit this task as `fix: バッチとwriter効果の再開を安全化`.

## Task 3: Maintenance, validation, and request spacing

**Files:** `knowledge_domains.py`, `knowledge_policy.py`, `knowledge_state.py`, `knowledge_curator.py`; tests in `tests/test_knowledge_domains.py`, `tests/test_knowledge_policy.py`, `tests/test_knowledge_state.py`, and `tests/test_knowledge_curator.py`.

- [ ] Add failing tests for no-locator suppression with a prior last-good hash, asserting the last-good hash/date are preserved while the failed attempt is recorded.
- [ ] Add failing tests for `model_record=None` and non-string discovery identifiers, asserting fail-closed results without uncaught exceptions.
- [ ] Add a failing test where a slow reservation commit would otherwise make actual provider calls less than 15 seconds apart.
- [ ] Run focused tests and verify expected RED failures.
- [ ] Implement minimal corrections without changing last-good data or loosening candidate/receipt schemas.
- [ ] Run focused domain, policy, state, and curator tests.
- [ ] Commit this task as `fix: 維持処理とcurator制限を堅牢化`.

## Final verification and delivery

- [ ] Run registry validation and render check.
- [ ] Run the full Python suite, all Node CJS tests, JavaScript syntax checks, and `git diff --check`.
- [ ] Review the full diff against the triage list; explicitly record findings excluded pending owner decisions.
- [ ] Verify control remains stopped/manual and worktree is clean.
- [ ] Push commits to `origin/feature/autonomous-knowledge-pipeline` without force.
