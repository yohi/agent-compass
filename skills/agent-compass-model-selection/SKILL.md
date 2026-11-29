---
name: agent-compass-model-selection
description: Select evidence-supported LLM model candidates for a task using the Agent Compass model-selection registry and deterministic gate. Use for model choice or task delegation; never invent suitability, rankings, costs or compatibility and never switch models automatically.
---

# Evidence-first model selection

No Evidence, No Recommendation. Use this independently of the other Agent
Compass skills. Do not use your own impressions, another model's judgment,
unregistered sources or family inheritance as selection evidence.

1. Identify the actual task type from the registered taxonomy and requirements.
   If none fits, report INSUFFICIENT_EVIDENCE. Ask only for essential missing
   constraints. Obtain the user's explicitly available exact model identities
   and confirmation of provider/harness compatibility, required features,
   permitted access and budget. Do not infer these from a subscription name,
   provider alias or previous model version.
2. Read https://yohi.github.io/agent-compass/api/v1/manifest.json and the
   manifest-listed https://yohi.github.io/agent-compass/api/v1/model-selection.json.
   Verify the file size and SHA-256 with an authorized tool; if verification
   is unavailable or fails, do not recommend a model from that snapshot.
   Alternatively use an authorized local Agent Compass checkout and run
   python model_selection.py --task TASK --available EXACT_ID
   --constraints-confirmed (repeat --available; use the flag only if confirmed).
3. For remote selection, use only the Python-validated matrix row for the
   exact task and exact confirmed available model ID. The evidence inspection
   and expiry dates must contain today's UTC date. Never infer a match from
   similar task names. If constraints, dates, identity or evidence are unknown,
   return INSUFFICIENT_EVIDENCE for that model. For either local or remote
   selection, read the linked primary source at the recorded locator to verify
   material guidance; if removed, changed, inaccessible or contradictory,
   withhold the affected candidate. A CLI result alone is not live verification.
4. Report CONDITIONAL candidates as starting points, with model/family,
   evidence ID, publisher, URL, locator, effort if recorded, conditions and
   limitations. No score, ranking, winner or best-model claim. Comparison is
   NOT_COMPARABLE in v1. Benchmark catalog entries are methodology references
   only, never candidate evidence. An empty result is valid.
5. Stop after the requested recommendation or comparison report. Do not switch
   model, spend money, call another LLM, persist settings or start tests
   without authorization. For usage guidance after selection, optionally
   consult agent-compass if separately appropriate; no installation dependency.

The current seed records are vendor recommendations, not local efficacy,
live access, independent comparative measurements or human review certificates.
The gate verifies registry structure and scope, not semantic correctness.
