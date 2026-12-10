# Daily Repo Digest with AI Gateway

This sample demonstrates a **hub-and-spoke governance architecture** for Foundry Hosted Agents using **AI Gateway** as the central hub. The Microsoft Agent Framework repo-digest agent runs in an isolated Foundry project spoke (`infra/foundry-agents/`) with zero model deployments and no direct credentials to backing models or external MCP servers. All model inference (`gpt-latest` three-tier failover across `gpt-6.1-sol` -> `gpt-6-sol` -> `gpt-5-mini`, plus `gpt-mini-latest`) and read-only GitHub MCP tool calls (via Foundry Toolbox) are routed **exclusively through AI Gateway (`infra/ai-gateway/`)**; there is no other access path from the agent to the model account (`infra/foundry-models/`) or to GitHub MCP.

## Prerequisites

- Python 3.13+ and [uv](https://docs.astral.sh/uv/getting-started/installation/)
- [Azure Developer CLI 1.27.0+](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
- [GitHub CLI](https://cli.github.com/)
- [PowerShell 7](https://learn.microsoft.com/en-us/powershell/scripting/install/installing-powershell) on Windows or when using the PowerShell helper scripts
- An Azure subscription and a Github account

Install the Foundry azd extension:

```bash
azd ext install microsoft.foundry
```

## Set up

Deploy and install the local dependencies:

```bash
azd up
uv sync
```

For pip instead of uv, create and activate a Python 3.13 virtual environment:

```bash
python -m pip install "agent-framework-foundry-hosting>=1.0.0b261208" \
  "agent-framework-openai>=1.18.2" "azure-identity>=1.27.1" \
  "python-dotenv>=1.2.4" "tenacity>=9.2.1" "cryptography>=50.0.2" \
  "oauthlib>=4.0.1" "opentelemetry-api>=1.45.3" "opentelemetry-sdk>=1.45.3" \
  "openai>=3.63.0" "httpx>=0.29.0" "pydantic>=2.14.4" "uvicorn>=0.55.0"
```

## Runtime authentication

AI Gateway runtime access uses Microsoft Entra ID. Deployment creates no gateway
runtime keys. The hosted agent uses its Foundry agent managed identity with
scope `https://ai.gateway.azure.com/.default`. Local model calls use your Azure
CLI login with the delegated scope `https://ai.gateway.azure.com/Data.All`;
the agent explicitly invokes `az account get-access-token --scope` and refreshes
the token in memory.

Deployment grants **AI Gateway Models User**
(`a6b68e3d-a1f0-4c60-8678-237c050cf4ea`) to the local developer during
provisioning and to the deployed agent's `instance_identity.principal_id`
during the postdeploy hook, only on
`<gatewayId>/workspaces/default/aliases/primary-router`.
The callable name is `gpt-latest`. Backend failover needs no additional caller
role. Selecting `gpt-mini-latest` requires an explicit grant on
`<gatewayId>/workspaces/default/aliases/mini-router`.

Foundry Toolbox uses the project's `aigw-github` managed-identity connection.
Only that project identity receives **AI Gateway Tools User**
(`dce03f8d-857f-4e40-a90d-67770fa6ecd2`) on
`<gatewayId>/workspaces/default/toolServers/github`. Local agents use Toolbox
rather than calling the gateway tool server directly.

Management roles do not grant runtime access. HTTP 403 means the caller needs
the role on the called alias or tool server, or a gateway policy denied the
request. HTTP 401 requires checking the token audience and tenant. Allow time
for a newly created role assignment to propagate. The project connection's
Tools User role does not grant model access to the agent's separate identity.

To call the default alias directly after deployment:

```bash
GATEWAY_ENDPOINT="$(azd env get-value AZURE_AI_GATEWAY_ENDPOINT)"
TOKEN="$(az account get-access-token \
  --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv)"
curl --fail-with-body --silent --show-error \
  "${GATEWAY_ENDPOINT%/}/default/models/openai/v1/chat/completions" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model":"gpt-latest","messages":[{"role":"user","content":"Reply with ok."}],"max_completion_tokens":128}'
unset TOKEN
```

PowerShell equivalent:

```powershell
$gatewayEndpoint = azd env get-value AZURE_AI_GATEWAY_ENDPOINT
$token = az account get-access-token `
  --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv
try {
  Invoke-RestMethod -Method Post `
    -Uri "$($gatewayEndpoint.TrimEnd('/'))/default/models/openai/v1/chat/completions" `
    -Headers @{ Authorization = "Bearer $token" } -ContentType "application/json" `
    -Body '{"model":"gpt-latest","messages":[{"role":"user","content":"Reply with ok."}],"max_completion_tokens":128}'
} finally {
  $token = $null
}
```

Do not print or persist tokens or enable shell tracing. New gateways disable
key-based runtime access by default. A gateway Owner must enable key access if
it is needed; this sample provides no key authentication path.

The GitHub credential below is separate: only the gateway uses it to reach
the upstream GitHub MCP server.

## GitHub upstream credential

The hook reuses your GitHub CLI login for the read-only GitHub MCP tools. Any
login works for a quick test; it only warns (never fails) if the credential is
broader than recommended. **For production and safety, strongly prefer a
read-only, repo-scoped fine-grained token**; your CLI login is account-wide and
the hook stores the credential in the cloud AI Gateway ToolServer.

To create the token and apply it correctly; including the exact GitHub portal
settings that grant read access to a public repository you do not own (the fix
for a `403 Forbidden` / empty MCP results on `microsoft/agent-framework`) :
follow **[Set up the GitHub credential](IMPLEMENTATION_NOTES.md#tighten-the-github-credential-to-least-privilege)**.

## Run locally

`azd up` and `azd provision` automatically generate `.env` from the active azd environment. You can also refresh `.env` manually at any time:

```bash
# macOS or Linux
./scripts/create-dev-env.sh --force

# Windows
pwsh ./scripts/create-dev-env.ps1 -Force
```

Start the agent:

```bash
uv run python main.py
```

With the pip environment activated, use `python main.py` instead.

In another terminal, request a digest:

```bash
curl -sS -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -d '{"input": "Create a concise daily repo digest for microsoft/agent-framework.", "stream": false}'
```

Or use the console:

```bash
uv run chat.py
```

Run the zero-auth container smoke test after building the image:

```bash
docker build -t daily-repo-digest .
python tests/container_smoke.py --image daily-repo-digest
```

With an existing Azure login and selected azd environment, verify the deployed
agent without redeploying, or optionally deploy first:

```bash
bash tests/test-azd-smoke.sh
bash tests/test-azd-smoke.sh --deploy
# Or provision and deploy first:
bash tests/test-azd-smoke.sh --up
```

## Deploy

```bash
azd up
azd ai agent invoke "Create a concise daily repo digest for microsoft/agent-framework."
```

If Azure leaves a failed AI Gateway after an activation or managed-identity conflict, rerun `azd up`. The preprovision hook deletes only the terminal-Failed `Microsoft.ApiManagement/aigateways` resource tagged for the current azd environment and waits for identity cleanup. `azd down` performs the same bounded settle process in its postdown hook. If the bound expires, follow the exact retry guidance printed by the hook rather than relying on name availability alone.

Run the scheduled digest immediately:

```bash
azd ai routine dispatch daily-repo-digest
```

## Clean up

Delete the resources for the selected azd environment and purge its
soft-deleted resources:

```bash
azd down --force --purge
```

Confirm that the environment's resource groups are gone and its Foundry accounts
are absent from `az cognitiveservices account list-deleted`. Purge only accounts
created for that environment.

## Change the agent default repository

```bash
azd env set GITHUB_REPOSITORY "owner/repo"
azd provision
```

The default is `microsoft/agent-framework`. The included scheduled routine keeps its explicit `microsoft/agent-framework` prompt.

## How it works

**Start with [`repo_digest_agent.py`](repo_digest_agent.py).** It connects the Agent Framework agent directly to the AI Gateway model route and uses Foundry Toolbox for the AI Gateway GitHub MCP route. [`github_mcp_middleware.py`](github_mcp_middleware.py) keeps GitHub results bounded, and [`main.py`](main.py) hosts the agent in Foundry.

- **Hub (`infra/ai-gateway/`)**: Standalone AI Gateway (`Microsoft.ApiManagement/aigateways`) that enforces `tokenLimit` on each model at 20,000 tokens/minute per caller identity for `gpt-latest` and `gpt-6-sol`, and 200,000 for `gpt-mini-latest`; a `$10.00/month` per-caller `costLimit` (`monthly-caller-budget`) on every model; and `Medium` `contentSafety` thresholds for Hate, Self-Harm, Sexual, and Violence on all models and `toolServers/github`. The `gpt-latest` alias fails over from `gpt-6.1-sol` (priority 0) to `gpt-6-sol` (priority 1) to `gpt-5-mini` (priority 2). Only AI Gateway's managed identity receives cross-resource runtime access to the model account through the configured Foundry User RBAC assignment. Only AI Gateway holds the GitHub MCP token.
- **Agent Spoke (`infra/foundry-agents/`)**: Hosts the Foundry project, ACR, Storage, and Hosted Agent runtime. Its project account has no model deployments and no RBAC assignment on the separate model account, ensuring the agent cannot bypass AI Gateway to call models or GitHub MCP directly.
- **Model Spoke (`infra/foundry-models/`)**: Dedicated model-only Azure AI Services account (`allowProjectManagement: false`, `disableLocalAuth: true`) hosting `gpt-6.1-sol`, `gpt-6-sol`, and `gpt-5-mini`, accessible to the agent only through AI Gateway.

See [`IMPLEMENTATION_NOTES.md`](IMPLEMENTATION_NOTES.md), including the [GitHub credential boundary](IMPLEMENTATION_NOTES.md#github-credential-boundary) and [how to tighten the GitHub credential to least privilege](IMPLEMENTATION_NOTES.md#tighten-the-github-credential-to-least-privilege), for architecture, authentication, AI Gateway contracts, security boundaries, configuration, monitoring, and deployment details.
