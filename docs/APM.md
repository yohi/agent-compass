# APM distribution / APMによるSkill配布

Agent Compass provides three portable, independently installable Agent Skills:

| Skill | Purpose | Package |
| --- | --- | --- |
| agent-compass | General model/harness best practices for relevant development, prompting, reasoning, context, tools, verification, configuration and migration tasks | SKILL.md + three reference files |
| agent-compass-agents-md | Explicit instruction-file design, improvement and audit | SKILL.md |
| agent-compass-model-selection | Evidence-gated model candidates | SKILL.md |

APM supports manifestless single-skill subdirectories. Install any independently;
the specialist links to the same public references and does not require the
general skill to be installed. No separate apm.yml, plugin.json, runtime
script, dependency or MCP server is needed in any package.

Official APM documentation:
- https://microsoft.github.io/apm/consumer/manage-dependencies/
- https://microsoft.github.io/apm/reference/cli/install/
- https://microsoft.github.io/apm/producer/create-a-package/

From an authorized consumer project, select the actual harness:

```sh
apm install yohi/agent-compass/skills/agent-compass --target opencode
# Optional standalone instruction-file specialization:
apm install yohi/agent-compass/skills/agent-compass-agents-md --target opencode
apm install yohi/agent-compass/skills/agent-compass-model-selection --target opencode
# Or --target codex / claude / gemini / cursor / copilot as appropriate.
```

For reproducible installation append #<reviewed-commit-sha> after the
skill subdirectory. Equivalent consumer manifest dependency:

```yaml
dependencies:
  apm:
    - yohi/agent-compass/skills/agent-compass#<reviewed-commit-sha>
    # Optional:
    - yohi/agent-compass/skills/agent-compass-agents-md#<reviewed-commit-sha>
    - yohi/agent-compass/skills/agent-compass-model-selection#<reviewed-commit-sha>
```

Merge that entry into the existing consumer manifest, not replace it.
Retain the generated apm.lock.yaml. Do not use global installation, compile
or force unless authorized. Inspect the deployed files and project rules.
APM selects the appropriate deployment paths for the harness.

The skills contain retrieval procedures and references, not a frozen
copy of the knowledge. At task time it fetches scoped Markdown/JSON from
Pages, verifies scope/status/evidence and preserves project constraints.
Pinning the skill fixes its procedure, not the live registry. Use a pinned
local snapshot when guidance reproducibility is needed.

The repository tests check the standalone package allowlist, frontmatter,
local references and absence of scripts/dependencies. This is static contract
validation, not actual APM installation or harness runtime discovery.
To verify the installed APM version, use a disposable authorized consumer
project, inspect the lockfile and expected deployed files (four for the
general skill, one for the specialist), then invoke the general skill for a
read-only model/harness lookup and the specialist for an instruction audit.
These are suggested consumer checks, not prerequisites to publish packages. No consumer repository is modified
by Agent Compass CI.
