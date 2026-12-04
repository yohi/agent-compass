# Autonomous Knowledge Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Do not automatically start new review/correction tasks; Owner approval controls execution scope. This commit is documentation only.

**Goal:** Autonomous official-evidence knowledge maintenance across practices, models, sources, lifecycle, model selection and public changelog.

**Architecture:** Typed candidates in a data-only Git branch, independent curator, deterministic domain adapters/policy and a single trusted batch adoption/merge route. Reuse existing provider quotas, validators and Pages exports; migrate without dual writers.

**Tech Stack:** Python >=3.11 standard library (Actions 3.12), unittest, Node built-in test runner, GitHub Actions/Git data, static JA/EN HTML/CSS/JS.

**Spec:** docs/superpowers/specs/2026-12-04-autonomous-knowledge-pipeline-design.md (R0.1.1); baseline 2a34a53ca1a073d4bac07a1466474382ef5ed8c4.

## Global Constraints

- No product changes before separate implementation approval. No live inference, state branch creation, GitHub settings/variables, activation, merge or Pages deployment unless separately authorized.
- Existing instructions in AGENTS.md remain normative until scoped replacement is approved/implemented. No source/candidate/PR code execution, raw transcripts/documents, secrets, paid routes, new dependencies, external DB or trust-root expansion.
- Default manual; assisted never merges; autonomous only explicit Owner policy. No overlapping legacy writers. Keep existing quota reservations and free-tier gates: Gemini 70/day Pacific (50/10/5/5); curator 10/day, 300/month UTC; >=15s interval. NVIDIA manual prototype only.
- Candidate recovery: 1 technical additional response, 1 evidence expansion, 1 revision + final confirmation, max 4 total curator reservations per candidate; 1 deterministic batch regeneration; no review shopping. New revision does not reset counter.
- Batch <=25 items, 1 per run; dependency components atomic; no forced merge/check bypass. Preserve prior digests, exact evidence, no invented local evaluation, no auto standing instructions/permission changes.
- Model Selection max age 90 days, ranking disabled, evaluations empty, exact model/task/operational constraints, abstain if evidence missing/unavailable/stale.
- No self-referential receipt or build-time fake update dates. Changelog no LLM. Preserve existing CLI/API/Skills/manifest behavior; test additive changes.
- Each task: RED -> minimal implementation -> GREEN -> scoped commit. Full test at integrated checkpoint. No independent reviewer per task required by this plan; report any observed blockers, stop on unapproved scope. Task sequence below is a plan, not authorization.

## File map / interfaces

New proposed Python modules at root to match existing layout:
- knowledge_types.py: Candidate/Revision/Disposition/BatchPlan typed records, canonical encoding, strict validation. Candidate represented as validated dict (TypedDict plus runtime checks), no arbitrary patches.
- knowledge_state.py: Store and GitStateBackend, immutable state commits, reservation and receipt reconciliation.
- knowledge_curator.py: normalized curator envelope, provider adapter and bounded state machine.
- knowledge_policy.py: pure decision and dependency grouping.
- knowledge_domains.py: practice/source/model/lifecycle/selection typed planners calling existing validators.
- knowledge_batch.py: allowlisted aggregate diff, receipt, trusted validation/merge adapter.
- knowledge_changelog.py: trusted Git first-parent history and public export.
- knowledge_pipeline.py: orchestrator and mode gates, summary, migration/cutover.
- registry/knowledge-policy.json: explicit bounded policy; trusted trust anchors existing discovery config and scoped selection allowlist; do not allow candidate edits.
- .github/workflows/knowledge-pipeline.yml and validate-knowledge-batch.yml: disabled-by-default orchestration and trusted validation; update existing workflow gates on approved cutover implementation.
- web/changelog.html, web/changelog.js plus existing index/app/style; build_site.py, agent_exports.py, check_portal.py, existing portal tests and docs.
- Modify existing advisory.py, maintenance.py, adoption.py, auto_adoption.py, registration.py, model_selection.py and relevant validators only where reuse/adapter extraction or compatibility requires. No broad rewrite.

Interfaces use JSON-serializable validated dictionaries and pure functions wherever possible. Names below are new planned symbols, not claims they currently exist. Store.load() -> (head, state), Store.commit(expected_head, state) -> head; injected transport/fetch/clock/GitHub endpoints in tests. Domain context contains registries, exact master, trusted source snapshots and policy; no secrets. Domain materialization returns canonical file mapping path -> bytes (plus generated docs); never executes model content.

## Review Focus

1. Crash between reservation, inference, comment/commit or merge and state save: exact reconciliation, no double call or adoption (T2/T5/T9).
2. Malformed successful response vs semantic REJECT/OWNER_REQUIRED: bounded recovery only technical, exact revision confirmation (T1/T3).
3. Partial source excerpt, hostile redirects, false lifecycle and conflicting evidence: hold affected component, allow independent safe changes (T4/T6/T7).
4. Concurrent master/ref changes, required checks and legacy writer overlap: fail closed on mutation, no force or approval bypass (T2/T5/T9).
5. Rebuild/shallow history, stale prepared receipt, HTML injection and publication failure: truthful history, safe rendering, separate publication recovery (T8/T9).

## Task 1 — Typed candidate and independent response reliability (S1 foundation)

Files: create knowledge_types.py, knowledge_curator.py, tests/test_knowledge_types.py, tests/test_knowledge_curator.py; modify advisory.py for reusable pure provider parsing (preserve legacy semantics unless new mode selected).
Interfaces: canonical(value)->bytes; revision_digest(candidate)->str; validate_candidate(value)->dict; parse_decisions(raw, requested: list[dict])->list[dict]. Return program-owned TECHNICAL_ERROR for malformed envelope at orchestrator boundary, never fake semantic verdict.
- [ ] RED: implement tests in named modules; fixtures from synthetic candidates only:
```python
# assertions inside fixture-backed unittest methods
self.assertEqual(len(revision_digest(candidate)), 64)
self.assertNotEqual(revision_digest(candidate), revision_digest(revised))
self.assertEqual(parse_decisions(valid_json, [candidate])[0]["verdict"], "ADOPT")
# malformed envelope / missing or duplicate identity / wrong revision
with self.assertRaises(ValueError):
    parse_decisions(bad_json, [candidate])
```
Test reject unknown fields, non-ASCII/unsafe paths, unsupported types, oversized text, invalid hash, duplicated IDs, unknown verdict, decision with arbitrary path/command and REVISE without typed payload. Exact item-count mismatch reproduces answer_items.
- [ ] Run `python -m unittest discover -s tests -p 'test_knowledge*.py' -v`; expected RED due to missing functions.
- [ ] Implement typed shape and strict parser, provider-capability structured output adapter only on supported route, use existing free checks, safe diagnostics; no calls in tests, no legacy live behavior change.
- [ ] Run new tests plus `python -m unittest discover -s tests -p 'test_advisory.py' -v`; expected all pass.
- [ ] Commit scoped files: feat: add typed knowledge candidates and curator response validation.

## Task 2 — Durable state and budget migration (S2)

Files: knowledge_state.py, tests/test_knowledge_state.py; adapter changes maintenance.py/advisory.py only for existing ledger import. Interfaces: Store.load(), Store.commit(expected_head,state), reserve(state,candidate_id,route,now)->reservation, reconcile_legacy(observations,canonical,ledgers)->state. State schema and exact paths from spec.
- [ ] RED tests: assert competing commits from same head reject second without force; invalid tree path/oversize/unknown schema rejects; crash after persisted reservation consumes attempt; duplicate reservation ID cannot trigger new inference; invalid UTC/Pacific day regression fails; imported 70th Gemini or 10th curator reservation denies next; 300th monthly denies; unknown prior attempt not reset; #17 adopted identities map to BP-055..076, closed unadopted not falsely merged; source cursor preserved.
- [ ] Run `python -m unittest discover -s tests -p 'test_knowledge_state.py' -v`; expected RED.
- [ ] Implement data-only Git backend with fast-forward expected-parent and readback, in-memory test backend, canonical per-record state and bounded enumeration. Reuse quota logic, migrate legacy identity/reservations and blocked providers without reset; export read-only migration report, no actual branch creation.
- [ ] Run targeted tests plus existing maintenance/advisory tests; all pass, no network.
- [ ] Commit: feat: add durable candidate state and legacy ledger reconciliation.

## Task 3 — Curator state machine and limited recovery (S1)

Files: knowledge_curator.py, knowledge_types.py, knowledge_state.py, tests/test_knowledge_curator.py. Interfaces: curate(candidate, context, store, provider, fetch_evidence, clock)->dict; advance_state(candidate, result)->dict. Consumes T1/T2; emits READY-precondition CURATED or typed terminal/recoverable state.
- [ ] RED tests: mocked answer_items then valid response -> two reservations; valid REJECT -> exactly one call; ADOPT for old digest cannot approve revision; REVISE -> one final exact confirmation; NEED_EVIDENCE -> one expansion; combined failures max four reservations; quota exhausted no API; same HEAD/terminal candidate rerun no call; one broken batch doesn't contaminate independent valid candidate; no paid fallback; unknown confirmation -> EXHAUSTED/OWNER_REQUIRED as appropriate.
- [ ] Run curator tests; expect RED.
- [ ] Implement resume from durable stages, separate TECHNICAL_ERROR/WAIT_QUOTA from semantic outcomes, no raw response persisted; bounded retry/revision/evidence handling including exact independent confirmation and provider-specific structured support.
- [ ] Run curator, state and existing advisory tests; all pass.
- [ ] Commit: feat: bound technical recovery and candidate-level curation.

## Task 4 — Evidence policy and practice adapter (S3, Best Practices)

Files: knowledge_policy.py, knowledge_domains.py, registry/knowledge-policy.json, tests/test_knowledge_policy.py, tests/test_knowledge_domains.py; reuse compass.py, adoption.py, generator.py. Interfaces: assess(candidate,context)->dict {risk,disposition,reason}; dependency_groups(candidates,canonical)->list[list[dict]]; materialize_group(group,context)->dict[path,bytes]. No write.
- [ ] RED tests: supported low-risk harness/workflow and security strengthening with sufficient excerpt -> READY; incomplete fetch/invalid locator -> not READY; old snapshot/record digest mismatch -> hold; unknown risk and LLM downgrade of permission expansion -> OWNER_REQUIRED; untrusted endpoint -> INVALID; unsupported standing instruction placement -> hold; REVISE exact approval required; duplicate record -> DUPLICATE; independent ready item advances when sibling blocked; cycle/conflicting updates hold only component; add/amend/retire preserve IDs, evidence, local_eval not_verified.
- [ ] Run policy/domain tests; expected RED.
- [ ] Implement hard gates + semantic risk from T3, verified context completeness, typed practice operations with prior digest and deterministic placement; use existing renderer and validators; policy immutable from candidate.
- [ ] Run targeted plus test_adoption.py/test_generator.py/test_compass.py; all pass.
- [ ] Commit: feat: apply evidence-bound candidate risk policy and practice updates.

## Task 5 — Batch planning and trusted adoption (S4)

Files: knowledge_batch.py, tests/test_knowledge_batch.py, .github/workflows/validate-knowledge-batch.yml; reuse auto_adoption.py/adoption.py merge, tree and validation functions. Interfaces: plan_batch(ready,context,limit=25)->dict; prepare_batch(plan,endpoint,store)->dict; validate_batch(plan,base,head,endpoint)->dict; reconcile_merge(batch,endpoint,store)->dict. New workflow read-only trusted code on master; exact batch ID, HEAD/base/run attempt. No actual dispatch/merge in this task.
- [ ] RED tests: 26 independent candidates -> first 25 deterministic; dependency component >25 not split; blocked component omitted, independent eligible selected; path outside registry/docs/receipt rejected; exact tree reconstruction mismatch rejects; pending required check, branch protection denial, head/base change, wrong validation run attempt all block; crash after merge readback produces MERGED without second merge; new base unrelated -> replan and CI but no redundant inference; merge race -> alert no auto rollback.
- [ ] Run batch tests; expected RED.
- [ ] Implement typed aggregate patch from T4, canonical receipt binding exact identities, store BATCHED before side effects, use existing normal merge verification, one bounded deterministic regeneration only. No check status fabrication, arbitrary code or branch protection bypass.
- [ ] Run batch tests plus test_auto_adoption.py/test_adoption.py and local trusted validation fixture; pass.
- [ ] Commit: feat: prepare validated candidate batches and reconcile ordinary merges.

## Task 6 — Source, model and lifecycle adapters (S5/S6)

Files: knowledge_domains.py, discovery.py/registration.py (factor pure functions), registry/knowledge-policy.json, tests/test_knowledge_domains.py, tests/test_knowledge_registration.py. Interfaces: discover_candidates(indexes,observations,canonical)->list[dict]; plan_registration(candidate,context)->dict[path,bytes]; lifecycle candidate uses same materialize_group. Consumes existing trusted index configuration; no model-selected host/path.
- [ ] RED tests: official same-host/path observed link and exact token -> eligible after independent verdict; redirect/unlisted domain/path/cross-publisher -> invalid; mention alone -> lifecycle unknown; explicit scoped GA/deprecated/retired -> recorded; unknown cannot erase known; stale snapshot -> hold; conflicting identity or duplicate URL/target -> no duplicate; source withdrawal retains identity and withholds dependent evidence; related source/model additions atomic; unrelated valid components progress.
- [ ] Run registration tests; expected RED.
- [ ] Implement exact publisher/index and target identity checks using registration.scope_request/plan and safe fetch; typed update/lifecycle provenance; no trust anchor expansion or auto deletion. Preserve existing manual registration contract until cutover.
- [ ] Run tests/test_registration.py and test_intelligence.py plus domain tests via unittest discover; pass.
- [ ] Commit: feat: admit verified official sources and model lifecycle candidates.

## Task 7 — Evidence-first selection adapter (S7)

Files: knowledge_domains.py, model_selection.py, registry/model-selection.json schema only as needed (no real invented records), web/app.js, agent_exports.py and selection Skill/docs, tests/test_knowledge_selection.py, tests/test_model_selection.py, tests/test_model_selection_web.cjs. Interfaces: plan_selection(candidate,context)->dict[path,bytes]; selection source validation against trusted publisher/index and exact registered model; select() existing signature and behavior preserved.
- [ ] RED tests: evidence from approved scoped official recommendation -> CONDITIONAL only exact task/model and confirmed operational constraints; 90-day maximum; refresh only actual reviewed source hash/locator; unavailable/withdrawn/conflicting evidence -> INSUFFICIENT_EVIDENCE (unavailable not withdrawn); return to conditional only after actual revalidation; new model source dependency atomic; source arbitrary domain reject; unsupported task abstain; rankings and nonempty evaluations reject; old manifest/client fixture remains readable, JS matches Python and handles unknown evidence state safely.
- [ ] Run selection Python and Node tests; expect RED.
- [ ] Implement data-scoped allowlist bounded by trusted roots, typed evidence add/update/withdraw and suppression. Keep numerical comparisons disabled and existing exact ID/constraint rules. If additive schema cannot safely maintain existing consumers, stop and report Owner migration choice instead of breaking compatibility.
- [ ] Run `python -m unittest discover -s tests -p 'test*selection*.py' -v` and `node --test tests/test_model_selection_web.cjs`; pass.
- [ ] Commit: feat: automate primary-source model selection evidence lifecycle.

## Task 8 — Changelog and portal metadata (S8/S9, independently testable)

Files: knowledge_changelog.py, web/changelog.html, web/changelog.js, web/index.html, web/app.js, web/style.css, build_site.py, agent_exports.py, check_portal.py, .github/workflows/pages.yml (full trusted checkout), tests/test_knowledge_changelog.py, tests/test_site.py, tests/test_agent_exports.py, tests/test_web.cjs, tests/test_changelog_web.cjs, docs/PORTAL.md. Interfaces: history(repo_path,head,strict=True)->dict; snapshot_metadata(history,registry_sha256,selection_sha256,head)->dict; export uses build(output) existing entry with trusted Git metadata injection. Public paths changelog.html, api/v1/changelog.json. No inference.
- [ ] RED tests with local synthetic Git ancestry: root inventory vs actual addition; first-parent merge adds 22 not 44, update/retirement/withdrawal and source inspection-only labels; same commit two builds identical history; shallow/missing parents strict fail or explicit incomplete preview; stale prepared receipt never counts unmerged PR; unreleased software remains Unreleased; latest knowledge date unchanged by software rebuild, full hashes and source_commit preserved; malicious markup rendered text, invalid URL not clickable; manifest digest tamper fails HTTP check; bilingual filter and keyboard navigation.
- [ ] Run `python -m unittest discover -s tests -p 'test_knowledge_changelog.py' -v` and new Node tests; expect RED.
- [ ] Implement first-parent diff from trusted Git objects (no live GitHub requests or raw documents), deterministic typed changes including bootstrap real #4/#17 on available history; known PR link only verified from merge metadata; date label actual merge/commit, no fake publication time. Add static page/filter, top-page latest update/summary and collapsible technical digests, additive JSON and manifest entry, full history Pages checkout, verify new HTML/JSON and existing endpoints. Existing CHANGELOG.md is source for software timeline; preserve Unreleased. Update software changelog for feature, no implied release.
- [ ] Run site/export tests, `node --check web/app.js && node --check web/changelog.js && node --test tests/test_web.cjs tests/test_model_selection_web.cjs tests/test_changelog_web.cjs`, `python build_site.py --output <new-temp-directory>`; pass, inspect rendered page locally where possible. No production deployment.
- [ ] Commit: feat: publish deterministic knowledge changelog and snapshot details.

## Task 9 — Integrated orchestration, cutover gates and verification (S10)

Files: knowledge_pipeline.py, .github/workflows/knowledge-pipeline.yml, existing maintenance/advisory/auto-adopt/register/adopt gates as required, .github/workflows/validate.yml, tests/test_knowledge_pipeline.py, AGENTS.md, README.md, docs/MAINTENANCE.md, docs/ADVISORY.md, docs/AUTO_ADOPTION.md, docs/REGISTRATION.md, docs/MODEL_SELECTION.md, docs/PORTAL.md, CHANGELOG.md. Interfaces: run(mode,store,providers,endpoint,clock)->summary; migration_report(...)->dict; resume(batch,endpoint,store)->dict. Modes manual/assisted/autonomous as spec; legacy writers excluded at activation, observation can continue.
- [ ] RED tests: unset/manual zero inference/write; conflicting legacy mode -> no new writes; assisted never merges; autonomous mocked full official source -> typed ready -> exact CI -> merge -> dispatch -> exact HTTP -> PUBLISHED; no eligible candidate -> truthful summary; unknown budget -> safe hold; crash at each external effect -> reconcile without repetition; deploy fail -> retry publication only; exact manifest mismatch -> not PUBLISHED; exception component does not block independent valid ones; unauthorized trigger/changed policy stops mutation; no raw sensitive state/logs, no paid fallback.
- [ ] Run pipeline tests; expect RED.
- [ ] Implement common scheduler and repository-wide concurrency, explicit free-tier/mode/Owner gates, read-only migration preview, controlled cutover and rollback runbook; preserve existing workflows until enabled, avoid overlapping writes and duplicate quotas. Extend trusted CI checks to all Node tests. Update AGENTS.md to express new bounded authority only; no settings changes or new state branch in offline task. Summaries expose candidate outcomes, exact run/commit/batch IDs and fixed reasons.
- [ ] Run full verification at exact final HEAD: `python compass.py validate`; `python compass.py render --check`; `python -m unittest discover -s tests -v`; `node --check web/app.js`; `node --test tests/*.cjs`; `python build_site.py --output <new-temp-directory>`; `git diff --check`; inspect `git status --short`. All expected PASS, no unexplained generated drift; record actual counts, no fabricated checks.
- [ ] Commit: feat: integrate disabled-by-default autonomous knowledge pipeline and operator controls.

## Task 10 — Owner-authorized live acceptance (HOLD, not part of offline implementation)

Files: no automatic code edits; report real evidence in existing operator docs only if explicitly authorized. Preconditions: completed T1–T9, approved implementation PR merged by Owner, explicit live scope/zero-cost attestation and mode activation authorization. Do not start this task merely because offline tests pass.
- [ ] Owner selects one eligible official source and authorizes free inference/assisted state setup, confirms quota reconciliation and no concurrent legacy writer. Exercise real candidate, verify exact source and result, record actual route/reservations. No paid fallback.
- [ ] Verify assisted candidate and PR/CI without auto merge; Owner decides autonomous mode enablement (separate approval). No fabricated eligible candidate or ad hoc production mutation.
- [ ] After explicit activation, observe actual scheduled run through eligible batch merge, Pages deployment and exact-manifest HTTP verification. Check state/receipt/master/tree and public change history. No eligible source, free route unavailable, or no scheduled run: NOT_RUN/PARTIAL_EVIDENCE, not success. On merge succeeded/deploy failed, retry publication only within authorized scope. Disable/cancel on safety failure.
- [ ] Record evidence and residual risk; stop. No further review loop or additional task without Owner direction.

## Delivery / coverage

Suggested cumulative PRs: (T1–T3) curator/store, (T4–T5) policy/batch, (T6–T7) domain adapters, (T8) portal/history (may run independently), (T9) integration. Each remains disabled by default; no mandatory individual review gates; Owner may choose one cumulative PR instead. T10 is live acceptance, separate explicit authorization. Scope is planned, not approval to implement.
AC-01 T1/T6/T9; AC-02 T1–T3; AC-03 T3–T5; AC-04 T3–T4; AC-05 T6; AC-06 T7; AC-07 T5; AC-08 T2/T3/T5/T9; AC-09 T1–T7/T9; AC-10 T7/T8/T9; AC-11 T5/T8/T9/T10; AC-12 T10 only; AC-13–18 T8/T9. Offline tests do not establish live access or scheduled acceptance.
Completion report: identity/base/head, task outcomes, actual test counts, changes, remaining risk and unapproved actions. Stop at HUMAN_OWNER_DECISION. No automatic implementation/review/merge/live inference or follow-up work.
