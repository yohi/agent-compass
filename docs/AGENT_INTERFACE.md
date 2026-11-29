# Agent-ready interface / AIエージェント向け公開形式

Base URL: https://yohi.github.io/agent-compass/

All exports are built from the same validated Best Practices and separate Model
Selection snapshots as the portal.
No JavaScript, credentials, server or LLM API is needed to retrieve them.
They are static files, not search/execute RPC endpoints.

| Path | Purpose |
| --- | --- |
| llms.txt / llms.ja.txt | Compact entry index (English/Japanese links) |
| llms-full.txt / llms-full.ja.txt | All registered practices by target |
| knowledge/common.md | Common guidance |
| knowledge/harnesses/opencode.md | Exact harness |
| knowledge/models/kimi-k3.md | Exact model |
| knowledge/families/kimi.md | Explicit family, no implicit inheritance |
| knowledge/frameworks/superpowers.md | Opted-in framework |
| api/v1/manifest.json | Schema version, base URL, target index, counts and exported file digests |
| api/v1/targets.json | All target IDs and exact paths |
| api/v1/targets/<id>.json | Scoped practices, placements and evidence |
| api/v1/models.json, families.json, harnesses.json, frameworks.json | Target subsets |
| api/v1/practices.json, sources.json | Canonical curated records |
| api/v1/generator.json | Exact profile to existing generated bundle path and digest |
| skills/agent-compass/SKILL.md | General model/harness best-practice Skill |
| skills/agent-compass-agents-md/SKILL.md | Specialized instruction-file Skill |
| api/v1/model-selection.json | Validated task/model candidate matrix, source metadata and separate selection digest |
| skills/agent-compass-model-selection/SKILL.md | Evidence-first model selection Skill |

Japanese scoped pages end in .ja.md. All paths in JSON resolve against the
public base URL, not the containing JSON directory. A target with no practices
still has explicit empty pages and JSON; unknown IDs are not silently mapped
to a sibling or family. The full index may be larger than necessary; prefer
scoped pages. Each record retains original status, scope, reviewed date,
local evaluation, evidence IDs/URLs and placement. English scope text is
preserved as curated even on Japanese pages.

API v1 is a static, versioned schema. The manifest records the Best Practices
registry digest and exported file sizes and SHA-256 digests. The model-selection
JSON has its own selection_sha256, not a Best Practices digest. Clients should
reject unknown schema versions and avoid using mismatched snapshots; retry
retrieval if publication is in progress. The manifest's files map excludes the
manifest itself; generator bundle digests are in generator.json. No live
monitor state, private inputs, secrets or raw third-party documents are
exported. Source change discovery does not itself adopt recommendations.
Only canonical registry changes, after Owner-selected or policy-bounded
adoption and publication, appear in these exports. A published recommendation
does not imply local evaluation or permission to apply it.

## Skills

Install any standalone package, with the authorized harness
installation mechanism. See [APM distribution](APM.md). The same allowlisted
files are published to Pages; their hashes and sizes appear in the existing
manifest files map (schema v1 unchanged).

- [General agent-compass](../skills/agent-compass/SKILL.md): relevant exact-target
  guidance for implementation, prompting, context, reasoning, tools,
  verification, runtime or migration. Lookups remain read-only; relevant
  guidance may inform the authorized current task without persisting changes.
- [agent-compass-agents-md](../skills/agent-compass-agents-md/SKILL.md): explicit
  instruction-file draft, improvement or audit. Shares the public references
  and Generator/Auditor contracts; no installation dependency on the general skill.

- [agent-compass-model-selection](../skills/agent-compass-model-selection/SKILL.md):
  uses the separate [selection policy](MODEL_SELECTION.md), never ranks models
  from general best practices or assumes account availability.

No skill grants permissions, installs tools, edits persistent
instructions/settings or executes remote scripts automatically. Do not invoke
multiple skills merely to repeat retrieval. Preserve project constraints.

## Example

For OpenCode + Kimi K3 + Superpowers, retrieve the manifest and four exact
Markdown pages. For a draft, look up opencode|kimi-k3|superpowers|ja in
api/v1/generator.json and retrieve the indicated bundle. A local checkout
can use the existing CLI without network access.

For model choice, fetch the manifest and the listed `api/v1/model-selection.json`,
verify byte size and SHA-256, then use only exact task/model matrix entries with
confirmed operational constraints and current UTC inspection/expiry dates.
The Skill also requires checking the original source before reporting a candidate.
If verification or evidence is missing, abstain. See [Model Selection](MODEL_SELECTION.md).

日本語: AIエージェントはHTMLを解析せずMarkdown/JSONを直接取得できる。
対象の完全一致と根拠・状態を確認し、既存の制約を尊重する。
公式情報の定期監視と採択済みナレッジの更新は別の状態である。
