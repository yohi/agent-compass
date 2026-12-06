# Sonar Reliability Gate Remediation Design

## Intent

Fix PR #26's failing SonarCloud Quality Gate without weakening or suppressing
the rule. The failure is `new_reliability_rating` C against a required A,
caused by `javascript:S9383` at `tests/test_changelog_web.cjs:227`.

## Goal and non-goals

- Ensure the changelog test harness awaits asynchronous cleanup on every path,
  including when loading the page script throws synchronously.
- Add a regression test for setup failure and complete global restoration.
- Do not change application behavior, Sonar configuration, workflows, or
  unrelated Sonar findings.

## Constraints

- Keep the existing Node built-in test setup and add no dependency.
- Preserve cleanup's deferred-fetch settlement and terminal-status wait, which
  prevent asynchronous work from leaking across tests.
- Keep all test globals restored before a failed harness setup rejects.

## Approaches

1. **Make harness creation async (chosen):** await cleanup in its catch path,
   and await harness creation at its async test call sites. This preserves the
   current cleanup guarantees and makes the setup failure path observable.
2. **Keep harness synchronous with a separate failure cleanup path:** this
   duplicates cleanup behavior and risks restoring globals before pending work
   settles.
3. **Mark cleanup as intentionally unawaited or suppress its rejection:** this
   silences the diagnostic without guaranteeing cleanup completion, so it
   does not meet the reliability goal.

## Design

Convert `harness` to return a promise, await its `cleanup` function before
rethrowing setup errors, and update its test callers to await construction.
Add a focused regression that forces the page-script load to fail and verifies
that the harness rejects only after its global state has been restored.

Verification is the focused Node test followed by the full Node test suite and
the existing local checks as appropriate. SonarCloud must be rerun by the
normal PR check; local verification is not a substitute for that remote result.
