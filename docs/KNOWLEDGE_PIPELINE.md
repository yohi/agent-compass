# Knowledge pipeline and operator cutover

## Current state: offline only

The checked-in `registry/knowledge-control.json` is `stopped/manual`, epoch 1.
This is the default deny state. The Task 9 implementation did not activate any
writer, change repository settings or Actions Variables, create candidate state,
call an inference provider, merge, or deploy Pages.

The owner-dispatched `offline` mode in
[knowledge-pipeline.yml](../.github/workflows/knowledge-pipeline.yml) runs
validation and mocked pipeline/cutover tests on `master`. It performs no
inference or writes. The assisted/autonomous workflow steps are placeholders
until separate live-acceptance authorization; do not set
`KNOWLEDGE_PIPELINE_MODE` or dispatch those modes as part of this offline
implementation.

Legacy writer workflows are also fenced by the live control. Their existing
provider/free-tier and Owner/evidence checks remain necessary, but are not
sufficient: every legacy GitHub write and inference re-reads the control from
the exact live `master` commit before and after the effect. Missing, malformed,
stale, unreadable, or changed control denies the effect or requires
reconciliation. Changing an Actions Variable alone cannot activate or restore
legacy writers.

## Authority matrix

The control file has exactly these fields:

```json
{
  "schema_version": 1,
  "epoch": 1,
  "writer_authority": "stopped",
  "pipeline_mode": "manual"
}
```

Only the following authority/mode pairs are valid:

| `writer_authority` | `pipeline_mode` | Effect |
| --- | --- | --- |
| `stopped` | `manual` | No legacy or pipeline inference/writes. Monitoring and publication of already committed master content continue. |
| `legacy` | `manual` | Existing maintenance, advisory, controlled adoption, registration and Owner-selected adoption may run only with their original independent gates. |
| `pipeline` | `assisted` | New pipeline may prepare a validated draft batch; it never merges. |
| `pipeline` | `autonomous` | New pipeline may prepare, validate and ordinarily merge policy-bounded batches, then reconcile publication. |

`KNOWLEDGE_ADOPTION_MODE`, free-tier confirmations and
`KNOWLEDGE_PIPELINE_MODE` are additional opt-ins, not authority. The pipeline
mode variable must exactly match the live control. Manual/unset values do not
automatically restore legacy authority.

Every control transition is an ordinary Owner-reviewed change to the canonical
file and increments `epoch`. The live guard reads `master` and the control
blob pinned to that commit using read-only Contents access. It rechecks after
each protected effect. A control change during an in-flight request is not an
atomic cancellation: the post-check detects it and leaves the operation for
reconciliation rather than repeating it.

Curator inference distinguishes pre-effect denial from an unresolved
post-effect result. Neither permits fallback or technical retry; a generic
RECONCILED effect is not proof of a usable curator decision. The reservation
is retained without attempting state writes under invalid control. Across runs,
an outstanding reservation without an authenticated receipt is held, because
the existing state format cannot distinguish an unsent request from an
unreconciled send. This also conservatively holds earlier ambiguous reservations;
no automatic refund, consumption, or replay is permitted. Ordinary provider
failures after a successful post-fence check retain the bounded same-invocation
technical retry.

Curator prompts supply the canonical candidate ID and revision digest explicitly.
Decision fields and enum values must still pass the strict parser; malformed
answers are charged attempts, with only fixed validation reason codes logged.
No model response text is logged or accepted as authority.

A maintenance receipt emitted in an active workflow is pending attestation even
after its maintenance step succeeds. Authentication still requires the exact
completed producing run, successful step, matching bot comment, and log marker.
The same-run curate stage reports `PENDING_ATTESTATION` and does not refetch or
reissue that receipt. A subsequent run on the same trusted master and policy
can recover the receipt and prepare a batch without repeating the observation.
Maintenance receipts still follow the existing stale-master recovery rules.
Curator receipts likewise require a completed producing run. Across master
changes, the original curator receipt is authenticated against its exact
issuer commit, independently reconstructed committed policy/workflow identity,
original bot comment and successful attestation log, candidate revision,
evidence, epoch and durable reservation/route. If current context, policy,
workflow and evidence match, the original issuer is retained in the scoped
candidate binding; batch preparation uses the current master and current
domain assessment. Batch validation independently checks the compatibility.
If context or policy changed, a single historical reserved effect can be
settled as consumed without refund or applying its verdict, revision or
evidence requests. A later ordinary invocation can re-evaluate low/moderate
ADOPT or NEED_EVIDENCE under existing attempt/recovery and quota limits.
Other historical verdicts, ambiguous effects and partial operations remain
held for owner disposition. Historical context is attested, not reconstructed
as current evidence. No stale decision authorizes a batch.

## Curator runtime quota and nightly schedule (#64)

The live pipeline resolves repository Variables
`KNOWLEDGE_CURATOR_DAILY_LIMIT` and `KNOWLEDGE_CURATOR_MONTHLY_LIMIT`
from the trusted job environment. Missing/empty values (GitHub expands
unset Variables to empty strings) use 10 and 300 respectively. Nonempty
values must be canonical positive ASCII decimal integers: daily 1–30,
monthly 1–300, daily no greater than monthly. Invalid configuration stops
the live invocation before building providers or issuing inference. Each
stage logs the effective limits as `KNOWLEDGE_CURATOR_QUOTA`, without
credentials. The job environment supplies the same limits to both stages;
changes affect subsequent jobs, not existing reservations.

These are shared UTC-day/month reservation ceilings across Curator routes,
including retries and evidence/confirmation calls. Lowering a limit does
not invalidate existing durable counters: new reservations stop at the
configured limit while the State reader accepts counters up to the separate
structural ceilings 30/300. The existing 15-second spacing, per-candidate
four-attempt cap, blocked routes, reconciliation flags, no refunds/replay,
Control fence and free-only provider requirements remain unchanged.
The legacy advisory registry and migration input bounds remain 10/300;
Operational Advisory has its own independent limits.

No higher quota is enabled by merging this implementation. The Owner must
separately confirm actual free provider limits and shared account usage
before setting a higher daily limit (pilot candidate 30/300). Variables
do not authorize paid routes. Never downgrade to a reader enforcing the
old structural daily ceiling of 10 while saved counters exceed it, even
if the Variable is reduced to 10. Stop and drain, preserve all reservations,
and verify old-reader compatibility of the complete State at the actual
rollback boundary. A verified natural UTC rollover using the compatible
reader may bring counters within the old bound; no direct State edits,
forced rollover or reset. Legacy restoration requires its existing
ledger transfer and reconciliation proof.

### Shared workflow runtime budget

The `curate` job has a 90-minute hard timeout. It initializes one monotonic
deadline at job start and passes that absolute deadline through the runner
environment to both Maintenance and Curate; Curate never resets the budget.
New processing stops at 70 minutes, retaining the final 20 minutes for
authenticated receipt recovery and safe completion. A new inference is admitted
only when its bounded 180-second provider request, 15-second spacing and
120-second receipt operation fit before the soft cutoff. The existing one-shot
technical fallback is checked independently before its reservation. GitHub
requests are bounded at 60 seconds (120 seconds for the longest fetch); trusted
CI validation observes status without polling. Publication build and Git fetch
operations are bounded at 600 and 120 seconds respectively. Batch preparation
or publication is not started unless the full 20-minute finalization reserve
remains; pending historical reconciliation and optional Operational Advisory
also defer when their bounded work does not fit.

Planned stops report `TIME_BUDGET_DEFERRED`, bounded counts and up to 100
candidate identities in the ordinary summary and operation-status records, and exit
successfully after emitting API metrics and the normal attestation end marker.
Unprocessed candidates already in State retain their identity and recovery
progress. When a stop occurs while processing newly observed maintenance entries,
the complete candidate records in the unprocessed suffix are committed to State
with their existing lifecycle state before the deferral is reported. The next
normal run requeues these State-backed candidates; recovery does not depend on
rediscovering the same IDs from a later source snapshot. Other `stage="all"` work
candidates in an unprocessed suffix are committed to State before a time-budget
deferral is reported, both when the curator returns a deferral and when a prior
curator attempt requires finalization reserve before another inference can start.
A `VALIDATED` maintenance candidate saved this way causes its source to be
selected for the next normal observation; the fresh observation and existing
receipt checks still gate maintenance. Existing source eligibility,
runtime-budget and authority fences continue to apply.
This status does not mask control, API, quota, State or uncertain-effect failures.
The budget grants no authority, does not interrupt a started inference, and does
not settle, delete or refund reservations for sent or uncertain requests.
Confirmed-unsent requests may be released by restoring the exact pre-reservation
State, which removes the new reservation and its quota increment; if restoration
cannot be confirmed, the reservation remains unresolved. Receipt authentication
and canceled-run evidence requirements are unchanged.

The nominal JST schedule is Monitor 02:47, Knowledge Pipeline 03:47,
Portal Health 05:23 (UTC 17:47, 18:47, 20:23 on the preceding day).
The Knowledge Pipeline nightly schedule, Pages, and Portal Health schedules
are unchanged. The maintenance, advisory and auto-adoption legacy workflows
are Owner-dispatch only; their former schedules and the advisory-completion
auto-adoption trigger are removed. The one-hour monitor interval
and nightly window reduce development/master contention but do not prove
monitor completion or eliminate stale batches. Existing shared writer
serialization, CI/receipt/merge checks, event-triggered publication and
health checks, and next-run recovery remain authoritative. Check active
batches, live writer state and possible old/new schedule overlap before
merging; do not replay work or reset quota to compensate for a schedule
change. CI and publication may still require a later scheduled run.

CircleCI scheduler admission validates the trusted GitHub Run `created_at`
against the exact UTC slot and its 30-minute dispatch window, then permits
first maintenance admission only until the next daily slot begins. Job start
time does not invalidate a Run accepted in its own slot; the existing
same-Run, same-attempt maintenance-to-curate handoff remains required.

### Manual legacy recovery order

Removing the legacy schedules does not change the Knowledge Pipeline schedule
or authorize legacy effects. Do not transition directly from
`pipeline/assisted` or `pipeline/autonomous` to `legacy/manual`; treat that as
a rollback and follow [Stop, drain, and reconcile](#stop-drain-and-reconcile)
and [Separately authorized activation and rollback](#separately-authorized-activation-and-rollback).
In brief, the Human Owner must explicitly authorize the stop, commit a higher
epoch `stopped/manual` control, drain active and queued writer runs, wait for
terminal status, and reconcile effects, reservations, quota, candidate and
receipt state, merges, publication, and the existing legacy-ledger transfer
proof. Unknown quota or ambiguous effects remain held, not presumed unused or
safe to replay. Only after that reconciliation and a separate explicit Owner
approval may a newer epoch commit `legacy/manual`. If the live control is
already `legacy/manual` through this approved process, do not repeat the
transition; still verify the live control and all workflow gates before use.
Changing Actions Variables alone cannot grant Writer Authority.

When an explicitly authorized recovery needs the legacy path, use the
repository Owner's `workflow_dispatch` on `master` in this order, waiting for
each run to finish and inspecting its summary before proceeding:

1. **Maintain knowledge candidates** to refresh observations and prepare
   candidate proposals.
2. **Independent adoption advisory**, optionally naming the exact candidate
   PR, to post advice only.
3. **Controlled auto adoption** only if the Owner separately authorizes that
   policy-bounded operation and its existing adoption-mode/evidence gates pass.
   This step is optional; it is never launched automatically after advisory.

The shared non-cancelling writer lock serializes these runs but does not drain
writers, reconcile effects, or grant authority; it does not chain or authorize
them. A failed or ambiguous run requires canonical state/effect reconciliation
before any retry. Restore or activate another control mode only through a
separately Owner-approved control transition.

## Evidence-bound practice extraction

The maintenance stage can use the existing Gemini free-tier configuration to
classify a bounded, normalized chunk of a registered source and extract
unadopted practice candidates. It reuses the stage's source observation;
the curate stage does not fetch that source a second time in the same run.
At most one selected source advances one extraction stage per maintenance
run; selection rotates by UTC day among the selected sources that can actually
start or resume extraction. Completed unchanged snapshots and held migrated
cursors do not consume the extraction selection; the same start/resume rules
are reused without writing a cursor or reserving quota during selection. Pending
extraction may use one extra non-protective revalidation slot. Saved semantic
candidates allocate their complete primary/evidence source sets together within
the existing fetch budget, reusing due selections and preserving protective,
reserved routine, and pending extraction selections. If the complete group does
not fit or its observed evidence fails verification, the binding remains held;
Curate never fetches missing source documents.
`GEMINI_API_KEY` and `GEMINI_FREE_TIER_CONFIRMED=true` are both required;
otherwise only extraction is disabled. Offline and pull-request tests do not
call Gemini. These flags do not grant writer authority.

Extraction work is identified by source ID, snapshot SHA-256, Unicode chunk
range and stage. An existing state tree is read without reinitialization.
Each request consumes a durable, fenced reservation before inference; failed
or interrupted attempts are not refunded. Budgets retain the Pacific-day
50/10/5/5 role caps, at most 70 combined requests, configured lower role caps,
and at least the configured 15-second spacing. A primary analysis 404, or a
503 after its single separately reserved retry at least 30 seconds later on
the same Pacific day, may use the separately capped alternate route. Auth and
quota failures never use an alternate. No paid fallback is used.
Where migrated usage has no trustworthy role attribution, it is conservatively
charged against every role for that Pacific day. An interrupted in-flight
request holds additional extraction reservations for that day.

Progress preserves migrated cursors and pending legacy proposals; ambiguous
legacy state is held rather than assumed complete. Completed chunks record
their disposition and reservation; interrupted attempts are retried only under
the applicable reservation and day rules. Changed snapshots retain bounded
prior progress instead of modifying existing candidates. Old candidates,
including exhausted ones, are never revived by extraction.

Publisher and practice target are distinct. Each proposed target must already
exist; cross-target claims and general guidance pass conservative literal
scope checks, followed by independent Curator and deterministic Policy
evaluation. These checks are not proof of semantic entailment. Exact
Unicode-codepoint locators are measured against the whole normalized snapshot,
and both snapshot and excerpt hashes are rechecked. Extracted candidates are
not decisions: authenticated receipts and the existing materialization
validator remain mandatory, and assisted mode never merges automatically.
Source text is untrusted data; no raw model response, source body or secret is
persisted in extraction state. Synthetic offline fixtures in the tests are
not official quotations or provider responses.

## Registration discovery recovery

Saved semantic candidates with missing current context may schedule a `STALE`
registered source for bounded re-observation only when that source is part of
the candidate's complete required evidence group. This is not authority to use
the old snapshot: the full response, final URL, source hash, every Evidence
locator and the current policy/context identity must verify before a binding is
restored. An unrelated stale source is not selected by this recovery path.
Failure or incomplete evidence leaves the candidate held; re-observation alone
does not authenticate a Receipt or authorize inference, adoption or publication.
This exception is limited to semantic candidate-group fitting. It does not
expand ACTIVE/UNVERIFIED extractor eligibility, change an extraction-resume
purpose, or grant the same stale-source recovery to maintenance candidates.

### Bounded source-selection fairness

Maintenance selects at most ten unique source observations per run. Explicit
protective signals remain non-evictable: expired sources, `UNAVAILABLE` or
`WITHDRAWN` sources, and observations indicating conflict, withdrawal or
unavailability. A bare `STALE` state (including a changed-only observation)
is flexible revalidation work, not an inferred emergency. This distinction
changes ordering only; it does not make a stale source eligible for extraction
or relax the exact semantic-group checks above.

Flexible due sources are sorted by priority and source identity, then selected
at evenly spaced positions from a UTC-day-rotated pool. The offset advances by
one position per day, independent of the ten-source ceiling. This prevents a
smaller effective allocation from repeatedly selecting only the same stride
classes in a fixed pool. The opportunity bound applies only while the pool and
priority stay fixed and at least one slot remains available; it is not an
unconditional maximum-wait guarantee. Protective sources are selected before
flexible work. Any remaining capacity retains the existing minimum
non-protective reservation against context-group eviction. If protection fills
all ten slots, routine and context work defer.
Complete saved semantic context groups may replace flexible selections when
they fit; protective selections, pending extraction work and the existing
ten-source ceiling are preserved. Sources serving multiple purposes are fetched
once. Incomplete groups remain held, and unused purpose capacity returns to the
remaining eligible work.
Fetch failure or exhausted time/API budget may defer progress without
manufacturing a new observation or Candidate.

The run summary reports the capacity and unique selected count, counts by
protective revalidation, candidate-context recovery, extraction resume and
routine/aged revalidation, reallocated source identities, due identities not
selected and their known days since last attempt, deferred context candidates,
initially selected Due identities displaced by fitting, and selected
protective source identities. `due_carry` and the summary's all-Due-unselected
IDs use the same post-allocation remainder. Unknown attempt ages remain null.
The summary reports whether protective sources filled every selected slot as
an observed capacity fact; it does not infer that protection was the sole
cause of a deferred candidate. Selection opportunity is not a successful fetch
or Context recovery. These are run-local diagnostics, not a durable fairness
cursor. A successful fetch still must satisfy the existing complete-snapshot,
final-URL, content-hash, Evidence and current Context checks before it can
support any candidate or Receipt.

Maintenance observation is independent of whether an earlier maintenance
receipt can be authenticated. A missing, unavailable or otherwise uncertain
receipt can therefore leave an eligible official source available for a
bounded read and context rebuild, while its uncertainty still blocks a new
maintenance effect for that source. Unknown recovery statuses fail closed as
`UNAVAILABLE`; active BATCHED work remains on its dedicated recovery path.

Discovery gives unfinished saved `SOURCE_REGISTER`, `MODEL_REGISTER` and
`MODEL_LIFECYCLE_UPDATE` candidates a deterministic, UTC-day-rotated selection
opportunity alongside new candidates. Current consumed/curated work and
reserved work receive the earlier priority classes; other unfinished saved
registration candidates and new discoveries also rotate rather than being
permanently starved. Terminal/merged candidates and active BATCHED candidates
are not admitted through this path. The selection is run-local and does not
add a State cursor or schema.

Saved claims are not fetch authority. The provider re-observes each current
official index once, then requires the saved candidate's exact observed
identity, current target scope, allowed same-host URL, complete current
snapshot, Evidence hashes and locators, and dependency closure before exposing
a binding. A proposed URL alone never causes a fetch. Newly discovered
candidates continue through the existing admission path; resuming a saved
candidate does not replace its ID, revision, Evidence, dependencies,
reservation or Receipt. A failed observation or incomplete dependency group
leaves the old State and Receipt intact and the candidate held.

Saved and new discovery share the existing caps: at most 25 selected
candidates, 10 linked-page fetch attempts and 32 MiB of linked-page bytes per
run. Repeated canonical URLs share the run-local fetch result; failed,
redirected and oversized attempts count against the same budget. A
dependency-linked group is bound as a unit, and a partial group does not
become eligible. The same-run schema-1 Handoff retains the exact mandatory
Evidence and registration snapshots, fits dependency groups atomically under
the existing 100-candidate and 32 MiB limits, and adds optional snapshots only
from remaining capacity. Receipt authentication and the existing
materialization validators remain mandatory after handoff.

The historical #72 candidates still lack their exact original Handoff,
source snapshots and complete Receipt payloads. Their individual materialization
causes therefore remain unconfirmed; synthetic registration tests establish
current contracts but do not claim to reproduce those historical inputs.

## Stop, drain, and reconcile

For a separately authorized operational stop:

1. Commit `stopped/manual` with a higher epoch. Do not use an Actions Variable
   change as the stop authority.
2. In Actions, cancel active **and queued** knowledge-writer runs. Inspect all
   legacy writer workflow names as well as the shared
   `agent-compass-knowledge-writer` group; runs created before the shared group
   was deployed may use older groups.
   The Python `drain_writer_runs()` helper is not wired to a workflow or CLI;
   this documented Actions procedure is an operator action, not an invocation
   of that helper.
3. Wait until each run is terminal. Reconcile ambiguous issue/comment writes,
   inference reservations, candidate PR/ref writes, merges and publication
   dispatches against their actual GitHub state. A successful API response is
   not proof that later steps completed.
4. Preserve reservation counts, provider blocks, deduplication identities,
   candidate dispositions and receipts. Unknown quota totals or ambiguous
   effects hold affected inference; never reset or infer unused quota.

The shared writer group serializes maintenance, advisory, auto-adoption,
registration, adoption and the new pipeline, without cancelling an active
writer. Read-only validation, monitoring, portal health and Pages publication
are intentionally independent. Actual provider request starts are serialized
within the process and across writer runs by the shared non-canceling
`agent-compass-knowledge-writer` concurrency group, so the 15-second spacing
contract holds without an additional distributed lock.

## Separately authorized activation and rollback

The following is operational guidance, **not authorization to perform these
steps now**. Live acceptance requires separate explicit Owner approval.

- Retaining the old writers after deploying the gates requires an explicit
  `legacy/manual` control commit plus each old workflow's existing variable,
  free-tier, Owner and evidence checks.
- Assisted activation requires a separate `pipeline/assisted` epoch and matching
  `KNOWLEDGE_PIPELINE_MODE`, quota reconciliation, confirmed-free routes and
  trusted receipt/workflow identity setup. Assisted mode does not merge.
- Autonomous mode requires a further explicit Owner decision and
  `pipeline/autonomous` control epoch; it is not implied by assisted success.
- Rollback remains `stopped/manual` until all active/queued runs are drained,
  external effects reconciled, and new reservations/dispositions are safely
  represented in the legacy ledgers. Only then may the Owner explicitly choose
  a new `legacy/manual` epoch. If transfer or deduplication is uncertain, keep
  affected inference stopped until a verified quota boundary.

Do not change GitHub repository settings or Variables, initialize a state
branch, issue receipts, activate a mode, merge, push, or deploy Pages under the
offline Task 9 authorization.

### Optional CircleCI scheduler

CircleCI is a dispatch-only scheduler; the Knowledge Pipeline still runs on
GitHub Actions `master` under its existing non-cancelling
`agent-compass-knowledge-writer` lock. Adding this integration does not authorize
`pipeline/autonomous`, change quota or trusted-CI requirements, or permit CircleCI
to run pipeline code. The production dispatch workflow in
`.circleci/config.yml` is schedule-only, and the dispatcher rejects
non-scheduled/non-`master` runs. Do not configure or
enable the production schedule as part of this implementation.

The same CircleCI config includes a separate authentication-only workflow. It
runs only for a manually/API-triggered pipeline on `master` with the boolean
pipeline parameter `diagnose_only=true`. A normal manual pipeline (parameter
omitted/false), a scheduled pipeline even if the parameter is true, and any
non-`master` pipeline run neither workflow. This diagnostic calls only the
GitHub App token, repository, workflow, and workflow-run read APIs; it has no
Workflow Dispatch operation. Do not set `diagnose_only` on a schedule trigger.

The diagnostic requests an installation token limited to this repository and
`actions:read` plus implicit/read-only metadata access. A successful result
proves only that the read-only diagnostic scope can inspect the configured
repository and workflow history. It does **not** prove the production
dispatcher has `actions:write`, that a Workflow Dispatch would be authorized,
or that the Knowledge Pipeline can complete. Production permission evidence
must be verified separately by the Owner against the GitHub App configuration
and existing least-privilege authorization; do not broaden the diagnostic token
or use it to send a dispatch.

Only the repository Owner may perform a separately approved cutover:

1. **Confirm authority and readiness.** Verify the live Control epoch/mode,
   repository Variables, quotas and provider free-tier confirmations, receipt
   workflow/issue identity, trusted CI branch protection, and active-batch
   state. Inspect GitHub Actions for queued or active runs in every shared
   writer group. Do not proceed while a writer is queued/running, Control or
   quota evidence is incomplete, a receipt is unresolved, or a batch is
   PREPARED/active/uncertain. Resolve the exact state through existing owner
   procedures; do not edit State or bypass a gate.
2. **Create a narrowly scoped GitHub App.** Create an App whose slug is exactly
   `agent-compass-scheduler` (the workflow actor is
   `agent-compass-scheduler[bot]`, matching the isolated scheduler identity
   already observed in the CircleCI canary). Grant only the Actions permission needed to
   dispatch workflows, install it on `yohi/agent-compass` only, and record its
   App ID and installation ID. GitHub's Actions permission is not scoped to a
   single workflow: document this residual authority and keep the private key
   exclusively in CircleCI. If the App cannot be restricted to this one
   repository or the required permission set is broader than approved, stop.
3. **Authorize CircleCI for this repository only.** Connect the GitHub
   organization/user in CircleCI using the VCS authorization flow, then inspect
   the exact repository and permissions shown by the authorization prompt.
   Authorize only `yohi/agent-compass` and only if the requested VCS/API scope is
   acceptable to the Owner. If CircleCI requests broad organization/account
   access that cannot be limited or independently approved, stop; do not accept
   it merely to make scheduling work.
4. **Create the CircleCI project and schedule.** Select this repository, use the
   default `.circleci/config.yml` on `master`, and configure exactly one daily
   schedule for the `master` branch at 18:47 UTC. CircleCI may start a scheduled
   pipeline up to ten minutes after the requested time; the dispatcher accepts
   only the fixed 18:47 UTC slot during its 30-minute window. Do not add a
   second schedule, branch, or alternate production workflow. A manual
   diagnostic pipeline is separate from this schedule and cannot dispatch the
   Knowledge Pipeline.
5. **Store credentials securely.** Add `GITHUB_APP_ID`,
   `GITHUB_INSTALLATION_ID`, and `GITHUB_APP_PRIVATE_KEY` to the CircleCI
   project environment. Alternatively, use an appropriately restricted
   context only after adding its `context:` entry to the
   `dispatch_knowledge_pipeline` job invocation in `.circleci/config.yml`;
   the checked-in config does not currently attach a context. Restrict access
   to this job. Preserve the private key as a secret, never place it in the
   repository/config, and do not print it during validation. Confirm App and
   installation IDs against GitHub before enabling the schedule.
6. **Check the cutover boundary.** Immediately before switching the source,
   re-check active/queued writer runs and the current slot's GitHub workflow
   history. Require a quiet writer lock and no prior/ambiguous run for the slot.
   If any history query fails, any dispatch may have been accepted, or a slot
   may already have run, stop and reconcile; never retry an ambiguous dispatch.
7. **Switch the source explicitly.** After Owner approval, set repository
   Variable `KNOWLEDGE_PIPELINE_SCHEDULER` to `circleci`. This value gates the
   CircleCI App dispatch; the existing GitHub cron remains checked in but no
   longer starts the autonomous writer. Do not alter `KNOWLEDGE_PIPELINE_MODE`
   or Control as part of scheduler selection. Unset/empty or `github` retains
   the GitHub schedule; unknown values block unattended scheduling. The Owner's
   separately authorized manual workflow dispatch remains independent.
8. **Verify only the first scheduled run.** Confirm the CircleCI pipeline is
   scheduled on `master`, the exact daily slot appears in the GitHub workflow
   title, and the GitHub run actor and triggering actor are
   `agent-compass-scheduler[bot]`. Then confirm the shared lock, exact completed
   workflow/job/step receipt attestation, quota reservation/accounting, trusted
   CI, and active-batch outcomes from their authoritative records. A green
   CircleCI dispatcher alone proves only that GitHub accepted a dispatch; it
   does not prove pipeline completion or successful knowledge work.

**Stop conditions:** broad or unclear CircleCI VCS permissions; wrong App slug,
repository, branch, event, or actor; active/queued writer; history/API
unavailability; slot already used or uncertain; missing/failed receipt,
quota, trusted-CI or batch evidence; or any non-success/ambiguous dispatch.
Keep the existing Control and quota state unchanged, do not rerun the slot, and
ask the Owner to reconcile before continuing.

**Rollback order:** first disable the CircleCI schedule so it cannot create new
dispatches; then wait for and inspect every active/queued writer under the
shared lock. Reconcile any accepted/ambiguous dispatch, receipt, reservation,
quota, and batch state using the existing owner-only procedures. Only after the
writer lock is quiet and all effects are reconciled may the Owner set
`KNOWLEDGE_PIPELINE_SCHEDULER` to `github` (or unset it) to restore the existing
GitHub schedule. If evidence is incomplete or the slot is uncertain, leave
unattended work stopped and do not switch back or retry. Never reset State,
refund/replay quota, remove receipts, or change Control as an automatic rollback.

## Run summaries and recovery

### Owner-authorized abandonment of an unmerged maintenance batch

A failed-CI PREPARED maintenance batch must not be edited, rebased, squash
merged, or adopted against a changed master. If the Owner chooses to abandon
it, close the exact PR **unmerged** and delete its dedicated
`knowledge-batches/<batch-id>` branch. Never recreate that ref or reopen the
retired PR. In Assisted mode, after the corrective master merge, explicitly
dispatch as the repository Owner. This manual dispatch is required in
addition to the abandonment evidence. Maintenance verifies canonical non-merge, divergent
ancestry from the exact old base, absence of the adoption receipt on current
master, the closed unmerged PR's identity and the deleted branch. Only then
does a fenced atomic state update preserve the old batch as `RETIRED` and
return its maintenance candidates to `RECOVERABLE` for current observation.
The old receipt is never current adoption authority. Assisted scheduled runs
cannot retire a batch, even if closure/deletion evidence is present. Open or merged
PRs, incomplete BATCHED rows, unknown evidence, semantic/mixed batches and
conflicting active batch links do not qualify. No automatic PR/ref closure,
deletion or State reset is performed. Review the `batch_retirements` summary;
an unresolved HOLD (abandonment_unproven_or_batch_ineligible) is not proof of
abandonment. Owner intervention remains necessary for an open stale PR or
unknown proof; unrelated safe scheduled work may continue. REPLAN /
REASSESS_REQUIRED is not a substitute for abandonment evidence.
Assisted mode still requires the explicit manual dispatch. A separately
enabled autonomous GitHub schedule or authenticated CircleCI slot may retire
an already closed, branch-deleted maintenance-only PREPARED batch only with
an exact Owner comment on that PR. CircleCI uses the same exact approval
contract; its dispatch event does not reduce that requirement. Autonomous
manual dispatch does not authorize retirement.
The approval body is the exact output of
`knowledge_state.retirement_approval_text(batch, current_master_sha)`, binding
schema, kind, batch ID, old base/head, PR number, current master and epoch.
The adapter verifies the canonical repository Owner account ID, the comment's
OWNER/User identity, no App delegation, no edit, a complete bounded listing
(maximum ten pages), a unique exact match and fresh individual readback.
The comment ID and body digest are persisted in the retirement marker and
validated against its exact identity. Missing, duplicated, edited, stale or
unavailable approval holds the operation. An Owner-bound workflow actor
alone is not approval. Do not post approvals under implementation authority.
Open-PR automatic closure/deletion, semantic/mixed retirement and general
REPLAN / REASSESS_REQUIRED adapter support remain unresolved #42 requirements.
The existing same-epoch condition is unchanged; settle older-epoch obligations
before activation.

### Owner-only semantic stale-batch recovery

Semantic batches cannot use the maintenance abandonment path above. This
recovery is a separate one-shot operation: it preserves the retired batch and
receipt/reservation history, and does not close a PR, delete a branch, infer,
dispatch a provider, create a PR, merge, refund quota, or reset State. A
confirmed `RETIRED` or `ALREADY_RETIRED` result confirms only retirement of the
exact proven batch. It does not include reassessment of the same candidate and
revision, new inference, adoption, or publication. Later ordinary processing
remains subject to the existing evidence, policy, Control, and attempt limits;
retirement does not guarantee that a candidate can be inferred or adopted.

For the #78 Copilot candidate, static evaluation uses the supplied State
snapshot `954997d710f64ecc67e959581d8b4533c7fa0aad` against code at
`aca2860ec92d4b07d1aff54880ad85fa00c7a23f`. It shows that the batch item binds
the consumed technical attempt only. The consumed initial attempt and
`recovery=1` remain. If same-revision next-attempt selection is reached after
retirement, the remaining initial purpose and exhausted technical-recovery
allowance produce `EXHAUSTED` / `attestation_recovery_exhausted` before
inference. This is a static assessment only; no production retirement or
reassessment was performed.

F-081-02's overbroad reservation exclusion is addressed by retiring only the
reservation individually proven by each batch item. This does not resolve
same-revision reassessment. Making that behavior a requirement needs a
separate attempt and evidence contract and explicit Owner approval.

Use this only after inspecting the canonical State and live Control on current
`master` and confirming the exact PREPARED semantic batch, its base/head, PR,
epoch, candidate links, and charged reservations. The repository Owner must
perform these manual steps in order:

1. Close the exact batch PR **unmerged**. Do not close it through this recovery
   workflow.
2. Delete only the dedicated `knowledge-batches/<batch-id>` branch. Do not
   delete or recreate any other ref.
3. Post the exact fresh approval text generated by
   `knowledge_state.semantic_recovery_approval_text(batch, current_master_sha)`
   as an unedited Owner comment on that PR. The adapter verifies the Owner
   identity, exact text and batch/current-master identity; a workflow actor
   alone is not approval.
4. Re-read current `master`, State, Control and the PR. Confirm that the PR is
   still closed/unmerged, the dedicated branch is absent, there is no active
   conflicting batch link, and all six identities below still match. Stop if
   master or Control epoch changed after approval; obtain a new approval bound
   to the new current master rather than reusing the old comment.
5. On the **Knowledge pipeline** workflow, select branch `master` and dispatch
   mode `recover-semantic`, supplying the exact values:

   | Input | Value |
   | --- | --- |
   | `batch_id` | Exact State batch ID (64 lowercase hex characters) |
   | `base_sha` | Exact prepared batch base SHA |
   | `head_sha` | Exact prepared batch head SHA |
   | `pr_number` | Exact closed, unmerged PR number |
   | `control_epoch` | Exact prepared batch Control epoch |
   | `master_sha` | Current full `master` SHA bound into the Owner approval |

   The job is limited to repository Owner `workflow_dispatch`, matches the
   configured assisted/autonomous Control mode, and uses a non-cancelling
   writer lock. It only verifies proof and attempts the fenced State update.
   Dispatch it once; do not retry a `HOLD`, `DENIED`, or uncertain result until
   State and all external proof have been re-read and reconciled.
6. Inspect the run summary and canonical State. Continue only after a
   confirmed `RETIRED` or idempotent `ALREADY_RETIRED` result. A later ordinary
   Owner-assisted Knowledge pipeline dispatch is separate from retirement and
   remains subject to ordinary Control, evidence, and attempt limits. It does
   not imply same-revision reassessment, inference, adoption, or publication.

Malformed or mismatched inputs, stale master/epoch, missing or duplicated
approval, open/merged PR, present or unverifiable branch, incomplete batch,
maintenance/mixed batch, conflicting active links, or a State CAS refusal
confirmed before the ref update return `HOLD` without recovery State mutation.
If the ref-update result is unknown, the recovery path performs only a
read-only canonical State readback. An exact matching retirement and candidate
state is reported as `STATE_REFLECTED`, not as retirement success; this status
also requires a fresh post-write Control read matching the original fence. If
that Control read, the State readback, or an exact comparison is unavailable,
the result is `STATE_WRITE_UNCERTAIN`, even if some State fields appear to
match. Neither status authorizes a retry or compensating write. Re-read and
reconcile State, Control and all external proof before any separately approved
dispatch. Never use this path to reuse the old receipt as current authority or
to bypass existing quota, evidence, publication, CI, or merge requirements.

### Assisted settlement after an Owner merge

A normally merged PREPARED batch is reconciled before new knowledge work.
The live control/epoch and State CAS fence stay pinned to the current master,
even when a later software correction advanced master beyond the batch merge.
The canonical merge proof must bind the original base, head, complete tree,
adoption receipt and candidate revisions. Candidates become MERGED only after
that proof; no automatic merge or LLM call is needed for settlement.

For PUBLISHED, the assisted path reads the exact successful push Pages run,
its unexpired manifest artifact (archive digest and run/attempt identity), and
the successful portal-health job's exact upstream artifact/HTTP verification
evidence. The Pages and health workflows and verifier must be unchanged from
the merge to the current master. It never dispatches Pages for an old SHA or
reconstructs history using current Variables. Missing, expired, ambiguous or
changed evidence yields ASSISTED_RECONCILIATION_HOLD; a verified merge remains
MERGED until publication is proven. A subsequent run skips settled PUBLISHED
batches. Artifact retention is seven days; settle promptly. Normal inference
may continue for unrelated work only after settlement succeeds.

### Historical Owner-publication settlement

An Owner's successful manual Pages dispatch is evidence of publication, not
standing authority for a later State write. A pipeline run may settle the
matching `MERGED` batch only when the current master contains its exact
canonical merge, the batch and current runtime share the current Control epoch,
and the existing Control explicitly authorizes autonomous pipeline writes.
The State update uses the current master/runtime fence and a same-HEAD CAS; a
concurrent State or Control change holds settlement for reconciliation.

The historical proof is separate from assisted push recovery. It binds one
successful `workflow_dispatch` Pages run to the repository's numeric Owner
identity, exact master commit and run attempt; verifies both Pages jobs; checks
the unexpired attempt-scoped manifest artifact and every export digest; and
requires the matching successful Portal Health job to attest that exact
artifact and exact published snapshot. Pages, Health and verifier workflow
blobs must remain unchanged from the merge to current master. Missing,
ambiguous, expired, mismatched or unsuccessful evidence fails closed.

Successful settlement records the bounded authenticated evidence identity with
the batch and moves only its proven candidates and batch to `PUBLISHED`.
Replaying that same State proof is idempotent. It never rewrites the original
batch, receipt or merge identity, and never dispatches Pages for the old SHA.
The artifact's seven-day retention remains the deadline for the initial
historical authentication; the stored State proof supports later idempotent
reads after artifact expiry. Manual Pages publication remains a human-operated
publication, not evidence that autonomous Pages dispatch was exercised.

### Owner settlement of a scheduled publication

`reconcile-publication` is a separate Owner-dispatched settlement step; it does
not change the normal pipeline publication path. First merge the approved code
through its ordinary review process. Then, from that new master and current
State, run the read-only `preview-publication-approval` stage with the exact
scheduled Pages and Portal Health run IDs and attempts. Use only the resulting
approval digest for the Owner-only Workflow dispatch. A digest from an earlier
master or State head is stale and must not be reused.

The initial settlement requires the original dispatch intent, current live
Control/master and State CAS, no competing writers, and exact successful
scheduled Pages/Health evidence with the matching artifact and Manifest. The
artifact retention deadline still applies. The saved State keeps the original
dispatch intent separately from the actual published Manifest digest and binds
both to the approval payload. Do not change the batch's original Policy
Identity, create a different publication date/epoch, or settle a different set
of evidence. Merge approval and State settlement are separate Owner decisions;
neither step performs the other.

After a successful settlement, retrying the Owner workflow is read-only and
idempotent only for the exact saved Pages/Health run IDs and attempts. It uses
the authenticated State proof and does not require the artifact to remain
available. A different run or attempt is held, not treated as an equivalent
publication.

Pipeline summaries contain bounded identifiers and fixed reason codes, not
source bodies, prompts, provider responses, secrets or arbitrary exceptions.
Review due/carry source IDs, fetch/suppression/refresh counts, held and ready
candidate IDs, authenticated receipt identities (candidate, kind, issue/comment
IDs, and receipt digest), quota reconciliation status, batch/publication status,
manifest digest and source commit together. `PUBLISHED` requires the exact
expected manifest digest after the committed merge; otherwise treat publication
as pending or held and reconcile without repeating inference or merge. If master
has advanced while a batch is still recorded as `MERGED`, publication remains
read-only unless the current-epoch historical Owner-publication settlement above
authenticates archived evidence. Never redispatch the older merge.

### GitHub API cost and rate-limit diagnostics (#50)

Each live adapter stage emits one `KNOWLEDGE_GITHUB_API_METRICS` JSON line
on stderr, including fixed operation/method categories, attempted calls,
returned/failed calls, deferred calls, last observed numeric quota headers
and rate-limit kind. This includes the REST entry requests for signed log
and manifest downloads, not redirected storage traffic, git fetch or external
source/provider HTTP. Counts represent adapter attempts, not a GitHub billing
meter. Aggregate maintenance and curate separately. No paths, IDs, payloads,
raw headers, tokens or provider data are emitted. The existing manual API
diagnostic remains useful for the shared primary quota before/after a run;
its interval delta cannot by itself attribute requests to the pipeline.

Receipt authentication re-reads the comment, issue and current run on every
authentication. After that fresh run read proves the exact run attempt is
completed, the adapter may reuse previously authenticated attempt evidence.
An uncached jobs page remains a per-authentication snapshot until the unique
expected job and successful step, bounded log slice, and exact Receipt
attestation marker all pass. Only then are the jobs page and log eligible for
cache insertion. A failed Receipt cannot poison a later authentication with
its malformed or non-attesting jobs response, and cannot invalidate evidence
already authenticated by another Receipt. Both cache keys bind the repository,
run ID and attempt; the log key also binds job and step. The per-adapter caches
are bounded to 16 jobs pages / 4 MiB and 8 log slices / 8 MiB. Failed,
incomplete, malformed or non-attesting reads are never cached. A changed run
attempt fails against the fresh run read before reuse.

No cache of mutable receipt pages, negative search results, live refs, current
control or quota is introduced; State reuse is keyed by commit SHA only, as
described below. The deterministic regression fixture
replays ten distinct candidate receipts sharing one completed run attempt:
the current uncached call graph makes 50 adapter attempts (10 each for
comment, issue, run, jobs and step log); the optimized graph makes 32 (10 each
for comment, issue and run, plus one jobs page and one step log), a 36%
fixture reduction with identical authenticated receipt results. This is a
single-endpoint mock/fixture comparison, not production evidence or a
Token-specific rate-limit estimate. The 2026-12-26 production log reports
`workflow_GET` deferrals but does not attribute the successful calls or
Token/resource consumption to this receipt path; the historical production
root cause and end-to-end reduction remain unverified. Use the first normal
Owner-approved run after merge to compare per-stage categories, Token/resource
remaining, and functional outcomes before selecting further optimizations.

Known primary exhaustion, secondary-limit evidence or an unclassified
rate-limit response defers further GitHub effects for the current adapter
stage without automatic retry. Successful response headers are observed
without extra requests. Retry-After and reset are diagnostic hints, not
permission to replay a write. A confirmed rate-limit hold exits nonzero so
the next stage is not launched; existing fence/reconciliation contracts
remain in force. Unknown quota or ordinary API failure is not reported as
exhaustion. Inspect fresh diagnostics before another Owner-approved run.
Secondary remaining is not exposed. An interruption after a write still
requires canonical readback; do not reset state or blindly retry.

### State object and receipt authority reuse (#64, #68)

Run 51883243752 exhausted the primary limit during curate. Three reads of
already-known identities are now avoided within one stage process:

| Reused value | Identity | Invalidation |
| --- | --- | --- |
| Verified State tree and files (2 entries) | commit SHA | A new ref value is a different key. The ref is read on every load. |
| State blob from the local checkout | blob SHA-1, recomputed over the bytes | Absent or mismatched objects are read from the API. |
| Successful receipt authority | configured issue and workflow IDs | Process lifetime only. Failures are not reused. |

Only fully validated trees are retained. Every authentication still reads the
receipt comment, issue and run fresh, and authority is rebound to the live
control and runtime identity on each use. An injected test API disables local
object reads unless a reader is injected too.

An offline replay of the 38 curate State commits of that run, with its 211
State loads and 61 authority lookups, reduced the replayed attempts from 1593
to 513 with an identical final State. The replay covers State and authority
reads only; control, master, comment and run reads are unchanged, and the
production effect is unverified until a normal run after merge.

When authority cannot be read mid-run, curate records
`receipt_authority_unavailable` without calling the curator. Such a failure was
previously reported as `context_invalid`.

### Reliability follow-up (#50, #42, #44)

Run 48467686236 measured 3,903 adapter attempts, including 728 comment GETs,
495 issue GETs and 1,831 receipt/issue/run/jobs/log GETs. The follow-up
separates `receipt_comment_list_GET` from `receipt_comment_detail_GET`; add them
to compare with the former `receipt_comment_GET`. POST category, metric
schema and attempt definition are unchanged. No mutable receipt-list or
negative lookup cache is introduced.

Historical maintenance recovery reads the exact comment and issue once, checks
the pointer digest, and chooses authority from that fresh readback. Candidate,
evidence, context, workflow, run, attempt, job, step and attestation bindings
must still pass. Each new authentication re-reads mutable evidence. Immutable
commit/path workflow blob bindings may be reused in a bounded 32-entry
stage-local cache; failures are not cached. Regression fixtures check two
comment/issue reads reduced to one each for historical authentication and ten
same-commit workflow reads reduced to one. The existing 60/50 fixture is
unchanged. Production savings require a separately approved normal run.
Runtime denial reasons are fixed categories, not raw exception text.

The permanent API diagnostic is owner-only manual dispatch on master, one
GET /rate_limit, read-only, no checkout or retry. The temporary branch-push
exception is not included; retire PR #43 after the integrated workflow is
merged and the Owner approves cleanup.

### Autonomous operations integration (#42, #51, #52)

Code integration is not activation. Existing live Control, Epoch, mode,
required CI, exact tree, receipt authentication and free-tier fences remain
mandatory. No new workflow, provider route, privilege, quota or auto-merge
setting is enabled by this change.

- Before new autonomous curate work, reconcile MERGED and stale PREPARED
  identities whose exact canonical merge is proven. A verified historical
  push publication may settle through the existing exact artifact proof;
  ambiguous historic dispatches or missing evidence hold, never re-dispatch
  old master. Unsettled publication stops new adoption/inference for that
  curate stage. Existing same-base active batch must recover in full with
  the same batch ID before another batch can be prepared. Unmerged stale
  active batches block new autonomous adoption, not unrelated maintenance.
- Trusted successful PR CI is still the only validation authority. Fixed
  CI_NOT_OBSERVED / CI_WAIT / CI_APPROVAL_REQUIRED / CI_FAILURE /
  CI_TERMINAL_NON_SUCCESS / CI_EVIDENCE_UNAVAILABLE reasons distinguish
  observations without granting authority. Do not replace required PR
  checks with a dispatch on master, fabricate check results, auto-approve
  untrusted workflows, or weaken branch protection. A trusted bot PR CI
  initiation/approval path and its actual branch-protection/permission
  behavior remain activation blockers; this PR does not add a token or App.
- Publication recovery uses the durable existing intent and canonical
  reconciliation. At most two dispatch attempts per merge identity are
  permitted, and the second requires the existing terminal-proof contract.
  Further verified reads may settle an already published result but never
  issue a third POST. No automatic workflow rerun, polling loop or sleep
  is introduced; the normal schedule is the bounded retry cadence.
- `KNOWLEDGE_OPERATION_STATUS` is a separate fixed-code JSON diagnostic
  (stderr) alongside existing metrics; no raw source/PR/log/exception content.
  Normal operations and known failures use deterministic decisions.
  `validate_operation_advice` is a strict offline interface for an optional
  LLM advisory; it cannot create authority or invoke actions. Live LLM
  operational inference is intentionally not connected to the semantic
  curator quota/reservation ledger: a dedicated free-only bounded reservation
  contract must be approved/implemented before that route can run.
  Owner-required is an outstanding decision, not proof of Owner intervention.
  No separate always-on service is introduced.

Before separately approving autonomous activation, settle all outstanding
batches/reservations, verify real trusted CI and branch protection, drain
writers, confirm free-only routes and quota, and separately authorize the
control epoch/mode/Variables change and live E2E test. Semantic adoption,
autonomous merge/publication, approved scheduled retirement and actual LLM
operational advice remain unproven in production. Keep #42/#51/#52 open.

Offline verification:

```sh
python compass.py validate
python -m unittest discover -s tests -p 'test_knowledge_pipeline.py' -v
python -m unittest discover -s tests -p 'test_knowledge_cutover.py' -v
```

Passing offline tests establish only the mocked contract. They do not establish
live GitHub permissions, provider billing/free-tier access, receipt-log
visibility, branch protection, deployment, or public HTTP reachability.

### Optional autonomous operational completion adapters (#42, #51, #52)

These adapters are inactive in Assisted mode. Merging the implementation does
not authorize activation, credential provisioning, branch protection changes,
production dispatch or retirement. The existing control/epoch, receipt,
required CI, exact merge and publication fences remain authoritative.

- For unattended ordinary PR CI, separately approve and install a dedicated
  GitHub App on this repository only, with Pull requests: write (metadata
  read implicit), no Contents write, Actions write, Checks write or bypass.
  Configure `KNOWLEDGE_BATCH_APP_CLIENT_ID`, secret
  `KNOWLEDGE_BATCH_APP_PRIVATE_KEY` and opt-in variable
  `KNOWLEDGE_BATCH_APP_CI=true`. Only the normal batch PR creation POST uses
  the short-lived token; receipt comments, refs, merge and publication retain
  their existing credentials and checks. Missing enabled credentials fail
  closed; do not substitute a synthetic check or approve untrusted workflows.
  The real installation and required checks must be proven before activation.
  Trusted CI reads the effective active master branch rules via
  GET /repos/yohi/agent-compass/rules/branches/master (Metadata read; no
  Administration grant). Before activation, the Owner must separately
  configure the active master Ruleset to require pull requests and the
  `test` status check from GitHub Actions (integration ID 15368); keep normal
  merge commits allowed and no bypass actors. All applicable required
  status checks are combined, preserving source integration IDs. Missing
  or unbound trusted test, conflicting sources, incomplete/failed rule
  reads, or unsuccessful required checks hold adoption. The ordinary PR
  workflow/run/job and exact head/base/tree/receipt proofs remain mandatory;
  rules and checks are freshly read before merge as well. Classic branch
  protection is not the source of this adapter's Ruleset evidence; GitHub
  still enforces its applicable server-side rules. No repository settings
  change is performed by this code. Live read with the Workflow token and
  ordinary App-created batch PR CI/merge remain separate acceptance gates.
- For ambiguous operational HOLD, configure a dedicated free-only OpenRouter
  credential `KNOWLEDGE_OPERATION_OPENROUTER_KEY` (not the semantic curator key),
  an exact free model `KNOWLEDGE_OPERATION_OPENROUTER_MODEL`, explicit
  `KNOWLEDGE_OPERATION_FREE_TIER_CONFIRMED=true` and
  `KNOWLEDGE_OPERATION_ADVICE_ENABLED=true`. Zero-price catalog and zero-price
  routing, no paid fallback, 1 request per UTC day / 10 per UTC month, no rerun
  replay, and a durable CAS reservation before inference are enforced. A
  RESERVED record survives ambiguous failure and blocks further advice/drain
  until explicitly reconciled; never erase it or reset quota. Normal outcomes do not call the
  model. The only model decision here is HOLD versus OWNER_REQUIRED, not a
  command, permission or direct effect. The fixed owner-intervention-requested
  diagnostic and Actions warning are notification signals, not proof of
  actual Owner interventions or delivery outside Actions.
- Stale PREPARED batch diagnosis can read current context and report
  REASSESS_REQUIRED without treating old receipts as fresh. Unknown evidence
  is HOLD. Open PR closure/deletion and semantic/mixed retirement remain
  separately authorized requirements, not automatic operations. Existing
  maintenance-only retirement and same-base recovery are unchanged.

No live free route, App installation, autonomous merge/publication, or semantic
adoption is established by offline tests alone. Verify actual provider quota,
trusted CI, all pending reservations/batches, drain and stop/rollback before
any separately approved production activation.

### Owner settlement of uncertain operational reservations

An ambiguous operational inference leaves the charged reservation RESERVED.
It remains held even when Advice is disabled. To settle it, first obtain
separate Owner authorization, stop with a higher-epoch stopped/manual control
commit, cancel active/queued writers and wait for them to become terminal as
described above. Complete reservation settlement before declaring drain
successful. Read the exact
RESERVED row from canonical state/meta.json at the current State ref (read
only); calculate its SHA-256 using
`knowledge_state.operational_reservation_id(row)` from trusted current code.
As Owner, manually dispatch the Knowledge pipeline on master with mode
`reconcile-operational` and that exact reservation_id. The dedicated job shares
the writer lock and has no provider secrets. It verifies both Owner identities
via GitHub, stopped live control, historical autonomous control and epoch at
the reserved master, terminal run/attempt and date, complete active-run
listings, and State CAS/readback. Other active runs (even unrelated CI) defer
this settlement rather than being cancelled or assumed safe. Missing or
conflicting proof is HOLD; do not retry inference. Repeat only the same
explicitly authorized settlement if its write response was lost.

Settlement records CHARGED_UNKNOWN, not successful inference: the original
reservation, quota charge, Owner run and terminal evidence remain in
operational_reconciliations even after later reservations. No refund, provider
request or other State change is authorized. The same reservation ID is
idempotent. Drain still requires all other obligations reconciled; settlement
is not rollback authorization. The optional operational_budget and
operational_reconciliations fields are absent on older trees; downgrade to a
reader that cannot validate them is not safe without a separately authorized
compatibility/settlement plan. Actual stopped-mode settlement, provider quota,
and transition/rollback proof remain live acceptance conditions.

Transient GitHub API exceptions escaping the main stage still use the existing
bounded diagnostic and HOLD path; advisory inference on that path is deferred
(F-002). Rate-limit stops and original failure diagnostics remain unchanged.
