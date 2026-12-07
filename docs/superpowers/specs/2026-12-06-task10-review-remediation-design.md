# Task 10 Review Remediation Design

## Intent

Close the four P1/P2 findings from the independent review of PR #26 while
keeping this work offline-only. The goal is to make receipt publication,
batch preparation, and Pages recovery resumable without weakening exact
identity checks or causing duplicate workflow dispatches.

## Goals and boundaries

- Configure each receipt-writing workflow step with the exact attestation step
  identity required for its receipt kind.
- Recover an interrupted batch preparation only by verifying and reusing the
  exact existing commit; never overwrite or delete an unexpected ref.
- Prevent a second Pages dispatch while a previously requested run is not yet
  visible, and ensure the dispatched build uses the date used to compute its
  expected manifest.
- Add focused regression tests first, then rerun the full offline verification
  set.
- Do not perform live inference, initialize state or receipts, change live
  settings or secrets, dispatch a workflow, deploy Pages, or merge. Do not add
  an SDK, service, or workflow.

## Approaches considered

1. **Persist a fail-closed dispatch intent and pin the build date (selected).**
   Save the exact merge identity and intended build date before dispatch; pass
   that date to the existing Pages workflow. An invisible run remains pending
   without another dispatch. A crash that leaves an intent but no discoverable
   run may require manual reconciliation. This favors preventing duplicate
   effects over automatic retry under an ambiguous outcome.
2. **Retry automatically after a visibility grace period.** This avoids a
   persistent intent and can recover if a dispatch was never accepted, but no
   fixed grace period rules out a delayed run listing, so duplicate workflows
   remain possible.

The owner selected approach 1 because it preserves the pipeline's fail-closed
publication boundary.

## Design

1. Set `KNOWLEDGE_ATTESTATION_STEP` to the exact maintenance or curation step
   name in the corresponding workflow step environment. Test both workflow
   mappings and the adapter's step binding.
2. Make batch creation resumable after ref creation: when the expected
   `knowledge-batches/<batch_id>` ref already exists, verify its commit has the
   exact expected base parent and tree before reusing it to create or recover
   the ordinary PR. Any mismatch remains a hard hold; no ref is moved or
   deleted. PR recovery must bind a single open, non-draft ordinary PR to the
   verified head ref and commit, the expected base ref and SHA, and the
   repository; duplicate or mismatching candidates hold rather than being
   selected by guesswork. Closed PRs are not reusable. Cover interruption
   after ref creation and PR recovery.
3. Extend the existing Pages workflow with an optional, validated UTC build
   date input and have the site build honor that date when supplied. Before a
   workflow dispatch, persist a publication intent bound to the batch, merge
   SHA, expected manifest, and build date. A retry with no matching run visible
   returns pending without dispatching again. Only after a matching run is
   visible and terminal may a failed or outdated publication be retried under
   a new fenced intent. Preserve pending intent across an ambiguous crash; do
   not silently clear it or dispatch again. On success, clear the pending
   intent but retain its build date with the published manifest digest for
   deterministic read-only reconciliation later. The `workflow_dispatch`
   input is `build_date`: omitted or empty means the current UTC day; a
    nonempty value must be a real calendar date in exact `YYYY-MM-DD` format,
    otherwise fail closed. A public build must use the current UTC day, and
    deployment must reject the artifact if that day has passed. Historical
    date builds remain permitted for local manifest reconciliation only. A
    retry after a terminal failure uses a newly computed current-day intent.
    Pass the input through `PAGES_BUILD_DATE` and the quoted
    `build_site.py --today-utc` argument, not shell interpolation.

   For a run without a dispatch intent, `published_build_date` is the UTC
   **reference date used to rebuild and compare the expected manifest**, not
   evidence of the actual build instant. The implementation may derive this
   comparison date from the selected run's `created_at`; a matching manifest
   proves the published bytes match that reference, not when they were built.
   Record the reference only after the exact manifest comparison succeeds.

   Match a run by workflow, repository, `workflow_dispatch` event, branch,
   merge SHA and the persisted run ID when available. Without a run ID,
   `attempt` counts matching dispatch runs rather than GitHub's per-run
   `run_attempt`: fewer than the ordinal is pending and more is a mismatch.
   This count assumes no indistinguishable external dispatch; where that
   assumption cannot be established, hold for manual reconciliation rather
   than claiming a run is uniquely correlated. An identity mismatch in the
   intent, expected manifest, state or canonical merge must hold without
   clearing the intent or dispatching. An existing intent with no matching run
   is pending even across repeated `NOT_FOUND`; only a matching visible
   terminal failure or outdated run can permit a retry. An HTTP `NOT_FOUND`
   alone is not evidence that an existing dispatch failed.
4. Add regression coverage for repeated `NOT_FOUND`, delayed visibility,
   dispatch-date pinning across UTC midnight, and state/merge identity
   mismatches. Run the full offline gates after the fixes.

## Acceptance

- The four review scenarios have regression tests that fail before their
  corresponding fixes and pass afterward.
- Existing branch, merge, receipt, publication, and fail-closed tests remain
  green; the full offline validation set passes.
- PR #26 is updated with the fixes and any review response. Stop before merge
  and before all live acceptance actions.
