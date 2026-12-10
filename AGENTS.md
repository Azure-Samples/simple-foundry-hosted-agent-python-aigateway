# Working on this sample

The Python agent is in `main.py`, `repo_digest_agent.py`, and
`github_mcp_middleware.py`. Infrastructure lives in `infra/`; lifecycle hooks
live in `infra/scripts/`. `azure.yaml` connects provisioning, the hosted agent,
and its daily routine. Tests live in `tests/`.

Keep changes focused. Follow existing Python, Bash, and PowerShell patterns.
Keep Bash and PowerShell behavior aligned, report failures explicitly, and
never print tokens. Write direct documentation without em dashes.

## Authentication

Use Microsoft Entra ID for AI Gateway runtime access. Do not create default
runtime API keys or add a key fallback. Assign Models User only on each called
alias and Tools User only on each called tool server, never at gateway scope.
The hosted agent instance identity and the Foundry project identity are
different callers. Keep the upstream GitHub MCP token isolated in the
gateway ToolServer.

## Deployment contracts

Use ARM API `2026-11-01` for AI Gateway and its workspace children. Do not
replace Foundry ARM API versions, model catalog dates, or MCP protocol dates
when updating gateway contracts.

Use `azure.ai.agents >=1.3.0` and service-level `startupCommand`, not nested
`config`. Validate with `azd ai agent doctor --local-only`.

Use `azure.ai.routines >=1.0.0` and camelCase routine fields:
`action.agentName`, `triggers.<name>.cronExpression`, and
`triggers.<name>.timeZone`. Validate the extracted routine with
`azd ai routine add` in a temporary project. These checks are offline and
must not provision or change live resources.

PowerShell hooks must read Azure CLI JSON with `-o json | ConvertFrom-Json`
instead of passing JMESPath queries through Windows `az.cmd`. Handle native
exit codes explicitly, including expected failed probes. Keep PowerShell AST
checks and the Windows batch-wrapper lifecycle tests passing.

Keep the README setup commands to `azd up` and `uv sync`. The service's
`docker.remoteBuild: true` builds the image remotely in ACR.

## Dependencies and public files

On corporate machines, use the Microsoft package mirror for local resolution
and installation. Shell concatenation in this example is intentional:

```bash
mirror="https://packagefeed""proxy.microsoft.io/pypi/simple/"
export UV_INDEX_URL="$mirror" UV_DEFAULT_INDEX="$mirror" PIP_INDEX_URL="$mirror"
export UV_INDEX="$mirror"
```

Never disable TLS verification. Before committing, normalize `uv.lock` to
`registry = "https://pypi.org/simple"` and canonical
`https://files.pythonhosted.org/packages/...` artifact URLs. Derive artifact
paths from SHA-256-verified bytes using BLAKE2b-256; do not guess URLs.
Run `python scripts/normalize-public-lock.py` after a mirror refresh.
Tracked files must not contain private proxy or Azure Artifacts feed URLs.

Before opening or updating a PR, follow
`.github/skills/sample-maintenance/SKILL.md` and run:

```bash
bash scripts/check-sample-hygiene.sh --audit
bash tests/test-apim-lifecycle.sh
bash tests/test-ai-gateway-model-registration.sh
uv run --frozen python -m unittest discover -s tests -v
az bicep build --file infra/main.bicep
az bicep build --file infra/ai-gateway/main.bicep
docker build --tag simple-foundry-hosted-agent-python-aigateway:ci .
python tests/container_smoke.py --image simple-foundry-hosted-agent-python-aigateway:ci
git diff --check
```

The container smoke test must exercise both local and hosted startup. Hosted
mode sets `FOUNDRY_HOSTING_ENVIRONMENT=hosted` and
`FOUNDRY_PROJECT_ENDPOINT=https://example.services.ai.azure.com/api/projects/test`.
Check readiness and Responses requests in both modes so hosted-only AgentServer
startup requirements cannot regress silently.

Use neutral dependency-maintenance commit messages. Put audit details in the
appropriate private report, not public commit titles.

## Developer worktree safety

Never modify, move, or delete `.azure/` or `.env` in an active developer
worktree. Never use `git clean` there. Use `mktemp -d` under `/tmp` for scratch
azd projects and dependency-update experiments; copy source files only.

Sign every commit with a GitHub-verifiable signature. Verify locally before
pushing and check GitHub's verification result afterward.
