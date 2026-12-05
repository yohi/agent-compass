---
name: agent-compass-model-selection
description: Select evidence-supported LLM model candidates for a task using the Agent Compass model-selection registry and deterministic gate. Use for model choice or task delegation; never invent suitability, rankings, costs or compatibility and never switch models automatically.
---

# Evidence-first model selection

No Evidence, No Recommendation. This registry is separate from the other
Agent Compass guidance. Do not use personal impressions, another model's
judgment, unregistered sources or family inheritance as selection evidence.

The internal registry uses v2 verification metadata. The public endpoint
retains the v1 shape and contains only evidence admitted by the shared
projection. The checked-in v2 seed is an offline `UNVERIFIED` migration
preview; it does not fabricate verification, so an empty result is expected.

1. Identify the actual task type from the registered taxonomy and requirements.
   If none fits, report `INSUFFICIENT_EVIDENCE`. Ask only for essential missing
   constraints. Obtain the user's explicitly available exact model identities
   and confirmation of provider/harness compatibility, required features,
   permitted access and budget. Do not infer these from a subscription name,
   provider alias or previous model version.
2. Read `https://yohi.github.io/agent-compass/api/v1/manifest.json` and the
   manifest-listed
   `https://yohi.github.io/agent-compass/api/v1/model-selection.json`. Verify
   the file size and SHA-256 with an authorized tool; if verification is
   unavailable or fails, do not recommend a model from that snapshot.
   Alternatively use an authorized local Agent Compass checkout and run
   `python model_selection.py --task TASK --available EXACT_ID
   --constraints-confirmed` (repeat `--available`; use the flag only if
   confirmed).
3. Use today's UTC date for the entire decision. Match the exact task and
   exact confirmed model ID; do not infer from similar task names. The
   inspection and expiry dates must contain today's UTC date. For a local
   v2 registry, evidence must also be `ACTIVE` with matching verified source
   hashes and locators. If constraints, dates, identity, state or evidence are
   unknown, return `INSUFFICIENT_EVIDENCE`. Read the linked primary source at
   its recorded locator before relying on material guidance; if removed,
   changed, inaccessible or contradictory, withhold the affected candidate.
   A CLI result alone is not live source verification.
4. Report `CONDITIONAL` candidates as starting points, with exact model ID,
   evidence ID, publisher, URL, locator, effort if recorded, conditions and
   limitations. No score, ranking, winner or best-model claim. Comparison is
   `NOT_COMPARABLE`. Benchmark catalog entries are methodology references,
   never candidate evidence. An empty result is valid.
5. Stop after the requested recommendation or comparison report. Do not
   switch models, spend money, call another LLM, persist settings or start
   tests without authorization. For usage guidance after selection, optionally
   consult agent-compass if separately appropriate; no installation
   dependency.

The registry verifies structure and evidence scope, not semantic correctness,
local efficacy, live access, availability or a human review certificate.
