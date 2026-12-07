# Review Findings Follow-up Implementation Plan

**Goal:** Resolve the verified review findings without relaxing publication identity or fencing.

**Architecture:** Preserve the existing GitHub adapter and fenced pipeline ownership. Add regression tests at the external API and state-transition boundaries before changing behavior; clarify the historical plans and specifications where their contracts are incomplete.

**Tech Stack:** Python unittest, Node.js built-ins, GitHub REST API.

**Spec:** `docs/superpowers/specs/2026-12-06-task10-review-remediation-design.md` and `docs/superpowers/specs/2026-12-07-sonar-reliability-design.md`.

## Global Constraints

- Do not change live control, dispatch workflows, deploy, or merge.
- Preserve fail-closed identity validation and fenced state writes.
- Commit only intended files and push the existing PR branch.

## Review Focus

- GitHub commit responses include extra parent fields: cover batch and state commits.
- Combined commit statuses bind the SHA at the response level: cover status and check-run selection.
- Malformed JSON shapes must fail with the intended validation error: exercise each boundary.
- Published and retried batches must not dispatch on ambiguous evidence: exercise stored dates, visibility delay, and state transitions.
- Deferred page work must finish before globals are restored, including immediate cleanup.

## Tasks

1. Add failing API-shaped tests for batch/state parent readback and combined status selection; fix and run the GitHub adapter suite.
2. Add failing tests for malformed handoff source IDs, ref, PR, and receipt responses and mismatched PR run numbers; fix validation and run the adapter suite.
3. Add failing tests for fresh candidate context precedence and maintenance recovery reporting; implement the smallest changes and run the pipeline suite.
4. Specify and test safe published-row reconciliation and delayed retry visibility; preserve state schema, identity checks, and fenced writes.
5. Add failing tests for immediate deferred cleanup and terminal callback ordering; fix and run all Node tests.
6. Align the Task 10 and Sonar remediation plans and specifications with the verified implementation contracts and reproducible verification commands.
7. Run full local verification, inspect the diff, commit logical changes, and push the existing branch normally. Report remote-check status separately from local results.
