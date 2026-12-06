# PR #18 CodeRabbit Remediation Design

> **Decision update (2026-12-06):** The two contracts left open in this design
> are resolved by the follow-up design
> `2026-12-06-pr18-remaining-findings-design.md`: the evidence excerpt is
> authenticated against the candidate's exact index snapshot (the linked
> official page is provenance and is not required to repeat the excerpt), and
> upstream verification accepts omitted optional `run_attempt` fields when the
> exact attempt-specific endpoint pins the attempt, while any present
> mismatch remains a hard rejection.

## Intent

Address the CodeRabbit findings verified against PR #18 at
`ab0442d7f9df643c94e5f022141f25581d00a9ee`. The requested outcome is a
corrected PR branch with focused regression tests and accurate operator and
public-facing documentation.

## Goals

- Fix verified runtime, state-integrity, recovery, and publication defects.
- Strengthen tests whose current assertions can pass for the wrong reason, and
  make fixtures independent of mutable checked-in registry state.
- Correct documentation that overstates model-selection or pipeline behavior.
- Preserve v1 public compatibility and all existing bounded retry/quota rules.
- Commit the work in reviewable, logically grouped commits and push it to the
  existing PR branch.

## Non-goals

- Do not activate writers, change `registry/knowledge-control.json`, initialize
  state, run inference, create live receipts, merge, or deploy Pages.
- Do not change repository settings, Actions variables, or production data.
- Do not change whether source-index excerpts must also appear in linked-page
  bodies. That evidence contract is explicitly unresolved by the existing
  design and requires a separate owner decision.
- Do not add dependencies or broaden trust roots.

## Approaches

1. **All verified actionable findings (selected):** address runtime defects,
   tests, and documentation together; consolidate duplicate findings and
   retain the current evidence contract where the design is undecided. This
   matches the requested full review response and avoids leaving tests that
   mask the same defects.
2. **Runtime-only subset:** fix only production behavior. This is smaller but
   leaves incorrect tests and documentation in the PR and weakens regression
   protection.
3. **Separate follow-up PRs:** split runtime, test, and documentation work into
   separate PRs. This creates integration and review overhead for findings
   that share state and recovery behavior, and does not match the request to
   complete and push the PR response.

## Workstreams

1. **State, curator, receipts, and pipeline recovery:** retain durable quota and
   receipt invariants; make interrupted revisions, receipts, batches, run
   drains, and publication recoverable without repeating external effects.
2. **Domain maintenance, policy, and registration:** preserve last-good
   observations, apply authenticated source/evidence changes atomically, and
   validate discovery and candidate shapes before materialization.
3. **Batch validation and legacy effect fences:** use the same dependency
   components when planning and validating; preserve fail-closed control checks
   while reconciling verified merges and uncertain effects.
4. **Model-selection compatibility and public history:** keep public v1
   projections valid, make changelog output bounded and truthful, and preserve
   fetched status across UI redraws.
5. **Advisory and tests/docs:** keep response reads inside the legacy effect
   fence, align test fixtures and assertions with the contracts they claim to
   test, and correct affected documentation.

## Review inventory and disposition

The authoritative inputs are the CodeRabbit review on PR #18:

- Review `6204452390`, submitted for HEAD
  `ab0442d7f9df643c94e5f022141f25581d00a9ee`: 35 finding markers.
- Follow-up comment `7441622879`: 31 overflow finding markers.
- Follow-up comment `7441623197`: 4 overflow finding markers.

These are review-body findings, not GitHub inline threads; GitHub exposes no
per-finding resolved state for them. All 70 markers are in scope for
verification. The prior Japanese assessment attached to this request is the
triage checklist: verified behavior findings, test-only findings, and
documentation findings are included; duplicates share one implementation and
regression test. In particular, receipt lookup over 100 comments, source/evidence
cohort refresh, legacy post-merge fencing, and canceled-run draining each have
overlapping follow-ups and will not be implemented twice.

The one explicitly unresolved behavior finding is the requirement to repeat an
index-page excerpt in the linked page's body. It is excluded until the owner
chooses which document is authoritative evidence. The review's suggestion to
accept an upstream job record without an explicit `run_attempt` is also not
adopted as a runtime relaxation: exact attempt binding remains a security
invariant; its test may only be strengthened to prove the existing workflow
maps the correct event field.

## Constraints and verification

- Keep the checked-in control at `stopped/manual`, epoch 1.
- Use the existing Python standard library and Node built-in test runner; do not
  add dependencies.
- Keep public changelog JSON within the existing 4 MiB portal-fetch limit.
- Require focused RED→GREEN regression tests for behavior changes, then run
  the full unittest suite, Node tests, registry validation, render check, and
  whitespace/diff checks before committing and pushing.
- Work on the already-clean `feature/autonomous-knowledge-pipeline` branch,
  whose current HEAD matches the remote PR head; do not create a second
  checkout of the same branch.

## Open decision retained

The linked-source evidence rule remains unchanged: a registration candidate
must satisfy the current evidence validation. The CodeRabbit finding offers
two incompatible contracts and the project design does not select between
them. Changing it here would silently make a trust-policy decision.
