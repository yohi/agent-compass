# Sonar Reliability Gate Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Clear PR #26's failed Sonar Reliability Gate by ensuring the test harness awaits asynchronous cleanup after setup failures.

**Architecture:** Make the changelog test `harness` asynchronous and await cleanup before propagating a script-load error. Add an injectable script loader only to the test harness so a regression can force that error and verify the original globals are restored after cleanup finishes.

**Tech Stack:** Existing Node.js built-ins, `node:test`, and `node:assert/strict`; no dependencies.

**Spec:** `docs/superpowers/specs/2026-12-07-sonar-reliability-design.md`

## Global Constraints

- Change only `tests/test_changelog_web.cjs` plus the remediation design/plan documents.
- Add no dependency and do not suppress or disable `javascript:S9383`.
- Preserve deferred-fetch settlement, terminal-status waiting, and `finally`-based global restoration.
- Do not modify application behavior, Sonar/workflow configuration, or unrelated findings.
- Push only to the existing PR #26 branch; do not merge or perform live acceptance actions.

## Review Focus

- A synchronous script-loader error after globals are installed must reject only after cleanup restores them — new regression test.
- A terminal status that appears asynchronously must be observed before globals are restored — same regression test.
- Previously absent and previously defined global properties must both return to their prior descriptors — same regression test snapshots all harness globals.
- Normal successful harness setup must retain existing changelog behavior — existing functional tests.
- A deferred fetch must still settle before cleanup returns — existing deferred-cleanup regression test.

---

### Task 1: Await changelog test-harness cleanup on setup failure

**Files:**
- Modify: `tests/test_changelog_web.cjs`
- Commit: test and harness changes with the remediation design and plan documents

**Interfaces:**
- `harness(options)` becomes asynchronous and resolves to the existing `{nodes, cleanup, ready, resolve}` handle.
- `options.loadScript` defaults to loading `appPath`; tests may inject a synchronous loader that throws.

- [x] **Step 1: Add a script-loader seam and the failing setup-cleanup regression**

Add `options.loadScript` to `harness(options)`, defaulting to `() => require(appPath)`, and call it where the harness currently requires the application. Snapshot the descriptors for `document`, `fetch`, and `crypto`. Inject a loader that sets `document.getElementById("changelog-status").textContent` to `"Verifying"`, schedules `"Verified"` with `setImmediate`, records that the callback ran while the harness document was installed, and throws a sentinel. Use `await assert.rejects(async () => harness({loadScript}), error => error === sentinel)` so the RED version's synchronous throw is observed. Assert callback completion before rejection and all three descriptors restored after rejection.

- [x] **Step 2: Run the focused test and confirm it fails**

Run: `node --test tests/test_changelog_web.cjs`

Expected: the new test fails because the current synchronous harness propagates the loader error before asynchronous cleanup restores the globals.

- [x] **Step 3: Make setup asynchronous and await cleanup**

Change `harness` to `async`, await `cleanup()` in the catch path before rethrowing, and update every test caller to await harness creation.

- [x] **Step 4: Run focused and complete Node tests**

Run:

```bash
node --test tests/test_changelog_web.cjs
node --test tests/*.cjs
git diff --check
```

Expected: both Node test commands pass and `git diff --check` reports no whitespace errors.

- [x] **Step 5: Commit and update PR #26**

Stage only the test and the two remediation documents, commit as `fix: Sonar Reliabilityの非同期cleanupを修正`, then push the existing branch normally. Check the normal PR #26 SonarCloud rerun for the pushed HEAD: require a passing quality gate, `new_reliability_rating` A, and no remaining `javascript:S9383` finding. If unavailable or failing, report the actual state rather than marking the goal complete. Do not merge.
