# PR #18 Remaining CodeRabbit Findings Design

## Intent

Close the ten PR #18 findings previously classified as partial, unresolved, or
intentionally not adopted. The result should make the review contracts explicit
and add regression coverage for the remaining recovery and validation gaps,
without changing live authorization or trusted data.

## Goals

- Apply expired receipt-log refreshes as one authenticated source/evidence
  cohort, and prove the application path rather than only candidate generation.
- Preserve last-good source fields while recording locator-free failed fetches.
- Make publication recovery report an exact already-published merge read-only
  when master has advanced, without redispatching or writing against the new
  master.
- Preserve exact workflow-attempt binding when GitHub omits optional
  `run_attempt` fields from job responses.
- Isolate receipt-digest and policy-identity rejection tests, and assert exact
  event-to-environment mappings.
- Explicitly select and document the index-snapshot evidence contract.

## Non-goals

- Do not activate writers, change `registry/knowledge-control.json`, initialize
  state, call an inference provider, create live receipts, merge, deploy, or
  change repository settings or Actions variables.
- Do not add dependencies, broaden trust roots, or change the public v1 schema.
- Do not push or force-push; delivery remains local unless separately requested.
- Do not add a cross-runner lock for curator requests. Production writer jobs
  already share the repository's non-canceling GitHub Actions concurrency group;
  actual provider send starts remain serialized inside the process.

## Approaches

### Evidence contract

1. **Index snapshot is authoritative (selected):** require the quoted excerpt to
   match the exact normalized, hashed index snapshot used by the candidate. The
   official link remains provenance and scope evidence; linked-page text need
   not repeat the excerpt. Document and test this boundary. This preserves the
   existing trust root and avoids introducing another fetch/normalization
   contract.
2. **Require the linked page to repeat the excerpt:** fetch and validate the
   linked page as additional evidence. This is stricter, but adds another
   source snapshot and can hold candidates whose index excerpt is valid but is
   not repeated verbatim. It changes the evidence trust contract.
3. **Leave the contract undocumented:** no behavior change, but the review
   ambiguity remains. This does not satisfy the requested remediation.

### Recovery and validation

Use the smallest changes at the existing boundaries: exact attempt-specific
GitHub endpoints for run/job verification; canonical-merge and expected-manifest
verification for read-only publication recovery; existing authenticated cohort
application for source/evidence refresh. Retain the shared writer concurrency
group and current provider-send lock rather than adding an unrelated
cross-runner coordination service.

## Design

1. **Evidence authority:** the evidence excerpt is authenticated against the
   candidate's exact normalized source snapshot and its SHA-256. When that
   snapshot comes from a trusted index page, the linked official URL is
   provenance; the linked page body is not a second required copy of the
   excerpt.
2. **Expired receipt logs:** a matching canonical `MERGED` admission for both
   source and evidence may recover the prior admission. The full `refresh_cohort`
   application must update source and its dependent evidence together. Missing,
   prepared, or mismatched proof must not refresh evidence independently.
3. **Locator-free failures:** a failed fetch may create source suppression
   without a locator. Materialization updates the failed-attempt state and
   timestamp while preserving the prior content hash, successful inspection
   dates, and expiry.
4. **Request spacing:** retain the 15-second minimum at actual provider send
   starts. The process lock covers concurrent calls in one process; the shared,
   non-canceling writer concurrency group serializes repository writer jobs.
   Tests must pin both the real-send spacing behavior and the workflow group.
5. **Publication recovery:** after a verified canonical merge, if master has
   advanced and the batch is still recorded as `MERGED`, derive the expected
   manifest for that exact merge SHA and compare it with the observed published
   manifest. A match returns a read-only `PUBLISHED` result; a mismatch or
   unavailable proof holds. Never dispatch Pages for the old SHA or mutate
   state against the advanced master.
6. **Attempt identity:** query the exact run attempt and its jobs through
   attempt-specific endpoints. If `run_attempt` appears in an API response, it
   must equal the event-supplied attempt; if an optional job field is absent,
   the exact endpoint path supplies the attempt boundary. Any present mismatch
   remains a hard rejection.
7. **Test isolation:** create a valid curator result first, then vary only the
   receipt digest or policy identity. For policy identity, recompute the pointer
   digest so rejection cannot be attributed to a stale digest. Assert the
   workflow YAML maps each upstream event expression to its intended
   environment variable.

## Triage mapping

The ten findings from the previous assessment map to the design above as
follows. Findings 15 and 51 share one cohort implementation, but cover distinct
gaps: atomic behavior and end-to-end application coverage.

| Finding | Review source | Design item |
| --- | --- | --- |
| Linked index excerpt vs. linked-page body contract | Review body #12 | 1 — select and document the index snapshot as authoritative |
| Expired receipt-log proof must update source and evidence together | Review body #15 | 2 — preserve source/evidence cohort atomicity |
| Actual provider sends must remain at least 15 seconds apart | Overflow #42 | 4 — retain send lock and shared writer serialization |
| Locator-free fetch failure must record suppression without losing last-good data | Overflow #44 | 3 — preserve last-good fields and record attempt |
| Test expired-log refresh through cohort application | Overflow #51 | 2 — exercise full authenticated `refresh_cohort` materialization |
| Verify publication after master advances when `PUBLISHED` was not persisted | Overflow #54 | 5 — reconcile exact manifest read-only |
| Correct attempt must not fail solely because optional `run_attempt` is omitted | Overflow #56 | 6 — use attempt-specific endpoints; reject present mismatches |
| Receipt-digest mismatch alone must hold the candidate | Overflow #58 | 7 — isolate the digest mismatch in a valid fixture |
| Policy-identity change alone must hold without changing the receipt | Overflow #59 | 7 — recompute the pointer digest and isolate policy mismatch |
| Verify upstream event fields map to the intended environment variables | Overflow #60 | 7 — assert exact workflow expression-to-variable pairs |

## Files and verification boundaries

- `knowledge_domains.py`, `tests/test_knowledge_maintenance.py`: expired-log
  cohort application and locator-free suppression materialization.
- `knowledge_pipeline.py`, `tests/test_knowledge_pipeline.py`: read-only
  reconciliation when publication succeeded but the state marker was not
  persisted before master advanced.
- `auto_adoption.py`, `tests/test_auto_adoption.py`,
  `tests/test_knowledge_cutover.py`: optional response fields with exact
  attempt-endpoint binding and exact event/environment mapping.
- `docs/MODEL_SELECTION.md` and `tests/test_knowledge_registration.py`: state
  the index-snapshot evidence contract and pin the linked-page behavior.
- `tests/test_knowledge_curator.py`, `tests/test_knowledge_cutover.py`: preserve
  actual-send spacing and the shared non-canceling writer serialization
  contract.

All tests must be offline and use fixtures for GitHub/provider interactions.
Behavior changes require focused RED-to-GREEN tests, followed by the full
Python and Node suites, registry validation, render validation, and
`git diff --check`.
