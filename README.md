# Agent Compass

Living, evidence-linked guidance for AI coding agents and LLMs.
AIコーディングエージェント・LLMの公式指針を継続的に収集し、対象別に整理・検証・公開するナレッジ基盤。

**[Open the public portal](https://yohi.github.io/agent-compass/)** ·
[日本語ナレッジ索引](https://yohi.github.io/agent-compass/llms.ja.txt) ·
[API manifest](https://yohi.github.io/agent-compass/api/v1/manifest.json) ·
[Changelog](CHANGELOG.md)

## What it does / 機能

| Capability | Purpose |
| --- | --- |
| Model selection | Exact task/model evidence gate; conditional candidates only, no ranking or automatic switching |
| Knowledge registry | Bilingual, scoped guidance with official source links, status, placement and local-evaluation metadata |
| Monitor / discovery | Detect source fingerprint changes and previously unseen official links/model identifiers |
| Generator | Draft AGENTS.md, separate configuration advice and evidence for an explicit harness/model/framework |
| Auditor | Read-only lexical review candidates; CLI and browser-local lightweight versions |
| Agent interface | Static Markdown, llms.txt, JSON API v1 and portable APM-compatible Skills |
| Knowledge maintenance | Optional free-tier Gemini classification/analysis and candidate-only draft PRs |
| Independent advisory | Separate non-Gemini model judgment with exact evidence/HEAD validation |
| Controlled auto adoption | Owner-opt-in policy-bounded preparation, validation, merge and Pages publication |

The registry snapshot after the first live auto-adoption (2026-11-27, commit
[fd9c0a4](https://github.com/yohi/agent-compass/commit/fd9c0a407d83ac2021007ca839f088dfac799b67))
contains 35 registered sources, 31 targets and 54 practices. These are snapshot
counts, not a completeness or latest-model claim. See the live manifest for
current counts. All local evaluation states in this snapshot remain not_verified.

## Quick start / 利用方法

Use the portal to search and compare guidance, generate draft bundles or run
Auditor Lite locally in the browser. For automated retrieval, use:

- [llms.txt](https://yohi.github.io/agent-compass/llms.txt) / [日本語](https://yohi.github.io/agent-compass/llms.ja.txt)
- [API manifest](https://yohi.github.io/agent-compass/api/v1/manifest.json) and [scoped API example](https://yohi.github.io/agent-compass/api/v1/targets/opencode.json)
- [Model selection API](https://yohi.github.io/agent-compass/api/v1/model-selection.json): separate task/model evidence matrix; verify file identity through the manifest.

### Choose a Skill / Skillの使い分け

| Skill | Use when / 利用目的 |
| --- | --- |
| [agent-compass](skills/agent-compass/SKILL.md) | Model/harness guidance for a current task — 開発・設計・プロンプト・コンテキスト・検証・移行 |
| [agent-compass-agents-md](skills/agent-compass-agents-md/SKILL.md) | Explicit instruction-file drafting, improvement or audit — AGENTS.md等の作成・改善・監査 |
| [agent-compass-model-selection](skills/agent-compass-model-selection/SKILL.md) | Evidence-gated model candidates for a task — タスクに応じたLLM候補の選択 |

Install only the skills needed for the task. Model choice and model-specific usage guidance are different operations; neither authorizes a model switch or changes to project settings. See [model selection policy](docs/MODEL_SELECTION.md).

Select common guidance, the exact harness/model and an explicitly adopted
framework; family guidance is a separate explicit choice. Never infer
compatibility, service availability or local effectiveness. Preserve existing
project instructions and permission boundaries. Registry adoption is not
authorization to install instructions or execute configuration in a consumer project.

### APM

From an authorized consumer project:

~~~sh
apm install yohi/agent-compass/skills/agent-compass --target opencode
# Optional specialized instruction-file workflow:
apm install yohi/agent-compass/skills/agent-compass-agents-md --target opencode
# Optional model selection:
apm install yohi/agent-compass/skills/agent-compass-model-selection --target opencode
~~~

Use the appropriate supported harness target and pin a reviewed commit for
reproducibility. Retain the consumer lockfile. All three skills retrieve scoped
current guidance when used. Install any independently; none
automatically changes persistent instructions or settings. See [APM distribution](docs/APM.md).

### CLI

Python 3.11+; core CLI/build commands require no third-party runtime packages,
LLM API keys or paid services. Web tests additionally use Node.js.

~~~sh
python compass.py validate
python compass.py render --check
python -m unittest discover -s tests -v
python compass.py show --target gpt-6-astra
python compass.py generate --harness opencode --model kimi-k3 --framework superpowers --output-dir ./compass-draft
python compass.py audit ./AGENTS.md --harness opencode --model kimi-k3
python compass.py monitor --state .local-state.json --output .local-report.json
python discovery.py --state .local-discovery.json
# Local deterministic evaluation; run requires a clean worktree:
python3 pilot.py eval list
python3 pilot.py eval run --case bp-001-root-agent-command-contract --output /tmp/agent-compass-evidence.json
python3 pilot.py eval validate --evidence /tmp/agent-compass-evidence.json
python3 pilot.py eval candidate --evidence /tmp/agent-compass-evidence.json
# Model selection (only confirm after checking operational constraints):
python model_selection.py --task long-horizon-coding --available kimi-k2.7-code --available kimi-k3 --constraints-confirmed
# Optional developer tools:
uv run --extra dev pytest
uv run --extra dev ruff check .
~~~

Generate into a new directory. The generator never installs or overwrites
existing AGENTS.md files; the auditor never edits input and does not issue
semantic compliance or safety verdicts. Omit `--constraints-confirmed` unless model access, provider/harness compatibility, required features, permission and budget have actually been checked. Selection returns conditional candidates or `INSUFFICIENT_EVIDENCE`, never a ranking. See [the selection contract](docs/MODEL_SELECTION.md).

The local evaluation CLI is offline and does not call a model or provider.
It writes Evidence only to stdout or a new caller-selected local file. Candidate
output is advisory: it never updates `registry/practices.json`. The initial
case checks one fixed root `AGENTS.md` artifact and does not establish that an
agent loaded, followed, or benefited from those instructions. Keep generated
Evidence private until the Human Owner separately approves publication.

## Knowledge registries / ナレッジの管理境界

| Registry | Purpose | Update authority |
| --- | --- | --- |
| Best Practices (`registry/sources.json`, `targets.json`, `practices.json`) | Scoped guidance and evidence | Owner-selected or existing policy-bounded adoption |
| Model Selection (`registry/model-selection.json`) | Exact task/model evidence and freshness | Owner-approved repository change only |

~~~mermaid
flowchart LR
    S[Official evidence] --> B[Best Practices registry]
    S --> M[Model Selection registry]
    B --> G[General Skill]
    B --> A[AGENTS.md Skill]
    M --> V[Validated selection matrix]
    V --> C[Model Selection Skill]
    B --> P[CLI / Portal / static API]
    V --> P
~~~

Existing monitor, maintenance and adoption automation does not automatically update Model Selection evidence. The initial model-selection evidence is provider guidance, not measured model superiority; expired or missing evidence causes abstention. The two registries have separate digests. See [Model Selection](docs/MODEL_SELECTION.md) for the 90-day freshness contract and source review requirements.

## Knowledge lifecycle / 更新・採択・公開

The following workflow concerns Best Practices; it does not automatically adopt model-selection evidence.

~~~mermaid
flowchart TD
    S[Registered official sources] --> M[Monitor and discovery]
    M --> I[Change and discovery issues]
    I --> R[Owner-selected source registration]
    R --> S
    S --> G[Gemini maintenance]
    G --> P[Candidate-only draft PR]
    P --> A[Independent advisory]
    A --> D{Owner or bounded policy}
    D -->|Manual / outside policy| H[Owner-selected adoption]
    D -->|Eligible assisted / conservative| V[Controlled adoption preparation]
    V --> C[Trusted CI]
    C -->|Conservative and merge conditions met| X[GitHub merge]
    C -->|Assisted or blocked| W[Owner disposition]
    H --> W
    W -->|Accepted and merged| X
    X --> B[Pages build and deploy]
    B --> Q[HTTP and digest verification]
~~~

Source monitoring is not semantic change detection. The first successful fetch
establishes a baseline; failures retain the last successful observation.
Discovery links/model mentions are candidates, not verified releases.
Maintenance proposes only unadopted data records; merging such a record
alone does not change canonical practices. Advisory comments are suggestions,
not proof of semantic correctness.

The separate controlled-adoption workflow defaults to manual. The Owner may
explicitly enable assisted or conservative modes. Conservative mode permits
only narrow additive model/family guidance with complete source context and
all-item ADOPT advice, within the policy in
[registry/adoption-policy.json](registry/adoption-policy.json).
Existing-record edits, standing instructions, security/permission changes,
retirements, source/model registration and partial/rejected/deferred advice
remain outside automatic adoption. No paid fallback, candidate code execution,
rule bypass, automatic PR approval or writes to consuming repositories.

## Repository owner setup / 運用設定

Consumer use needs none of the following credentials. To run automated
maintenance in this repository, configure GitHub Settings → Secrets and
variables → Actions. Keep keys in Secrets, never in PRs or logs.

| Secret | Enablement variable (exactly true) |
| --- | --- |
| GEMINI_API_KEY | GEMINI_FREE_TIER_CONFIRMED |
| OPENROUTER_API_KEY | OPENROUTER_FREE_TIER_CONFIRMED |
| GROQ_API_KEY | GROQ_FREE_TIER_CONFIRMED |
| NVIDIA_API_KEY | NVIDIA_FREE_TIER_CONFIRMED and NVIDIA_PROTOTYPE_USE_CONFIRMED |

Set ADVISORY_ENABLED=true for independent advisory. Only enable providers
whose actual account and endpoint are confirmed free and permitted. NVIDIA
free prototype access is manual-only; scheduled advisory uses OpenRouter
then Groq. A missing key/confirmation disables that route. No ChatGPT/Codex
subscription calls are required.

Model IDs can be changed using eight Actions Variables. Unset values fall
back to repository defaults. The free-tier gates and durable caps remain;
see [model variables and adoption modes](docs/AUTO_ADOPTION.md).

| KNOWLEDGE_ADOPTION_MODE | Effect |
| --- | --- |
| manual (default / unset) | No automated adoption |
| assisted | Prepare eligible adoption diff and leave the draft for Owner |
| conservative | Prepare, verify, merge eligible changes and dispatch Pages |

Example for an Owner who has approved the conservative policy:

~~~sh
gh variable set KNOWLEDGE_ADOPTION_MODE --repo yohi/agent-compass --body conservative
~~~

The mode Variable is an additional policy gate, not the control-plane stop or
activation. The live `registry/knowledge-control.json` fence is also required;
the checked-in default is `stopped/manual`, and a mode Variable alone does not
activate or restore any writer. For a separately authorized stop, commit a
higher-epoch `stopped/manual` control and follow the active/queued run drain and
reconciliation sequence. Do not change repository settings or Variables as part
of the offline pipeline implementation.
See the [knowledge pipeline operator guide](docs/KNOWLEDGE_PIPELINE.md) for
the separate stop/drain/reconcile sequence and the
[legacy adoption runbook](docs/AUTO_ADOPTION.md) for existing policy limits.

### Workflow schedule (JST)

| Workflow | Scheduled time / trigger |
| --- | --- |
| [Publish knowledge portal](.github/workflows/pages.yml) | 12:17 daily; master pushes/manual dispatch |
| [Monitor official guidance](.github/workflows/monitor.yml) | 02:47 daily |
| [Maintain knowledge candidates](.github/workflows/maintenance.yml) | Owner dispatch only; legacy recovery |
| [Verify public portal](.github/workflows/portal-health.yml) | 05:23 daily; deployment-triggered/manual checks |
| [Independent adoption advisory](.github/workflows/advisory.yml) | Owner dispatch only; legacy recovery |
| [Controlled auto adoption](.github/workflows/auto-adopt.yml) | Owner dispatch only; legacy recovery |
| [Knowledge pipeline](.github/workflows/knowledge-pipeline.yml) | 03:47 daily gate; Owner-dispatched offline tests; live steps require matching Owner-authorized control |
| [Validate prepared adoption](.github/workflows/validate-adoption.yml) | Explicit trusted dispatch |
| [Publish knowledge portal](.github/workflows/pages.yml) | master push or explicit dispatch after auto merge |

Scheduled times are nominal, not guaranteed start times. Maintenance quotas
use Pacific calendar days; advisory quotas use UTC day/month. Do not
edit/delete/reset bot-owned issue markers. Resume a blocked conservative
preparation only by explicit Owner dispatch; no repeated LLM review is needed.
Successful CI and deployment are separate from HTTP reachability and semantic
quality.

## Verified milestones / 実証状況

v0.12.0, 2026-11-29: [PR #10](https://github.com/yohi/agent-compass/pull/10) merged at [4bee637c](https://github.com/yohi/agent-compass/commit/4bee637cc2c29400c1719bb1feefe276864a9660). Final feature HEAD [4bf7939e](https://github.com/yohi/agent-compass/commit/4bf7939e40cde4b5097ce0cbc7725c1c2a294c35) has successful [PR CI](https://github.com/yohi/agent-compass/actions/runs/46268367747) and [push CI](https://github.com/yohi/agent-compass/actions/runs/46268363975); the PR reports 134 Python and 9 Node tests passed, plus a successful SonarCloud gate. This is feature validation, not proof of live Pages reachability, actual APM installation, harness invocation, source semantic validity or local model effectiveness. See [APM verification](docs/APM.md) and [portal verification](docs/PORTAL.md) for consumer checks.

Historical adoption milestone (v0.10.3), 2026-11-27: [PR #4](https://github.com/yohi/agent-compass/pull/4)
added BP-053/BP-054 (Qwen3 configuration guidance, conditional). Existing
Gemini candidate generation and NVIDIA Kimi K3.1 Pro advisory were reused.
The recovered conservative adoption verified the exact prepared HEAD,
passed 125 Python tests plus web checks, merged via the ordinary GitHub
API, and dispatched a successful Pages build/deploy without additional
LLM inference.

Evidence: [advisory](https://github.com/yohi/agent-compass/actions/runs/45957878164) ·
[auto adoption](https://github.com/yohi/agent-compass/actions/runs/45964746461) ·
[trusted CI](https://github.com/yohi/agent-compass/actions/runs/45964791876) ·
[Pages deployment](https://github.com/yohi/agent-compass/actions/runs/45964910305).

This proves the Owner-dispatched recovery-to-deploy path, not every scheduled
path. Unattended end-to-end operation, actual OpenRouter/Groq inference and
fallback, exact post-adoption HTTP snapshot verification for this deployment,
and local model effectiveness were not established by these runs. No
additional development phase is necessary solely to obtain more reviews.

## Documentation

| Area | Reference |
| --- | --- |
| Canonical knowledge | [Best practices](docs/BEST_PRACTICES.md), [sources](registry/sources.json), [targets](registry/targets.json), [practices](registry/practices.json) |
| Curation and discovery | [Curation](docs/CURATION.md), [change intelligence](docs/CHANGE_INTELLIGENCE.md), [registration](docs/REGISTRATION.md) |
| Consumer tools | [Generator](docs/GENERATOR.md), [Auditor](docs/AUDITOR.md), [practical pilot](docs/PILOT.md) |
| Model choice | [Model selection policy and CLI](docs/MODEL_SELECTION.md), [selection registry](registry/model-selection.json), [selection Skill](skills/agent-compass-model-selection/SKILL.md) |
| Distribution | [Portal](docs/PORTAL.md), [agent interface](docs/AGENT_INTERFACE.md), [APM](docs/APM.md) |
| Repository operation | [Maintenance](docs/MAINTENANCE.md), [advisory](docs/ADVISORY.md), [manual adoption](docs/ADOPTION.md), [controlled adoption](docs/AUTO_ADOPTION.md) |
| Pipeline cutover | [Knowledge pipeline operator guide](docs/KNOWLEDGE_PIPELINE.md); current control is stopped/manual and live acceptance is separate |
| Durable state and evidence | [Issues](https://github.com/yohi/agent-compass/issues), [Actions](https://github.com/yohi/agent-compass/actions), [Changelog](CHANGELOG.md) |

日本語: 公式資料の取得・候補生成・採択・公開・ローカル実測は異なる状態として扱う。
低リスクの新規指針のみOwnerの明示設定で自動採択可能。生成したAGENTS.mdや設定案は
利用側プロジェクトの承認なしに適用しない。
