---
name: agent-compass
description: Retrieve evidence-linked best practices for the current or specified LLM model, coding-agent harness and adopted workflow framework. Use for explicit model/harness guidance or tasks needing tailored planning, implementation, prompting, context management, reasoning, tool calling, verification, runtime configuration or migration. Apply relevant advice only within the authorized task; never automatically change permissions or persistent settings.
---

# Agent Compass

Retrieve narrowly scoped, current **registered** guidance for the task, not just
for AGENTS.md. This is a technical reference, not a replacement for the project's
instructions or adopted development methodology.

## When to use

Use when explicitly requested, or when a model/harness-specific question materially
affects the task. Examples: selecting an implementation approach, improving a
prompt, managing context, choosing verification methods or comparing runtime
settings. Do not fetch guidance for every routine action, repeatedly fetch unchanged
records within a task, or add research/review steps without material benefit.

## Procedure

1. Identify the task goal and relevant categories. Determine the actual or
   explicitly requested harness, exact model ID and adopted framework from the
   task or authorized runtime information. Do not guess a model from an alias
   or assume access to hidden runtime metadata. Ask only if necessary; otherwise
   proceed with known scopes and state what is unknown.
2. Read https://yohi.github.io/agent-compass/api/v1/manifest.json (or the compact
   https://yohi.github.io/agent-compass/llms.txt index). Select only necessary
   common, exact harness, exact model and explicitly adopted framework pages.
   A family is a separate explicit scope. Use scoped JSON for category filtering
   or Markdown for direct reading; do not load the full corpus by default.
3. Select only relevant practices; check status, scope, placement, source
   inspection dates and local evaluation. Read the linked original official
   source when the advice materially affects a decision. Report missing or
   conflicting evidence instead of inferring compatibility or optimality.
4. For a lookup request, report advice and limitations only. For an authorized
   implementation or planning task, incorporate applicable guidance into the
   requested work, including session-local prompting, planning and verification.
   Configuration advice remains a proposal unless persistent changes are
   authorized. Never relax project requirements.
5. Deliver the requested result, cite practice IDs and official source URLs,
   distinguish registry synthesis from official requirements and local evidence,
   and stop at the authorized boundary.

## References

- [Usage and scoped retrieval](references/usage.md)
- [Selection rules](references/selection-rules.md)
- [Evidence policy](references/evidence-policy.md)

For explicit AGENTS.md creation, improvement or audit, the optional
[agent-compass-agents-md Skill](https://yohi.github.io/agent-compass/skills/agent-compass-agents-md/SKILL.md)
offers a specialized workflow. This skill can still answer instruction-related
questions. Do not automatically install or invoke another skill.

If network access is blocked, use an available authorized local snapshot or
report that current guidance could not be retrieved. Do not invent records or
bypass network restrictions. Do not install tools, modify persistent settings,
commit, push or start additional reviews without the required authorization.
