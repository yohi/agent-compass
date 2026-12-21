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

## F-080-01: Evidence and operational boundary

The epoch-2/epoch-4 regression uses the pre-fix `master` identity
`c534cab79400a36f5d40043897629ad688ec7c83` and synthetic receipts. It proves
historical issuer authentication and stale classification only; it does not
prove that existing PR #78 can be resumed or that any production run succeeded.
At assessment time PR #78 is open against that same base. After this fix is
merged, `master` will advance and the policy identity will change because it
includes the changed `knowledge_state.py` policy blob. Under the existing
batch-base and policy identity guards, an ordinary run is therefore expected
to HOLD PR #78 rather than adopt or publish it. That is an expected safe
outcome, not a failed historical-authentication test. No production outcome
is asserted.

Any operational disposition of PR #78 and any follow-up task require separate
Human Owner approval. This design change authorizes no resume, rebase,
dispatch, state/control/quota mutation, or other production action.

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
