# Historical Receipt and Publication Test Design

## Intent

Address only the confirmed historical curator receipt authentication defect
tracked by Issue #51 and the two wall-clock-dependent historical publication
tests tracked by Issue #79. Preserve the existing fail-closed publication and
adoption contracts.

## Goals

- Authenticate a valid historical epoch-2 curator receipt using its committed
  historical issuer authority while keeping current adoption authority separate.
- Keep genuine receipt conflicts, missing evidence, and unauthenticated receipts
  on HOLD.
- Make the two historical publication tests deterministic with test-only time
  control and cover both valid and expired evidence.
- Preserve production expiry policy and PR #74 publication evidence unchanged.

## Non-goals and constraints

- Do not grant an old receipt current adoption authority or relax receipt
  authentication.
- Do not change Batch identity, Trusted CI, canonical merge, CAS, control fence,
  quota, free-provider restrictions, or runtime budget.
- Do not modify production expiry logic or PR #74 evidence.
- Do not retire or regenerate a batch, change production state/configuration,
  dispatch workflows, or call providers.
- No commit, push, PR/Issue operation, or merge.

## Approaches

1. **Selected: separate historical issuer authentication from current adoption
   authority.** Rebuild the receipt verifier authority from the committed
   historical control/policy/workflow binding, following the narrow
   `_historical_maintenance_issuer` pattern. Continue to require current
   candidate, revision, evidence, context compatibility, and all existing
   adoption gates independently. Add regression tests for epoch2-to-epoch4
   recovery and invalid historical bindings.
2. **Keep HOLD without a code correction.** This avoids changing the trust
   boundary but leaves the confirmed defect unresolved, so it does not meet the
   requested remediation.

For Issue #79, the selected change is test-only deterministic clock/fixture
control. Production expiry checks and the historical publication evidence stay
untouched; tests must continue to reject expired evidence.

## Verification

Reproduce the current failures before changes; verify historical receipt
authentication and fail-closed cases after the correction; verify valid and
expired publication evidence; then run the full unittest suite, registry
`validate`, registry `render --check`, and `git diff --check`.

## Remaining implementation decisions

Use the smallest test seam already consistent with the codebase. Any historical
authority lookup or binding failure remains unavailable/HOLD; no fallback to
the current epoch or unauthenticated receipt is permitted.
