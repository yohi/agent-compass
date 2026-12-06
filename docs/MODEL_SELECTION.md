# Evidence-first model selection / モデル選択

No Evidence, No Recommendation.

## Scope

The internal `registry/model-selection.json` uses strict schema v2. It retains
the task taxonomy, exact model identities, source metadata, curated evidence,
benchmark-method references and evaluation records. Rankings remain disabled
and `evaluations` must remain empty.

The checked-in v2 registry is an offline migration preview. Its sources and
evidence are `UNVERIFIED`, with null source hashes and evidence locators.
Migration preserves the legacy IDs, dates and paraphrases but does not
fabricate verification or fresh review dates. This preview is not a live
registry migration or an authorization to publish recommendations.

Public consumers retain the exact v1 shape at
`api/v1/model-selection.json`. The shared Python projection removes v2-only
fields, sets public source hashes to null, and publishes only sources that
still satisfy the exact legacy v1 approved-source identity and scope. Evidence
is included only when it belongs to one of those published sources and, for v2
input, the source and evidence are `ACTIVE`, their hashes match, the review
dates match, and the evidence is within its inspection/expiry window.
Discovery-indexed sources remain internal until the public v1 contract is
explicitly extended. As a result, the checked-in preview currently produces
no public evidence.

The static API is an evidence-backed candidate list, not a complete
constraint-aware decision. A known model can remain in the catalog while its
evidence is expired or withheld; that does not make it a recommendation.
`CONDITIONAL` is only a source-supported starting candidate. The caller must
still establish availability, provider/harness compatibility, required
features, access permissions, and budget before selecting it.

## Evidence and maintenance

- Only exact task and model ID matches are considered. A family or provider
  alias does not inherit evidence. A model must map by exact ID and name to a
  registered model target.
- Existing exact approved source roots remain trusted. New sources must come
  from a trusted discovery index, match its publisher/host/path/model scope,
  and use the exact observed official link. A candidate cannot extend a trust
  root by itself.
- `ACTIVE` evidence requires an active source, matching verified source hash,
  a valid locator into the normalized source, an authenticated admission or
  unchanged-cohort refresh, and matching review/inspection dates. Freshness is
  capped at 90 days.
- Evidence excerpts are authenticated against the exact normalized, hashed
  trusted-index snapshot a candidate cites, not against any mirrored body.
  The official linked URL documents provenance and scope; the linked page
  body is not a required second copy of the excerpt.
- Task 6 maintenance receipts are distinct from semantic `ADOPT`. A
  same-hash refresh may advance a source/evidence cohort only after the source
  and retained claims are revalidated together. A failed or unavailable fetch
  does not advance successful inspection dates or imply withdrawal.
- Changed, unavailable, withdrawn, conflicting, or unsupported evidence is
  withheld. Missing prior admission proof requires suppression; restoring a
  recommendation requires independent authenticated re-admission.
- Withheld evidence can remain in an already published static snapshot until
  an authorized suppression is committed and the portal is rebuilt. A
  suppression candidate or failed fetch is not itself evidence of publication
  having changed; do not rely on publication lag as continued authorization.
- The public projection and browser fail closed for unknown or inactive
  evidence. `CONDITIONAL` means only a source-supported starting candidate,
  not measured quality, compatibility, availability, or authorization.
- The caller must explicitly confirm exact model availability, provider and
  harness compatibility, required features, permitted access and budget.
  Unconfirmed constraints mean `INSUFFICIENT_EVIDENCE`.
- No score, weighting, performance ordering, winner, automatic model
  switching, numeric evaluation, external inference or backend is provided.
  Comparison remains `NOT_COMPARABLE`.

The Python CLI and static API snapshot use the same v1 projection and default
to the current UTC day. Python callers, tests and reproducible offline builds
may inject `today_utc`. The browser verifies manifest-listed bytes before use
and rechecks the current UTC day; same-day CLI, API and browser decisions
conform. A cached snapshot cannot add evidence omitted at build time or
retroactively revoke evidence already delivered.

The internal v2 file is still an offline migration preview. Knowledge-writer
automation does not independently authorize a registry change: the current
control is `stopped/manual`, and live selection-evidence admission remains
subject to the pipeline's separately authorized cutover. See
[the pipeline operator guide](KNOWLEDGE_PIPELINE.md).

## CLI and API

```sh
python model_selection.py --task implementation \
  --available gpt-6.2-sol --constraints-confirmed
```

Use the confirmation flag only after checking all operational constraints.
The CLI reports `as_of`, exact candidate status, evidence IDs and source
locators. With the checked-in unverified preview, the result is
`INSUFFICIENT_EVIDENCE`.

For the public API, read `api/v1/manifest.json` and verify the exact byte count
and SHA-256 for `api/v1/model-selection.json`. Its `selection_sha256` covers
the exact public v1 registry, separately from the Best Practices registry
digest. The browser does not fetch third-party sources or call an inference
service.

## Benchmarks and comparison

METR Time Horizon 1.1 and LiveCodeBench are methodology references only.
METR's page explicitly stopped active updates; its metric estimates task
difficulty using human completion time, not agent wall-clock duration.
LiveCodeBench depends on dataset release and problem date window.

No independently checked exact model result with sufficiently complete
conditions has been admitted. `evaluations` is empty and the gate rejects any
nonempty list. A separate Owner decision is required before numeric
comparison or automatic ingestion. No benchmark execution or paid API is
required.

## Initial sources

The initial taxonomy maps official provider recommendations to exact
registered model targets; it is not a benchmark taxonomy. Unsupported tasks
(including code review and security audit) deliberately return no candidate.
Models without evidence are not considered inferior. See the source URLs in
`registry/model-selection.json`.
