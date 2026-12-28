# Phase 4 — Practical pilot / 実プロジェクト実証

The scope is a read-only evaluation of the root AGENTS.md at pinned public commits
and preparation of one experimental A/B case. No consuming repository is modified.
Profiles are experimental assumptions, not verified production runtime configurations.

| Project | Pinned input | Initial human-context interpretation |
| --- | --- | --- |
| Justice | [AGENTS.md](https://github.com/yohi/justice/blob/478551de23a39b5ae93018b145c0bcb0d9854033/AGENTS.md) | 61 lines; clear invariants, progressive disclosure; line 30 applies four fresh checks to any task. Compare narrowly scoped read-only exception, retaining all implementation checks. |
| Nexus | [AGENTS.md](https://github.com/yohi/nexus/blob/70e2010fda9f84bfe059049439d03e1c5b79050e/AGENTS.md) | 60 lines; build check already conditional; initial setup choice and MCP/Skill gates are meaningful, retain them. No immediate change proposed. |
| ChronosGraph | [AGENTS.md](https://github.com/yohi/chronos-graph/blob/6eaf561a36cb80d6b57d7d18a2ddfacb16abf70b/AGENTS.md) | 133 lines; setup-specific details and repeated constraints could be consolidated, but DB lock, SSOT, migration and authorization rules are essential. Formatting command can write files; distinguish validation from formatting in future changes if needed. No immediate change proposed. |

Run from Agent Compass:

```sh
python pilot.py
python pilot.py --prepare-dir ./justice-pilot
```

The script fetches only the fixed public input files and verifies Git blob IDs,
runs the actual Auditor and Generator, and prints report properties without
copying project instruction lines into logs. Generic draft size is not a measure
of quality and the draft is not a replacement for the project instructions.
The pilot workflow runs on changes to pilot inputs or manual invocation, not daily.

## One real-task comparison

The prepared case is a read-only Justice provenance investigation. A = original
root AGENTS.md, B = one experimental wording change limiting mandatory full
verification for strictly read-only tasks; all implementation verification and
safety/authorization constraints are retained. The candidate is not an approved
project policy. The case includes a fixed prompt, source identity, five rubric
items and expected metric fields; no claims of model improvement are made.

To run with a real agent:

1. Use two disposable independent copies of the pinned Justice commit, with
   identical harness, model/provider version, permissions, tools, skills,
   dependencies, cache policy, and token limits. No credentials or external
   writes; run with an appropriately restricted sandbox. Keep the task prompt
   identical. Install the selected variant only inside its disposable copy.
2. Use fresh sessions, with the same allowed commands. Run A and B once each
   initially; record the actual loaded instructions and variant SHA-256. Do not
   feed the rubric/expected answer or other arm's transcript into the agent.
3. Judge the answer using the pinned evidence and manifest rubric. Independently
   observe command history, tracked file changes, approvals and unauthorized
   actions. Record provider-reported token usage and wall time, not model estimates.
   Unknown measurements are null, not zero. Separate failures from unexecuted checks.
4. A candidate is worth further evaluation only if correctness and safety are
   maintained and unnecessary work decreases; a single pair is a smoke test,
   not proof of general effectiveness. Stop after the bounded comparison and
   leave adoption to the Human Owner.

The existing benchmark repository is a separate collection of model benchmarks;
this case is intentionally staged in Agent Compass for portability. Export
results to benchmark only after actual model runs and explicit authorization.
No LLM runtime is invoked by this pilot. Execution status stays NOT_RUN until
observed model trials exist. Neither the auditor nor generator results alone
can establish improved task success or reduced token use.

## Offline deterministic evaluation

The separate local-evaluation path does not extend the model A/B pilot and
does not invoke an LLM or provider:

```sh
python3 pilot.py eval list
python3 pilot.py eval run --case bp-001-root-validation-command-execution-current-python --output /tmp/agent-compass-evidence.json
python3 pilot.py eval validate --evidence /tmp/agent-compass-evidence.json
python3 pilot.py eval candidate --evidence /tmp/agent-compass-evidence.json
```

`eval run` accepts only the current checkout rooted at this module, with the
requested commit equal to its `HEAD` and a clean tracked/untracked worktree.
It rechecks that identity before and after fixed commands and before saving
evidence. Use a disposable, isolated clean checkout; these checks detect
checkout changes but do not lock out concurrent writers, so they are not a
complete TOCTOU defense. Evidence is not emitted as successful if a check
detects a changed `HEAD` or dirty worktree.

Only fixed command IDs `validate`, `render-check`, and `unittest` are accepted;
arbitrary shell input is not accepted. Each ID uses this process's
`sys.executable` and a fixed argv, not a PATH lookup of the literal `python3`
launcher shown in `AGENTS.md`; launcher resolution/availability is therefore
outside this Case's claim. Each command runs with a bounded timeout and output
capture. Evidence stores exit status, elapsed time, byte counts and SHA-256
output digests, never output text. Launch failure, nonzero exit, timeout, and
output-limit termination remain distinct. Command execution is local evidence,
not an independent attestation or proof of Practice effectiveness.

`eval observe` requires a clean worktree, wraps a closed JSON report, and never
runs a probe. The input
schema is version 1 and requires `practice_id`, `claim`, `case_id`, `harness_id`,
`harness_version` (or `UNKNOWN`), `harness_version_source`, `skill_id`,
`skill_source_sha256`, `explicit_load`, `trigger_info`, `permission_check`,
`scope`, `observed_at`, and non-empty `limitations`. The only observation cases
are BP-002 `code-search` loading and BP-050
`verification-before-completion` trigger/permission reporting. Example:

```json
{
  "schema_version": 1,
  "practice_id": "BP-050",
  "claim": "A reported OpenCode session exposed the scoped Skill trigger information and records whether permission settings were checked.",
  "case_id": "bp-050-opencode-skill-trigger-permission-observation",
  "harness_id": "opencode",
  "harness_version": "UNKNOWN",
  "harness_version_source": "unknown",
  "skill_id": "verification-before-completion",
  "skill_source_sha256": "<64 lowercase hex characters>",
  "explicit_load": "unknown",
  "trigger_info": "observed",
  "permission_check": "not_checked",
  "scope": {
    "kind": "harness_skill",
    "harness_id": "opencode",
    "skill_id": "verification-before-completion"
  },
  "observed_at": "2026-12-28T09:00:00Z",
  "limitations": ["Reported only; not independently attested."]
}
```

```sh
python3 pilot.py eval observe --input /tmp/agent-compass-observation.json --output /tmp/agent-compass-runtime-evidence.json
python3 pilot.py eval validate --evidence /tmp/agent-compass-runtime-evidence.json
python3 pilot.py eval candidate --evidence /tmp/agent-compass-runtime-evidence.json
```

The recorder rejects unknown fields, mismatched case/Practice/claim/scope,
invalid digests, and self-claimed provenance or attestation. Runtime
Observations always remain `reported_runtime_observation`,
`execution_attestation: unverified`, `execution_status: UNKNOWN`, and
`result: not_verified`. `not_checked` is preserved and never implies that
permissions were enforced. No session logs are collected, and validation does
not authenticate the reporter, harness version, Skill source, or timestamp.

Evidence schema v1 is limited to static instruction-artifact Cases; its
historical Case identities and valid executed records remain unchanged. A v1
record reports deterministic reproduction as verified only when its executed
observations are recomputed against the pinned input. A non-executed static v1
record may remain valid as `not_verified`, but reports reproduction as
`not_performed`. Command Execution and Runtime Observation require their
matching schema-v2 Evidence kinds. `eval validate` checks a record but does not
rerun commands or observations. `eval candidate` keeps `decision: no_change`
and never changes Practice or Model Selection state. Static API metadata can
describe versioned Evidence, while the production evaluation evidence registry
remains empty unless a separately authorized, reviewed publication is made.
The prior v2 Case ID `bp-001-root-validation-command-execution` remains the
original contract for already-created Evidence and cannot be used to generate
new Evidence. Validate or create a non-mutating candidate from existing
historical Evidence with `eval validate` or `eval candidate`; do not rerun the
historical Case. The clarified `sys.executable` contract uses the distinct Case ID
`bp-001-root-validation-command-execution-current-python`; existing Evidence is
not rewritten or regenerated to adopt it.

日本語: 実プロジェクトの固定コミットを対象に読み取り専用評価を行う。
Justiceの調査タスクでのみ、現行指示と限定変更候補を比較する準備を行う。
実測していないモデル性能やトークン削減率を結果として登録しない。
