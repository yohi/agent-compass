# Evidence-first model selection / モデル選択

No Evidence, No Recommendation.

## Scope (v0.12.0)

Use a separate registry/model-selection.json for task taxonomy, exact model
identities, source allowlist metadata, curated evidence, benchmark-method
references and future evaluation records. The independent Python allowlist
binds publishers, exact URLs, model IDs and families. Changes to approved
sources or evidence require an Owner-approved repository change; existing
LLM maintenance/adoption must not write this registry.

The seed uses official provider usage recommendations and design intent only,
inspected on 2026-11-29. It is not a human review certificate or local
measurement. Source section locators and short paraphrases are preserved.
Full source bytes were not archived or independently hashed; source digest
is explicitly null. Verify the original source for material decisions.
No raw third-party documents, benchmark tables or scores are redistributed.

## Decision contract

- Only exact task and model ID matches from current registered evidence.
  Family or provider aliases are not automatic mappings.
- The caller must explicitly confirm that the chosen IDs are available,
  compatible with its provider/harness and required features, permitted and
  within budget. This is an operational attestation, not quality evidence.
  Unconfirmed constraints mean abstention; no availability/pricing claim.
- Current means the UTC day is within the recorded inspection/expiry window
  (maximum 90 days). This policy is a conservative freshness limit, not a
  promise that the source has not changed.
- CONDITIONAL means a provider-supported starting candidate under those
  conditions. INSUFFICIENT_EVIDENCE means no recommendation. No inferred
  incompatibility. NOT_COMPARABLE is always the comparison result in v1.
- No model scores, weighting, winner, ordering by performance or automatic
  model switching. Unknown and contradictory evidence must not be filled in
  by the consuming LLM. Duplicate same-source model/task assertions are rejected.
- The gate validates structure, source identity, exact scope and freshness,
  not semantic entailment or live provider availability. Human curation is
  required. If a source is withdrawn, contradictory or inaccessible when
  checked, withhold that candidate.

The browser verifies manifest-listed file bytes and uses the Python-generated
matrix, exact selected IDs and UTC date. The CLI additionally validates local
registry structure. The Skill requires digest verification and source review.
These are advisory surfaces, not an authorization or enforcement mechanism
for an external agent's model switch.

## CLI and API

~~~sh
python model_selection.py --task long-horizon-coding \
  --available kimi-k2.7-code --available kimi-k3 \
  --constraints-confirmed
~~~

Omit the confirmation flag unless all operational constraints have actually
been checked. Use registry IDs, not vendor aliases. The JSON output includes
task, selection digest, date, candidate status, source IDs/URLs/locators,
effort, and comparison NOT_COMPARABLE. Unknown task is rejected; an empty
candidate list is valid. Read api/v1/model-selection.json through the
existing manifest on Pages; its selection_sha256 is separate from the
Best Practices registry digest. No API key, external inference or backend.

## Benchmarks and comparison

METR Time Horizon 1.1 and LiveCodeBench are methodology references only.
METR's page explicitly stopped active updates; its metric estimates task
difficulty using human completion time, not agent wall-clock duration.
LiveCodeBench depends on dataset release and problem date window.
No independently checked exact model result with sufficiently complete
conditions has been admitted in this initial snapshot. evaluations is
empty and the gate rejects any nonempty list.

For later measured evidence, require an approved source, exact model revision,
provider, harness/version, inference settings, benchmark/version, metric,
sample count, measurement date, results, uncertainty, provenance and
redistribution rights. Only comparable protocols can support a relative
judgment. A vendor benchmark is not an independent benchmark. Model claims,
LLM opinions, social posts and untraceable rankings are excluded.
A separate Owner decision is required before implementing numeric comparison
or automatic ingestion. No benchmark execution or paid API is required for
this version.

## Initial sources

The official OpenAI and Anthropic model-choice guides and Moonshot/Z.ai
model cards are linked with exact section locators in the registry. The
initial taxonomy is an editorial mapping from source use cases, not a
benchmark taxonomy. Unsupported tasks (including code review and security
audit) deliberately return no candidate. Models without evidence are not
considered inferior. See source URLs in registry/model-selection.json.
